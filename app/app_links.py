"""모바일 앱과 이 도메인을 연결하는 설정: /.well-known 파일과 패스키 origin 허용 목록.

아이폰 앱은 웹과 같은 https origin을 보내므로 연결 파일만 있으면 된다. 안드로이드 앱은
서명 인증서마다 다른 `android:apk-key-hash:...` origin을 보내므로, 같은 지문 설정에서
연결 파일과 허용 origin을 함께 만든다.
"""
import base64
import logging
import re
from typing import List, Optional

from app import config

logger = logging.getLogger(__name__)

APPLE_PATH = "/.well-known/apple-app-site-association"
ANDROID_PATH = "/.well-known/assetlinks.json"
PATHS = (APPLE_PATH, ANDROID_PATH)

_APPLE_APP_ID = re.compile(r"[A-Z0-9]{10}\.[A-Za-z0-9.-]+")
_SHA256_HEX = re.compile(r"[0-9A-F]{64}")


def _split(raw: str) -> List[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


def apple_app_ids() -> List[str]:
    return [i for i in _split(config.APPLE_APP_IDS) if _APPLE_APP_ID.fullmatch(i)]


def android_fingerprints() -> List[str]:
    """콜론 없는 대문자 16진수 지문. 형식이 틀린 값은 뺀다."""
    normalized = [i.replace(":", "").upper() for i in _split(config.ANDROID_CERT_SHA256)]
    return [f for f in normalized if _SHA256_HEX.fullmatch(f)]


def allowed_origins() -> List[str]:
    origins = _split(config.RP_ORIGIN)
    for fingerprint in android_fingerprints():
        digest = base64.urlsafe_b64encode(bytes.fromhex(fingerprint)).decode().rstrip("=")
        origins.append(f"android:apk-key-hash:{digest}")
    return origins


def association_file(path: str) -> Optional[object]:
    """연결 파일 내용. 아직 설정하지 않았으면 None."""
    if path == APPLE_PATH:
        app_ids = apple_app_ids()
        return {"webcredentials": {"apps": app_ids}} if app_ids else None

    fingerprints = android_fingerprints()
    if not config.ANDROID_PACKAGE_NAME or not fingerprints:
        return None
    return [{
        "relation": [
            "delegate_permission/common.handle_all_urls",
            "delegate_permission/common.get_login_creds",
        ],
        "target": {
            "namespace": "android_app",
            "package_name": config.ANDROID_PACKAGE_NAME,
            "sha256_cert_fingerprints": [
                ":".join(f[i:i + 2] for i in range(0, 64, 2)) for f in fingerprints
            ],
        },
    }]


def log_problems() -> None:
    """잘못 적은 값은 웹 로그인까지 막지 않도록 무시하고, 시작할 때 로그로 알린다."""
    if len(apple_app_ids()) != len(_split(config.APPLE_APP_IDS)):
        logger.error("[app_links] APPLE_APP_IDS 형식 오류: TeamID(10자).번들ID 형식이어야 합니다")
    if len(android_fingerprints()) != len(_split(config.ANDROID_CERT_SHA256)):
        logger.error("[app_links] ANDROID_CERT_SHA256 형식 오류: SHA-256 지문이어야 합니다")
    if bool(config.ANDROID_PACKAGE_NAME) != bool(android_fingerprints()):
        logger.error("[app_links] ANDROID_PACKAGE_NAME과 ANDROID_CERT_SHA256은 함께 설정해야 합니다")
