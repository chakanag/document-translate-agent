"""앱 스토어 심사용 로그인.

심사 담당자는 패스키를 받을 수 없으므로, 정해진 계정 하나만 긴 코드로 로그인하게 한다.
서버에 REVIEW_CODE가 없으면 꺼져 있고, 다른 계정은 항상 패스키로만 로그인한다.
"""
import logging
import secrets
from typing import Optional

from app import config
from app.models import User
from app.storage import (
    count_users,
    create_user,
    delete_user_sessions,
    get_user_by_id,
    get_user_by_username,
    utc_now,
)

logger = logging.getLogger(__name__)

# 이름이 아니라 고정 ID로 구분한다. 같은 이름의 일반 계정이 이미 있어도 그 계정은 열리지 않는다.
REVIEW_USER_ID = "app-review-account"
MIN_CODE_LENGTH = 20


def enabled() -> bool:
    return bool(config.REVIEW_USERNAME) and len(config.REVIEW_CODE) >= MIN_CODE_LENGTH


def applies_to(username: str) -> bool:
    """이 사용자 이름이 코드로 로그인하는 심사용 계정인지."""
    if not enabled() or username != config.REVIEW_USERNAME:
        return False
    user = get_user_by_username(username)
    if user:
        return user.id == REVIEW_USER_ID and user.role != "admin"
    # 첫 가입자가 관리자가 되므로, 관리자가 생기기 전에는 심사용 계정을 만들지 않는다.
    return count_users() > 0


def verify(username: object, code: object) -> bool:
    if not isinstance(username, str) or not isinstance(code, str) or not applies_to(username.strip()):
        return False
    return secrets.compare_digest(code.strip().encode(), config.REVIEW_CODE.encode())


def get_or_create_user() -> User:
    """심사 담당자가 탈퇴를 시험해 계정이 지워졌으면 새로 만든다."""
    user = get_user_by_id(REVIEW_USER_ID)
    if user:
        return user
    now = utc_now()
    return create_user(User(
        id=REVIEW_USER_ID, username=config.REVIEW_USERNAME, email=None,
        role="user", isActive=True, createdAt=now, updatedAt=now,
    ))


def on_startup() -> None:
    """코드를 바꾸거나 지우고 다시 시작하면 예전 코드로 만든 로그인도 끝낸다."""
    delete_user_sessions(REVIEW_USER_ID)
    if config.REVIEW_CODE and not enabled():
        logger.warning("REVIEW_CODE가 %d자보다 짧아 심사용 로그인을 켜지 않았습니다", MIN_CODE_LENGTH)
    elif enabled():
        logger.info("심사용 로그인이 켜져 있습니다")


def is_review_user(user: Optional[User]) -> bool:
    return user is not None and user.id == REVIEW_USER_ID
