import os
import hmac
import hashlib
import base64
import time
import secrets
from fastapi import Request

COOKIE_NAME = "ic_session"
SESSION_MAX_AGE_SECONDS = 60 * 60 * 24 * 14  # 14 days
PBKDF2_ITERATIONS = 200_000


def _get_signing_key() -> bytes:
    explicit = (os.getenv("SESSION_SECRET") or "").strip()
    if explicit:
        return explicit.encode("utf-8")
    seed = f"{os.getenv('CRON_SECRET', '')}:{os.getenv('GEMINI_API_KEY', '')}:invoice-chaser-auth-v3"
    return hashlib.sha256(seed.encode("utf-8")).digest()


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        PBKDF2_ITERATIONS,
    )
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, iters_str, salt, hash_hex = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt.encode("utf-8"),
            int(iters_str),
        )
        return secrets.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


def create_session_token(user_id: int, workspace_id: int) -> str:
    payload = f"{user_id}:{workspace_id}:{int(time.time())}"
    sig = hmac.new(_get_signing_key(), payload.encode("utf-8"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{payload}.{sig_b64}"


def parse_session_token(token: str) -> tuple[int, int] | None:
    if not token or "." not in token:
        return None
    try:
        payload, sig_b64 = token.rsplit(".", 1)
        user_id_str, ws_id_str, ts_str = payload.split(":", 2)
        user_id, ws_id, ts = int(user_id_str), int(ws_id_str), int(ts_str)
    except ValueError:
        return None

    if (time.time() - ts) > SESSION_MAX_AGE_SECONDS or ts > (time.time() + 300):
        return None

    expected_sig = hmac.new(_get_signing_key(), payload.encode("utf-8"), hashlib.sha256).digest()
    expected_b64 = base64.urlsafe_b64encode(expected_sig).decode("ascii").rstrip("=")
    if not secrets.compare_digest(sig_b64, expected_b64):
        return None
    return user_id, ws_id


def get_session_from_request(request: Request) -> tuple[int, int] | None:
    token = request.cookies.get(COOKIE_NAME, "")
    return parse_session_token(token)


def generate_one_time_token() -> tuple[str, str]:
    """Returns (raw_token_for_email, sha256_hash_for_database)."""
    raw = secrets.token_urlsafe(32)
    return raw, hash_token(raw)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256((raw_token or "").encode("utf-8")).hexdigest()


def is_https_request(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or "").lower()
    return request.url.scheme == "https" or proto == "https"