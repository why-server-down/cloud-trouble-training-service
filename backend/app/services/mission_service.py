import asyncio
import uuid
from collections.abc import Callable
from datetime import datetime, timezone

from sqlalchemy import and_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import GeneratedScenario, Mission, MissionAttempt, User
from app.core.admin import is_admin
from app.core.metrics import MISSION_COMPLETIONS
from app.core import environments
from app.core.environments import DEFAULT_ENVIRONMENT
from app.services.chaos_injector import BaseChaosInjector
from app.services.scoring_service import HINT_LIMIT_MESSAGE, MAX_HINT_LEVEL, ScoringService
from app.services.validation_service import BaseValidationService


def namespace_for(user_id: uuid.UUID) -> str:
    return f"user-{user_id}"


class MissionService:
    """미션 오케스트레이터.

    환경별 인스턴스를 따로 두지 않는다. 서비스는 상태를 갖지 않고, attempt 의
    environment 로 그때그때 injector/validator 를 조회한다.
    """

    def __init__(
        self,
        *,
        injector_for: Callable[[str], BaseChaosInjector],
        validation_for: Callable[[str], BaseValidationService],
        scoring_service: ScoringService,
    ):
        self._injector_for = injector_for
        self._validation_for = validation_for
        self._scoring = scoring_service
        # 사용자별 시작 직렬화(더블클릭·탭 2개). 진 쪽 revert 가 이긴 쪽 장애를
        # 지우는 것을 막는다. ponytail: per-process 락, 멀티워커면 DB advisory lock.
        self._start_locks: dict[uuid.UUID, asyncio.Lock] = {}

    async def list_missions(
        self,
        db: AsyncSession,
        user: User,
        environment: str = DEFAULT_ENVIRONMENT,
    ) -> list[dict]:
        """한 환경의 미션 목록과 잠금 상태.

        잠금은 **같은 환경 안에서만** 계산한다. 환경을 섞으면 Kubernetes level 4 를
        깬 사용자가 Docker level 2 를 건너뛰고 시작할 수 있다.
        """
        result = await db.execute(
            select(Mission)
            .where(Mission.environment == environment)
            .order_by(Mission.level)
        )
        missions = result.scalars().all()

        # 같은 환경에서 완료한 미션의 레벨 목록
        completed_result = await db.execute(
            select(Mission.level).join(MissionAttempt).where(
                and_(
                    MissionAttempt.user_id == user.id,
                    MissionAttempt.status == "completed",
                    Mission.environment == environment,
                )
            )
        )
        completed_levels = set(completed_result.scalars().all())

        admin = is_admin(user)
        mission_list = []
        for m in missions:
            is_unlocked = admin or m.level == 1 or (m.level - 1) in completed_levels
            mission_list.append({"mission": m, "is_unlocked": is_unlocked})
        return mission_list

    async def get_active_attempt(
        self, db: AsyncSession, user_id: uuid.UUID
    ) -> MissionAttempt | None:
        result = await db.execute(
            select(MissionAttempt).where(
                and_(
                    MissionAttempt.user_id == user_id,
                    MissionAttempt.status == "in_progress",
                )
            )
        )
        attempt = result.scalar_one_or_none()
        if not attempt:
            return None

        if await self._expire_attempt_if_timed_out(db, attempt):
            return None

        return attempt

    async def _expire_attempt_if_timed_out(
        self, db: AsyncSession, attempt: MissionAttempt
    ) -> bool:
        if attempt.status != "in_progress":
            return False

        now = datetime.now(timezone.utc)
        time_limit: int | None = None
        scenario: GeneratedScenario | None = None

        if attempt.attempt_type == "ai_scenario":
            if not attempt.scenario_id:
                return False
            result = await db.execute(
                select(GeneratedScenario).where(GeneratedScenario.id == attempt.scenario_id)
            )
            scenario = result.scalar_one_or_none()
            time_limit = scenario.time_limit if scenario else None
        else:
            if not attempt.mission_id:
                return False
            result = await db.execute(select(Mission).where(Mission.id == attempt.mission_id))
            mission = result.scalar_one_or_none()
            time_limit = mission.time_limit if mission else None

        if time_limit is None:
            return False

        elapsed = int((now - attempt.start_time).total_seconds())
        if elapsed < time_limit:
            return False

        attempt.status = "failed"
        attempt.end_time = now
        attempt.final_score = self._scoring.MIN_SCORE
        if scenario:
            scenario.status = "failed"
            if scenario.chaos_id:
                injector = self._injector_for(scenario.environment)
                # revert 성공 시에만 비운다(실패 시 장애가 남아 reconciliation 이 재시도).
                if await injector.revert(scenario.chaos_id, namespace_for(attempt.user_id)):
                    scenario.chaos_id = None
                    attempt.chaos_id = None
        else:
            await self._cleanup_chaos(attempt)

        await db.commit()
        await db.refresh(attempt)
        return True

    async def start_mission(
        self, db: AsyncSession, user: User, mission_id: uuid.UUID
    ) -> MissionAttempt:
        lock = self._start_locks.setdefault(user.id, asyncio.Lock())
        async with lock:
            return await self._start_mission_locked(db, user, mission_id)

    async def _start_mission_locked(
        self, db: AsyncSession, user: User, mission_id: uuid.UUID
    ) -> MissionAttempt:
        # 이미 진행 중인 미션 체크
        active = await self.get_active_attempt(db, user.id)
        if active:
            raise ValueError("이미 진행 중인 미션이 있습니다")

        # 미션 조회
        result = await db.execute(select(Mission).where(Mission.id == mission_id))
        mission = result.scalar_one_or_none()
        if not mission:
            raise ValueError("미션을 찾을 수 없습니다")

        # 미구현 환경의 미션은 시작할 수 없다.
        environments.assert_implemented(mission.environment)

        # 순차 잠금 해제 체크. 이전 레벨도 같은 환경 것만 인정한다.
        # 어드민은 시연용으로 순서 없이 어떤 레벨이든 시작한다.
        if mission.level > 1 and not is_admin(user):
            prev_completed = await db.execute(
                select(MissionAttempt.id)
                .join(Mission)
                .where(
                    and_(
                        MissionAttempt.user_id == user.id,
                        MissionAttempt.status == "completed",
                        Mission.level == mission.level - 1,
                        Mission.environment == mission.environment,
                    )
                )
                .limit(1)
            )
            if not prev_completed.scalar_one_or_none():
                raise ValueError("이전 레벨을 먼저 완료해야 합니다")

        # 미션이 속한 환경의 주입기를 고른다. 미구현 환경이면 여기서 실패한다.
        injector = self._injector_for(mission.environment)

        namespace = namespace_for(user.id)
        chaos_result = await injector.inject(mission.chaos_type, namespace)
        if not chaos_result.success:
            raise RuntimeError(f"장애 주입 실패: {chaos_result.message}")

        # chaos_id 를 DB 에 저장한다. 프로세스 메모리에만 두면 서버가 재시작됐을 때
        # 주입된 장애를 되돌릴 방법이 없다.
        attempt = MissionAttempt(
            user_id=user.id,
            mission_id=mission.id,
            environment=mission.environment,
            chaos_id=chaos_result.chaos_id,
        )
        db.add(attempt)
        try:
            await db.commit()
            await db.refresh(attempt)
        except IntegrityError:
            # 사용자당 in_progress attempt 는 DB partial unique index 로 1개다.
            # 동시 요청 두 개가 앞의 조회를 모두 통과하면 여기서 하나가 걸린다.
            # 서버 오류가 아니라 사용자에게 설명 가능한 상황이다.
            await db.rollback()
            await injector.revert(chaos_result.chaos_id, namespace)
            raise ValueError("이미 진행 중인 미션이 있습니다")
        except Exception:
            # 기록에 실패하면 주입된 장애가 고아가 되므로 즉시 되돌린다.
            await db.rollback()
            await injector.revert(chaos_result.chaos_id, namespace)
            raise
        return attempt

    async def get_status(self, db: AsyncSession, attempt_id: uuid.UUID) -> dict:
        result = await db.execute(
            select(MissionAttempt).where(MissionAttempt.id == attempt_id)
        )
        attempt = result.scalar_one_or_none()
        if not attempt:
            raise ValueError("시도 기록을 찾을 수 없습니다")

        mission_result = await db.execute(
            select(Mission).where(Mission.id == attempt.mission_id)
        )
        mission = mission_result.scalar_one_or_none()
        if not mission:
            raise ValueError("미션 정보를 찾을 수 없습니다 (AI 시나리오 attempt는 /api/scenarios/status를 사용하세요)")

        now = datetime.now(timezone.utc)
        elapsed = int((now - attempt.start_time).total_seconds())
        remaining = max(0, mission.time_limit - elapsed)

        current_score = self._scoring.calculate_current_score(
            mission.base_score, attempt.start_time, attempt.hints_used, mission.hint_penalty
        )

        # 시간 초과 시 자동 실패
        if remaining == 0 and attempt.status == "in_progress":
            attempt.status = "failed"
            attempt.end_time = now
            attempt.final_score = self._scoring.MIN_SCORE
            await self._cleanup_chaos(attempt)
            await db.commit()
            await db.refresh(attempt)

        return {
            "attempt": attempt,
            "elapsed_seconds": elapsed,
            "remaining_seconds": remaining,
            "current_score": current_score,
        }

    async def check_and_complete(self, db: AsyncSession, attempt_id: uuid.UUID) -> dict:
        result = await db.execute(
            select(MissionAttempt).where(MissionAttempt.id == attempt_id)
        )
        attempt = result.scalar_one_or_none()
        if not attempt or attempt.status != "in_progress":
            raise ValueError("진행 중인 시도가 없습니다")

        mission_result = await db.execute(
            select(Mission).where(Mission.id == attempt.mission_id)
        )
        mission = mission_result.scalar_one_or_none()

        namespace = f"user-{attempt.user_id}"
        validation = await self._validation_for(attempt.environment).check_resolution(mission.chaos_type, namespace)

        if validation.is_resolved:
            now = datetime.now(timezone.utc)
            attempt.status = "completed"
            attempt.end_time = now
            attempt.final_score = self._scoring.calculate_score(
                mission.base_score, attempt.start_time, now,
                attempt.hints_used, mission.hint_penalty,
            )
            MISSION_COMPLETIONS.labels(str(mission.level)).inc()
            await self._cleanup_chaos(attempt)
            await db.commit()
            await db.refresh(attempt)
            return {"attempt": attempt, "message": f"미션 완료! 점수: {attempt.final_score}점"}

        return {"attempt": attempt, "message": validation.message}

    async def abandon_mission(self, db: AsyncSession, user_id: uuid.UUID) -> MissionAttempt:
        attempt = await self.get_active_attempt(db, user_id)
        if not attempt:
            raise ValueError("진행 중인 미션이 없습니다")

        attempt.status = "abandoned"
        attempt.end_time = datetime.now(timezone.utc)
        attempt.final_score = 0
        await self._cleanup_chaos(attempt)
        await db.commit()
        await db.refresh(attempt)
        return attempt

    async def force_complete(
        self, db: AsyncSession, attempt: MissionAttempt, *, forced_by: str
    ) -> MissionAttempt:
        """검증 없이 완료 처리한다(어드민 시연용).

        정상 완료와 같은 점수식·장애 정리를 거친다. 검증을 건너뛴 사실은
        last_validation_result 에 남겨 나중에 정상 완료와 구분할 수 있게 한다.
        """
        if attempt.status != "in_progress" or attempt.attempt_type != "static_mission":
            raise ValueError("진행 중인 고정 미션이 없습니다")
        mission = (
            await db.execute(select(Mission).where(Mission.id == attempt.mission_id))
        ).scalar_one()

        now = datetime.now(timezone.utc)
        attempt.status = "completed"
        attempt.end_time = now
        attempt.final_score = self._scoring.calculate_score(
            mission.base_score, attempt.start_time, now,
            attempt.hints_used, mission.hint_penalty,
        )
        attempt.last_validation_result = {
            "resolved": True,
            "forced": True,
            "forced_by": forced_by,
            "environment": attempt.environment,
            "checked_at": now.isoformat(),
        }
        MISSION_COMPLETIONS.labels(str(mission.level)).inc()
        await self._cleanup_chaos(attempt)
        await db.commit()
        await db.refresh(attempt)
        return attempt

    async def use_hint(self, db: AsyncSession, attempt_id: uuid.UUID) -> MissionAttempt:
        result = await db.execute(
            select(MissionAttempt).where(MissionAttempt.id == attempt_id)
        )
        attempt = result.scalar_one_or_none()
        if not attempt or attempt.status != "in_progress":
            raise ValueError("진행 중인 시도가 없습니다")
        if attempt.hints_used >= MAX_HINT_LEVEL:
            raise ValueError(HINT_LIMIT_MESSAGE)

        attempt.hints_used += 1
        await db.commit()
        await db.refresh(attempt)
        return attempt

    async def _cleanup_chaos(self, attempt: MissionAttempt) -> None:
        """DB 에 저장된 chaos_id 로 되돌린다.

        서버가 재시작돼 프로세스 메모리가 비어 있어도 동작해야 한다.
        """
        if not attempt.chaos_id:
            return
        injector = self._injector_for(attempt.environment)
        # revert 성공 시에만 chaos_id 를 비운다. 실패했는데 비우면 장애가 영구히 남고
        # reconciliation 도 재시도하지 못한다.
        if await injector.revert(attempt.chaos_id, namespace_for(attempt.user_id)):
            attempt.chaos_id = None
