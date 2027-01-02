import os
import hmac
import hashlib
import base64
import time
import secrets
import threading
from collections import defaultdict
from urllib.parse import urlparse
from fastapi import Request

COOKIE_NAME = "ic_session"
SESSION_MAX_AGE_SECONDS = 60 * 60 * 24 * 14  # 14 days
ACTION_TOKEN_MAX_AGE_SECONDS = 60 * 60 * 24 * 90  # 90 days for emailed/SMS invoice action links
PBKDF2_ITERATIONS = 600_000  # OWASP-recommended PBKDF2-HMAC-SHA256 work factor
MAX_PASSWORD_LENGTH = 128

_DUMMY_SALT = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
_rate_lock = threading.Lock()
_rate_buckets: dict[str, list[float]] = defaultdict(list)
_signing_key_warned = False


def _get_signing_key() -> bytes:
    global _signing_key_warned
    explicit = (os.getenv("SESSION_SECRET") or "").strip()
    if explicit:
        return hashlib.sha256(explicit.encode("utf-8")).digest()

    if not _signing_key_warned:
        _signing_key_warned = True
        print("[SECURITY WARN] SESSION_SECRET is not set! Set a 32+ char SESSION_SECRET in your environment variables.")
    seed = f"{os.getenv('CRON_SECRET', '')}:{os.getenv('DATABASE_URL', '')}:{os.getenv('GEMINI_API_KEY', '')}:ic-auth-v4"
    return hashlib.sha256(seed.encode("utf-8")).digest()


def validate_password_strength(password: str) -> tuple[bool, str]:
    if not password or len(password) < 8:
        return False, "Password must be at least 8 characters long."
    if len(password) > MAX_PASSWORD_LENGTH:
        return False, f"Password must be under {MAX_PASSWORD_LENGTH} characters."
    return True, ""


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
    if not password or len(password) > MAX_PASSWORD_LENGTH or not stored_hash:
        return False
    try:
        algo, iters_str, salt, hash_hex = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iters = int(iters_str)
        if iters < 100_000 or iters > 2_000_000:
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt.encode("utf-8"),
            iters,
        )
        return secrets.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


def verify_password_dummy(password: str) -> None:
    """Burns equivalent CPU time when an email doesn't exist to prevent timing enumeration."""
    safe_pw = (password or "dummy")[:MAX_PASSWORD_LENGTH]
    hashlib.pbkdf2_hmac("sha256", safe_pw.encode("utf-8"), _DUMMY_SALT.encode("utf-8"), 200_000)


def password_fingerprint(password_hash: str) -> str:
    """Short non-reversible hash bound into cookies so password changes invalidate all old sessions."""
    return hashlib.sha256((password_hash or "").encode("utf-8")).hexdigest()[:16]


def verify_session_fingerprint(password_hash: str, token_fp: str) -> bool:
    if not password_hash or not token_fp:
        return False
    return secrets.compare_digest(password_fingerprint(password_hash), token_fp)


