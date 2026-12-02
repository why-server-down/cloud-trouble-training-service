"""어드민 API (ADMIN_USERNAMES 계정만).

시연 중 막힌 미션을 넘기거나(강제 완료·종료), 리허설을 반복하기 위해 진행도를
초기화한다. 대상 사용자는 경로의 user_id 로 받는다 — 자기 자신도 같은 경로로 다룬다.
"""
import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_admin
from app.core.database import get_db
from app.models import User
from app.schemas import AdminResetResponse, AdminUserSummary, MissionAttemptResponse
from app.services.admin_service import AdminError, AdminNotFound
from app.services.service_factory import get_admin_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin", tags=["admin"])


def _http_error(error: AdminError) -> HTTPException:
    code = status.HTTP_404_NOT_FOUND if isinstance(error, AdminNotFound) else status.HTTP_400_BAD_REQUEST
    return HTTPException(status_code=code, detail=str(error))


@router.get("/users", response_model=list[AdminUserSummary])
async def list_users(
    _: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    return await get_admin_service().list_users(db)


@router.post("/users/{user_id}/attempt/complete", response_model=MissionAttemptResponse)
async def complete_active_attempt(
    user_id: uuid.UUID,
    admin: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """진행 중 시도를 검증 없이 완료 처리한다. 점수는 정상 완료와 같은 식으로 계산한다."""
    try:
        attempt = await get_admin_service().complete_active(db, user_id, forced_by=admin.username)
    except AdminError as e:
        raise _http_error(e)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    logger.info("admin forced completion", extra={"attempt_id": str(attempt.id)})
    return attempt


@router.post("/users/{user_id}/attempt/abandon", response_model=MissionAttemptResponse)
async def abandon_active_attempt(
    user_id: uuid.UUID,
    _: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """진행 중 시도를 포기 처리하고 주입된 장애를 되돌린다."""
    try:
        attempt = await get_admin_service().abandon_active(db, user_id)
    except AdminError as e:
        raise _http_error(e)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    logger.info("admin abandoned attempt", extra={"attempt_id": str(attempt.id)})
    return attempt


@router.post("/users/{user_id}/reset", response_model=AdminResetResponse)
async def reset_progress(
    user_id: uuid.UUID,
    _: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """시도·AI 시나리오·튜터 대화를 지워 진행도를 처음으로 되돌린다. 계정은 남긴다."""
    try:
        result = await get_admin_service().reset_progress(db, user_id)
    except AdminError as e:
        raise _http_error(e)
    logger.info(
        "admin reset progress",
        extra={"attempts_deleted": result.attempts_deleted, "scenarios_deleted": result.scenarios_deleted},
    )
    return AdminResetResponse(**result.__dict__)
