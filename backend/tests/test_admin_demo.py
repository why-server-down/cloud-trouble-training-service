"""어드민 시연 기능: 권한, 잠금 해제, 강제 완료, 진행도 초기화.

권한은 ADMIN_USERNAMES 로만 정해진다. 일반 사용자가 관리 API 에 닿거나 잠금을
건너뛰는 경로가 생기지 않는지, 강제 완료가 장애 정리를 빠뜨리지 않는지,
초기화가 되돌리지 못한 장애의 기록을 지우지 않는지를 고정한다.
"""
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import HTTPException

from app.api.deps import get_current_admin, get_current_user
from app.core.admin import is_admin
from app.core.config import settings
from app.core.database import get_db
from app.main import app
from app.services.admin_service import AdminError, AdminService
from app.services.mission_service import MissionService


class _User:
    def __init__(self, username):
        self.id = uuid.uuid4()
        self.username = username
        self.created_at = datetime(2026, 12, 1, tzinfo=timezone.utc)


@pytest.fixture
def admins(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_USERNAMES", " admin , demo ,")


class TestAdminIdentity:
    def test_usernames_are_trimmed_and_empty_entries_dropped(self, admins):
        assert settings.admin_usernames == frozenset({"admin", "demo"})

    def test_only_listed_usernames_are_admin(self, admins):
        assert is_admin(_User("admin"))
        assert not is_admin(_User("Admin"))  # 대소문자를 구분한다
        assert not is_admin(_User("admin2"))

    def test_no_admin_when_unset(self, monkeypatch):
        monkeypatch.setattr(settings, "ADMIN_USERNAMES", "")
        assert not is_admin(_User(""))
        assert not is_admin(_User("admin"))

    @pytest.mark.asyncio
    async def test_dependency_rejects_non_admin_with_403(self, admins):
        with pytest.raises(HTTPException) as exc:
            await get_current_admin(_User("player"))
        assert exc.value.status_code == 403
        assert (await get_current_admin(_User("admin"))).username == "admin"


class TestAdminApiRequiresAdmin:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "method, path",
        [
            ("get", "/api/admin/users"),
            ("post", f"/api/admin/users/{uuid.uuid4()}/attempt/complete"),
            ("post", f"/api/admin/users/{uuid.uuid4()}/attempt/abandon"),
            ("post", f"/api/admin/users/{uuid.uuid4()}/reset"),
        ],
    )
    async def test_regular_user_gets_403(self, admins, method, path):
        player = _User("player")
        app.dependency_overrides[get_current_user] = lambda: player
        app.dependency_overrides[get_db] = lambda: object()  # 닿으면 안 된다
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                response = await getattr(client, method)(path)
        finally:
            app.dependency_overrides.clear()
        assert response.status_code == 403


# ── 고정 미션 잠금 ───────────────────────────────────────────────────────


class _Mission:
    def __init__(self, level, **fields):
        self.id = uuid.uuid4()
        self.level = level
        self.environment = "kubernetes"
        self.chaos_type = "pod_failure"
        self.base_score = 100
        self.hint_penalty = 10
        self.__dict__.update(fields)


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows

    def scalar_one(self):
        assert len(self._rows) == 1
        return self._rows[0]

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _ListDB:
    """list_missions 의 두 조회: 미션 목록, 완료한 레벨."""

    def __init__(self, missions, completed_levels):
        self.missions = missions
        self.completed_levels = completed_levels

    async def execute(self, statement):
        if "mission_attempts" in str(statement):
            return _Rows(list(self.completed_levels))
        return _Rows(self.missions)


def _mission_service(injector=None, scoring=None):
    return MissionService(
        injector_for=lambda env: injector,
        validation_for=lambda env: None,
        scoring_service=scoring,
    )


class TestMissionLocks:
    @pytest.mark.asyncio
    async def test_admin_sees_every_level_unlocked(self, admins):
        db = _ListDB([_Mission(level) for level in (1, 2, 3, 4)], completed_levels=[])
        listed = await _mission_service().list_missions(db, _User("admin"))
        assert [m["is_unlocked"] for m in listed] == [True, True, True, True]

    @pytest.mark.asyncio
    async def test_regular_user_keeps_sequential_lock(self, admins):
        db = _ListDB([_Mission(level) for level in (1, 2, 3, 4)], completed_levels=[1])
        listed = await _mission_service().list_missions(db, _User("player"))
        assert [m["is_unlocked"] for m in listed] == [True, True, False, False]


# ── 강제 완료 ────────────────────────────────────────────────────────────