def create_session_token(user_id: int, workspace_id: int, password_hash: str) -> str:
    fp = password_fingerprint(password_hash)
    payload = f"{user_id}:{workspace_id}:{int(time.time())}:{fp}"
    sig = hmac.new(_get_signing_key(), payload.encode("utf-8"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{payload}.{sig_b64}"


def parse_session_token(token: str) -> tuple[int, int, str] | None:
    if not token or "." not in token:
        return None
    try:
        payload, sig_b64 = token.rsplit(".", 1)
        user_id_str, ws_id_str, ts_str, fp = payload.split(":", 3)
        user_id, ws_id, ts = int(user_id_str), int(ws_id_str), int(ts_str)
    except ValueError:
        return None

    now = time.time()
    if (now - ts) > SESSION_MAX_AGE_SECONDS or ts > (now + 300):
        return None

    expected_sig = hmac.new(_get_signing_key(), payload.encode("utf-8"), hashlib.sha256).digest()
    expected_b64 = base64.urlsafe_b64encode(expected_sig).decode("ascii").rstrip("=")
    if not secrets.compare_digest(sig_b64, expected_b64):
        return None
    return user_id, ws_id, fp


def get_session_from_request(request: Request) -> tuple[int, int, str] | None:
    token = request.cookies.get(COOKIE_NAME, "")
    return parse_session_token(token)


# --- SIGNED 1-TAP INVOICE ACTION LINKS (/act/<token>) ---
def invoice_number_fingerprint(invoice_number: str) -> str:
    return hashlib.sha256((invoice_number or "").strip().encode("utf-8")).hexdigest()[:12]


def verify_invoice_number_fp(invoice_number: str, token_fp: str) -> bool:
    if not invoice_number or not token_fp:
        return False
    return secrets.compare_digest(invoice_number_fingerprint(invoice_number), token_fp)


def create_action_token(invoice_id: int, workspace_id: int, invoice_number: str) -> str:
    inv_fp = invoice_number_fingerprint(invoice_number)
    payload = f"{int(invoice_id)}.{int(workspace_id)}.{int(time.time())}.{inv_fp}"
    sig = hmac.new(_get_signing_key(), f"act:{payload}".encode("utf-8"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{payload}.{sig_b64}"


def parse_action_token(token: str) -> tuple[int, int, str] | None:
    if not token or "." not in token:
        return None
    try:
        payload, sig_b64 = token.rsplit(".", 1)
        inv_id_str, ws_id_str, ts_str, inv_fp = payload.split(".", 3)
        inv_id, ws_id, ts = int(inv_id_str), int(ws_id_str), int(ts_str)
    except ValueError:
        return None

    now = time.time()
    if (now - ts) > ACTION_TOKEN_MAX_AGE_SECONDS or ts > (now + 300):
        return None

    expected_sig = hmac.new(_get_signing_key(), f"act:{payload}".encode("utf-8"), hashlib.sha256).digest()
    expected_b64 = base64.urlsafe_b64encode(expected_sig).decode("ascii").rstrip("=")
    if not secrets.compare_digest(sig_b64, expected_b64):
        return None
    return inv_id, ws_id, inv_fp


# --- COMPACT SIGNED TELEGRAM CLIENT LINKING TOKENS (<= 64 chars) ---
def create_telegram_client_token(invoice_id: int, workspace_id: int) -> str:
    payload = f"{int(invoice_id)}_{int(workspace_id)}"
    sig = hmac.new(_get_signing_key(), f"tg_inv:{payload}".encode("utf-8"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")[:22]
    return f"{payload}_{sig_b64}"


def parse_telegram_client_token(token: str) -> tuple[int, int] | None:
    if not token:
        return None
    parts = token.split("_", 2)
    if len(parts) != 3:
        return None
    try:
        inv_id, ws_id = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    provided_sig = parts[2]
    payload = f"{inv_id}_{ws_id}"
    expected_sig = hmac.new(_get_signing_key(), f"tg_inv:{payload}".encode("utf-8"), hashlib.sha256).digest()
    expected_b64 = base64.urlsafe_b64encode(expected_sig).decode("ascii").rstrip("=")[:22]
    if not secrets.compare_digest(provided_sig, expected_b64):
        return None
    return inv_id, ws_id


def generate_one_time_token() -> tuple[str, str]:
    """Returns (raw_token_for_email_or_link, sha256_hash_for_database)."""
    raw = secrets.token_urlsafe(32)
    return raw, hash_token(raw)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256((raw_token or "").encode("utf-8")).hexdigest()


def is_https_request(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or proto == "https"


def get_client_ip(request: Request) -> str:
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def check_rate_limit(bucket_key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
    """
    Thread-safe sliding-window rate limiter.
    Returns (allowed, retry_after_seconds).
    """
    now = time.time()
    cutoff = now - window_seconds
    with _rate_lock:
        timestamps = [t for t in _rate_buckets[bucket_key] if t > cutoff]
        if len(timestamps) >= limit:
            _rate_buckets[bucket_key] = timestamps
            retry_after = max(1, int(window_seconds - (now - timestamps[0])))
            return False, retry_after
        timestamps.append(now)
        _rate_buckets[bucket_key] = timestamps
        if len(_rate_buckets) > 5000:
            stale = [k for k, v in _rate_buckets.items() if not v or v[-1] <= cutoff]
            for k in stale:
                _rate_buckets.pop(k, None)
        return True, 0


def is_same_origin_request(request: Request) -> bool:
    """Blocks cross-site POST (CSRF) by verifying Origin/Referer against the app host."""
    expected_hosts = set()
    for hdr in ("x-forwarded-host", "host"):
        val = (request.headers.get(hdr) or "").split(",")[0].strip().lower()
        if val:
            expected_hosts.add(val)

    app_base = (os.getenv("APP_BASE_URL") or "").strip()
    if app_base:
        parsed_base = urlparse(app_base)
        if parsed_base.netloc:
            expected_hosts.add(parsed_base.netloc.lower())

    origin = (request.headers.get("origin") or "").strip()
    if origin and origin != "null":
        origin_host = (urlparse(origin).netloc or "").lower()
        return origin_host in expected_hosts

    referer = (request.headers.get("referer") or "").strip()
    if referer:
        ref_host = (urlparse(referer).netloc or "").lower()
        return ref_host in expected_hosts

    fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if fetch_site and fetch_site not in ("same-origin", "same-site", "none"):
        return False
    return True