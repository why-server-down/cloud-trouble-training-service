"""어드민 판별.

권한은 `ADMIN_USERNAMES` 설정(쉼표 구분 username)으로만 정한다. DB 컬럼을 두지 않으므로
마이그레이션 없이 배포 설정으로 켜고 끌 수 있다. 서비스 계층과 API 계층이 같이 쓰므로
`app.api` 가 아니라 여기에 둔다.
"""
from app.core.config import settings


def is_admin(user) -> bool:
    username = getattr(user, "username", None)
    return bool(username) and username in settings.admin_usernames
