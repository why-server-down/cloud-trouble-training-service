from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core import environments
from app.core.admin import is_admin
from app.core.config import settings
from app.core.database import get_db
from app.models import User
from app.schemas import (
    MissionAttemptResponse,
    ScenarioCheckResponse,
    ScenarioGenerateRequest,
    ScenarioResponse,
    ScenarioStatusResponse,
    UnlockStatusResponse,
)
from app.services.service_factory import get_scenario_service

router = APIRouter(prefix="/api/scenarios", tags=["scenarios"])


@router.post("/start-random", response_model=ScenarioResponse)
async def start_random_scenario(
    body: ScenarioGenerateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """난이도 선택 → AI 시나리오 생성 + 장애 주입 원스텝."""
    if body.difficulty not in ("beginner", "intermediate", "advanced", "expert"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="유효하지 않은 난이도입니다. beginner / intermediate / advanced / expert 중 선택하세요",
        )

    try:
        environments.assert_implemented(body.environment)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    service = get_scenario_service()
    try:
        result = await service.start_random(
            db,
            current_user,
            body.difficulty,
            environment=body.environment,
            # 클라이언트가 보낸 demo_unlock 만으로 잠금을 풀 수 없게 한다. 서버 설정이
            # 켜져 있을 때만 시연용 해제를 허용한다(그 경우 어차피 전부 unlocked 다).
            # 어드민(ADMIN_USERNAMES)은 서버가 판단해 항상 연다.
            allow_demo_unlock=(body.demo_unlock and settings.DEMO_UNLOCK_AI_SCENARIOS)
            or is_admin(current_user),
            randomize=body.randomize,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))

    scenario = result["scenario"]
    # 요청 환경과 생성된 시나리오 환경이 어긋나면 그대로 응답하지 않는다.
    # 미구현 환경 요청을 kubernetes 로 fallback 하는 것을 막기 위한 방어선이다.
    if scenario.environment != body.environment:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"요청 환경('{body.environment}')과 생성된 시나리오 환경"
                f"('{scenario.environment}')이 일치하지 않습니다"
            ),
        )
    return ScenarioResponse(
        scenario_id=scenario.id,
        title=scenario.title,
        difficulty=scenario.difficulty,
        environment=scenario.environment,
        student_brief=scenario.student_brief,
        time_limit_seconds=scenario.time_limit,
        base_score=scenario.base_score,
        hint_penalty=scenario.hint_penalty,
        safety_status="accepted",
    )


@router.get("/status", response_model=ScenarioStatusResponse)
async def get_scenario_status(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """현재 진행 중인 AI 시나리오 상태 조회."""
    service = get_scenario_service()
    try:
        result = await service.get_status(db, current_user.id)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))

    attempt = result["attempt"]
    scenario = result["scenario"]
    return ScenarioStatusResponse(
        scenario_id=scenario.id,
        attempt_id=attempt.id,
        title=scenario.title,
        difficulty=scenario.difficulty,
        environment=scenario.environment,
        student_brief=scenario.student_brief,
        elapsed_seconds=result["elapsed_seconds"],
        remaining_seconds=result["remaining_seconds"],
        current_score=result["current_score"],
        hints_used=attempt.hints_used,
        status=attempt.status,
    )


@router.post("/current/check", response_model=ScenarioCheckResponse)
async def check_scenario(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """진행 중인 AI 시나리오 완료 검증."""
    service = get_scenario_service()
    try:
        result = await service.check_and_complete(db, current_user.id)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    return ScenarioCheckResponse(**result)


@router.post("/current/abandon")
async def abandon_scenario(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """진행 중인 AI 시나리오 포기."""
    service = get_scenario_service()
    try:
        return await service.abandon(db, current_user.id)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.post("/current/hint", response_model=MissionAttemptResponse)
async def use_hint(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """AI 시나리오 힌트 사용 (점수 감점)."""
    service = get_scenario_service()
    try:
        attempt = await service.use_hint(db, current_user.id)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return attempt


@router.post("/debug/resolve")
async def debug_resolve(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Mock 전용: AI 시나리오 수동 해결 트리거."""
    # 고정 미션의 /debug/resolve 와 같은 가드. mock 백엔드가 아니면 운영에서
    # 장애를 고치지 않고 완료 처리할 수 있으므로 404 로 숨긴다.
    if settings.VALIDATION_BACKEND != "mock":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    service = get_scenario_service()
    try:
        return await service.debug_resolve(db, current_user.id)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.get("/unlock-status", response_model=UnlockStatusResponse)
async def get_unlock_status(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """AI 문제 더 풀기 잠금 해제 상태 조회."""
    service = get_scenario_service()
    result = await service.check_unlock_status(db, current_user.id)
    if is_admin(current_user):
        # 진행 수치는 그대로 보여주고 잠금만 연다.
        result = {**result, "unlocked": True}
    return UnlockStatusResponse(**result)