class _Attempt:
    def __init__(self, user_id, mission_id, **fields):
        self.id = uuid.uuid4()
        self.user_id = user_id
        self.mission_id = mission_id
        self.scenario_id = None
        self.attempt_type = "static_mission"
        self.environment = "kubernetes"
        self.status = "in_progress"
        self.start_time = datetime.now(timezone.utc) - timedelta(minutes=3)
        self.end_time = None
        self.final_score = None
        self.hints_used = 1
        self.chaos_id = "pod-failure-abcd1234"
        self.last_validation_result = None
        self.__dict__.update(fields)


class _Injector:
    def __init__(self, revert_ok=True):
        self.revert_ok = revert_ok
        self.reverted = []

    async def revert(self, chaos_id, namespace):
        self.reverted.append((chaos_id, namespace))
        return self.revert_ok


class _Scoring:
    def calculate_score(self, base, start, end, hints, penalty):
        return base - hints * penalty


class _OneRowDB:
    def __init__(self, row):
        self.row = row
        self.commits = 0

    async def execute(self, statement):
        return _Rows([self.row])

    async def commit(self):
        self.commits += 1

    async def refresh(self, obj):
        pass


class TestForceComplete:
    @pytest.mark.asyncio
    async def test_completes_with_normal_score_and_reverts_chaos(self):
        mission = _Mission(2)
        user_id = uuid.uuid4()
        attempt = _Attempt(user_id, mission.id)
        injector = _Injector()
        db = _OneRowDB(mission)

        await _mission_service(injector, _Scoring()).force_complete(db, attempt, forced_by="admin")

        assert attempt.status == "completed"
        assert attempt.final_score == 90  # 100 - 힌트 1 x 10, 정상 완료와 같은 식
        assert attempt.end_time is not None
        # 장애를 되돌리고 chaos_id 를 비운다(정리를 빠뜨리면 클러스터에 고아가 남는다)
        assert injector.reverted == [("pod-failure-abcd1234", f"user-{user_id}")]
        assert attempt.chaos_id is None
        # 검증을 건너뛴 완료는 기록으로 구분된다
        assert attempt.last_validation_result["forced"] is True
        assert attempt.last_validation_result["forced_by"] == "admin"
        assert db.commits == 1

    @pytest.mark.asyncio
    async def test_rejects_finished_attempt(self):
        mission = _Mission(1)
        attempt = _Attempt(uuid.uuid4(), mission.id, status="completed")
        with pytest.raises(ValueError):
            await _mission_service(_Injector(), _Scoring()).force_complete(
                _OneRowDB(mission), attempt, forced_by="admin"
            )


# ── 진행도 초기화 ────────────────────────────────────────────────────────


class _ResetDB:
    """reset_progress 의 조회 순서를 흉내 낸다: 사용자 → 진행 중 시도 → 남은 장애 수 → 삭제."""

    def __init__(self, user, active, leftover):
        self.user = user
        self.active = active
        self.leftover = leftover
        self.deleted_tables = []
        self.commits = 0

    async def execute(self, statement):
        sql = str(statement)
        if sql.startswith("DELETE"):
            self.deleted_tables.append(statement.table.name)
            result = type("R", (), {"rowcount": 2})()
            return result
        if "count(" in sql:
            return type("R", (), {"scalar_one": lambda _: self.leftover})()
        if "FROM users" in sql:
            return _Rows([self.user])
        return _Rows([self.active] if self.active else [])

    async def commit(self):
        self.commits += 1


class _AbandonRecorder:
    def __init__(self):
        self.abandoned = []

    async def abandon_mission(self, db, user_id):
        self.abandoned.append(user_id)


class TestResetProgress:
    @pytest.mark.asyncio
    async def test_closes_active_attempt_then_deletes_in_fk_order(self):
        user = _User("player")
        missions = _AbandonRecorder()
        db = _ResetDB(user, _Attempt(user.id, uuid.uuid4()), leftover=0)

        result = await AdminService(missions, object()).reset_progress(db, user.id)

        assert missions.abandoned == [user.id]
        assert db.deleted_tables == [
            "tutor_messages", "mission_attempts", "validation_rules", "generated_scenarios",
        ]
        assert result.active_attempt_closed is True
        assert db.commits == 1

    @pytest.mark.asyncio
    async def test_refuses_when_chaos_could_not_be_reverted(self):
        # 기록을 지우면 재시작 정리도 그 장애를 못 찾는다. 지우지 않고 실패해야 한다.
        user = _User("player")
        db = _ResetDB(user, None, leftover=1)

        with pytest.raises(AdminError):
            await AdminService(_AbandonRecorder(), object()).reset_progress(db, user.id)
        assert db.deleted_tables == []
        assert db.commits == 0
