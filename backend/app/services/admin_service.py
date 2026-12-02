"""어드민 시연 도구: 사용자 현황, 진행 중 시도 강제 완료·종료, 진행도 초기화.

완료·종료는 고정 미션/AI 시나리오 서비스의 같은 경로(점수식·장애 정리)를 탄다.
여기서 attempt 상태를 직접 바꾸지 않는다 — 장애 정리를 빠뜨리면 클러스터에 고아가 남는다.
"""
import uuid
from dataclasses import dataclass

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.admin import is_admin
from app.models import (
    GeneratedScenario,
    Mission,
    MissionAttempt,
    TutorMessage,
    User,
    ValidationRule,
)
from app.services.mission_service import MissionService
from app.services.scenario_service import ScenarioService


class AdminError(ValueError):
    """사용자에게 그대로 보여줄 수 있는 실패. API 가 400/404 로 바꾼다."""


class AdminNotFound(AdminError):
    pass


@dataclass
class ResetResult:
    username: str
    attempts_deleted: int
    scenarios_deleted: int
    active_attempt_closed: bool


class AdminService:
    def __init__(self, mission_service: MissionService, scenario_service: ScenarioService):
        self._missions = mission_service
        self._scenarios = scenario_service

    # ── 조회 ──────────────────────────────────────────────────────────────

    async def list_users(self, db: AsyncSession) -> list[dict]:
        users = (await db.execute(select(User).order_by(User.created_at))).scalars().all()

        stats = {
            row.user_id: (row.completed, row.total_score)
            for row in await db.execute(
                select(
                    MissionAttempt.user_id,
                    func.count(MissionAttempt.id).label("completed"),
                    func.coalesce(func.sum(MissionAttempt.final_score), 0).label("total_score"),
                )
                .where(MissionAttempt.status == "completed")
                .group_by(MissionAttempt.user_id)
            )
        }

        active_rows = await db.execute(
            select(MissionAttempt, Mission.name, GeneratedScenario.title)
            .outerjoin(Mission, Mission.id == MissionAttempt.mission_id)
            .outerjoin(GeneratedScenario, GeneratedScenario.id == MissionAttempt.scenario_id)
            .where(MissionAttempt.status == "in_progress")
        )
        active = {
            attempt.user_id: {
                "id": attempt.id,
                "attempt_type": attempt.attempt_type,
                "environment": attempt.environment,
                "title": mission_name or scenario_title,
                "start_time": attempt.start_time,
            }
            for attempt, mission_name, scenario_title in active_rows
        }

        return [
            {
                "id": user.id,
                "username": user.username,
                "created_at": user.created_at,
                "is_admin": is_admin(user),
                "completed": stats.get(user.id, (0, 0))[0],
                "total_score": int(stats.get(user.id, (0, 0))[1]),
                "active_attempt": active.get(user.id),
            }
            for user in users
        ]

    # ── 진행 중 시도 ──────────────────────────────────────────────────────

    async def complete_active(
        self, db: AsyncSession, user_id: uuid.UUID, *, forced_by: str
    ) -> MissionAttempt:
        attempt = await self._active_attempt(db, user_id)
        if attempt.attempt_type == "ai_scenario":
            return await self._scenarios.force_complete(db, attempt, forced_by=forced_by)
        return await self._missions.force_complete(db, attempt, forced_by=forced_by)

    async def abandon_active(self, db: AsyncSession, user_id: uuid.UUID) -> MissionAttempt:
        attempt = await self._active_attempt(db, user_id)
        if attempt.attempt_type == "ai_scenario":
            await self._scenarios.abandon(db, user_id)
            await db.refresh(attempt)
            return attempt
        return await self._missions.abandon_mission(db, user_id)

    # ── 진행도 초기화 ────────────────────────────────────────────────────

    async def reset_progress(self, db: AsyncSession, user_id: uuid.UUID) -> ResetResult:
        """시도·AI 시나리오·튜터 대화를 지워 처음 상태로 되돌린다.

        진행 중 시도가 있으면 먼저 포기 처리해 주입된 장애를 되돌린다. 되돌리지 못한
        장애(chaos_id 가 남은 시도)가 있으면 **지우지 않고 실패한다** — 기록을 지우면
        재시작 정리(reconciliation)도 그 장애를 찾을 수 없어 클러스터에 영구히 남는다.
        """
        user = await self._user(db, user_id)

        closed = False
        try:
            await self._active_attempt(db, user_id)
        except AdminNotFound:
            pass
        else:
            await self.abandon_active(db, user_id)
            closed = True

        leftover = (
            await db.execute(
                select(func.count(MissionAttempt.id)).where(
                    MissionAttempt.user_id == user_id,
                    MissionAttempt.chaos_id.is_not(None),
                )
            )
        ).scalar_one()
        if leftover:
            raise AdminError(
                f"되돌리지 못한 장애가 {leftover}건 남아 있어 초기화하지 않았습니다. "
                "클러스터 상태를 확인한 뒤 다시 시도하세요."
            )

        attempt_ids = select(MissionAttempt.id).where(MissionAttempt.user_id == user_id)
        scenario_ids = select(GeneratedScenario.id).where(GeneratedScenario.user_id == user_id)

        # FK 순서: tutor_messages → mission_attempts → validation_rules → generated_scenarios
        await db.execute(delete(TutorMessage).where(TutorMessage.attempt_id.in_(attempt_ids)))
        attempts_deleted = (
            await db.execute(delete(MissionAttempt).where(MissionAttempt.user_id == user_id))
        ).rowcount
        await db.execute(delete(ValidationRule).where(ValidationRule.scenario_id.in_(scenario_ids)))
        scenarios_deleted = (
            await db.execute(delete(GeneratedScenario).where(GeneratedScenario.user_id == user_id))
        ).rowcount
        await db.commit()

        return ResetResult(
            username=user.username,
            attempts_deleted=attempts_deleted or 0,
            scenarios_deleted=scenarios_deleted or 0,
            active_attempt_closed=closed,
        )

    # ── 내부 ──────────────────────────────────────────────────────────────

    @staticmethod
    async def _user(db: AsyncSession, user_id: uuid.UUID) -> User:
        user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
        if user is None:
            raise AdminNotFound("사용자를 찾을 수 없습니다")
        return user

    async def _active_attempt(self, db: AsyncSession, user_id: uuid.UUID) -> MissionAttempt:
        await self._user(db, user_id)
        attempt = (
            await db.execute(
                select(MissionAttempt).where(
                    MissionAttempt.user_id == user_id,
                    MissionAttempt.status == "in_progress",
                )
            )
        ).scalar_one_or_none()
        if attempt is None:
            raise AdminNotFound("진행 중인 시도가 없습니다")
        return attempt
