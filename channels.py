import os
import re
import html
import smtplib
import imaplib
import email
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.header import decode_header
from email.utils import formataddr, make_msgid, parseaddr
from urllib.parse import quote, urlparse
import requests
from database import reload_env

reload_env()

AT_LIVE_SMS_URL = "https://api.africastalking.com/version1/messaging"
_cached_tg_bot_username: str | None = None


def is_dry_run() -> bool:
    return (os.getenv("DRY_RUN", "true") or "true").strip().lower() == "true"


def app_base_url() -> str:
    return (os.getenv("APP_BASE_URL") or "").strip().rstrip("/")


def default_phone_country_code() -> str:
    raw = re.sub(r"[^\d]", "", os.getenv("DEFAULT_PHONE_COUNTRY_CODE") or "254")
    return raw or "254"


def _brevo_api_key() -> str:
    return (os.getenv("BREVO_API_KEY") or "").strip()


def _sender_email() -> str:
    return (os.getenv("BREVO_SENDER_EMAIL") or os.getenv("EMAIL_ADDRESS") or "").strip()


def is_brevo_configured() -> bool:
    key = _brevo_api_key()
    sender = _sender_email()
    return bool(key and sender and "@" in sender and not key.startswith("your"))


def is_smtp_configured() -> bool:
    addr = (os.getenv("EMAIL_ADDRESS") or "").strip()
    pw = (os.getenv("EMAIL_APP_PASSWORD") or "").strip()
    return bool(addr and pw and "xxxx" not in pw and "yourtestagent" not in addr)


def is_imap_configured() -> bool:
    return is_smtp_configured()


def is_email_configured() -> bool:
    return is_brevo_configured() or is_smtp_configured()


def email_provider_name() -> str:
    if is_brevo_configured():
        return "Brevo HTTPS API"
    if is_smtp_configured():
        return "SMTP"
    return "Not Configured"


# --- PHONE NORMALIZATION ---
def clean_phone_digits(phone: str | None) -> str:
    return re.sub(r"[^\d]", "", phone or "")


def normalize_e164_phone(phone: str | None, default_cc: str | None = None) -> str:
    """
    Converts local or international numbers into E.164 format (+254712345678).
    Handles Kenya 07XXXXXXXX, 01XXXXXXXX, 7XXXXXXXX, 2547XXXXXXXX, 00254..., and +... numbers.
    """
    raw = (phone or "").strip()
    if not raw:
        return ""
    cc = re.sub(r"[^\d]", "", default_cc or default_phone_country_code()) or "254"
    digits = re.sub(r"[^\d]", "", raw)
    if not digits:
        return ""

    if raw.startswith("+"):
        return f"+{digits}" if len(digits) >= 8 else ""
    if digits.startswith("00") and len(digits) >= 10:
        return f"+{digits[2:]}"
    if digits.startswith(cc) and len(digits) >= len(cc) + 8:
        return f"+{digits}"
    if digits.startswith("0") and len(digits) in (9, 10, 11):
        return f"+{cc}{digits[1:]}"
    if cc == "254" and len(digits) == 9 and digits[0] in ("7", "1"):
        return f"+254{digits}"
    if len(digits) >= 10:
        return f"+{digits}"
    return ""


# --- WHATSAPP (FREE wa.me LINKS + GRAPH API v27.0) ---
def whatsapp_api_version() -> str:
    return (os.getenv("WHATSAPP_API_VERSION") or "v27.0").strip()


def is_whatsapp_api_configured() -> bool:
    return bool(
        (os.getenv("WHATSAPP_TOKEN") or "").strip()
        and (os.getenv("WHATSAPP_PHONE_NUMBER_ID") or "").strip()
    )


def build_whatsapp_me_link(phone: str | None, message: str) -> str | None:
    e164 = normalize_e164_phone(phone)
    digits = e164.lstrip("+") if e164 else clean_phone_digits(phone)
    if not digits:
        return None
    return f"https://wa.me/{digits}?text={quote(message or '')}"


# --- AFRICA'S TALKING LIVE (REAL-TIME PRODUCTION) SMS ---
def _at_username() -> str:
    return (os.getenv("AT_USERNAME") or "").strip()


def _at_api_key() -> str:
    return (os.getenv("AT_API_KEY") or "").strip()


def _at_sender_id(override: str = "") -> str:
    return (override or os.getenv("AT_SENDER_ID") or "").strip()


def at_webhook_token() -> str:
    return (os.getenv("AT_WEBHOOK_TOKEN") or "").strip()


def is_at_sandbox_username() -> bool:
    return _at_username().lower() == "sandbox"


def is_sms_configured() -> bool:
    user = _at_username()
    key = _at_api_key()
    if not user or not key:
        return False
    if user.lower() == "sandbox":
        return False
    if key.lower().startswith("your") or user.lower().startswith("your"):
        return False
    return True


def sms_provider_status() -> str:
    if is_at_sandbox_username():
        return "Sandbox Blocked (Use Live Username)"
    if is_sms_configured():
        return "Africa's Talking Live"
    return "Not Configured"


def send_sms(
    to_phone: str,
    message_text: str,
    sender_id: str = "",
    force_live: bool = False,
) -> tuple[bool, dict, str | None]:
    """
    Sends a real-time production SMS via Africa's Talking Live API.
    Explicitly refuses the 'sandbox' username so reminders never simulate delivery.
    Returns (success, metadata_dict, error_message).
    """
    e164 = normalize_e164_phone(to_phone)
    if not e164:
        return False, {}, "Invalid or missing phone number."

    clean_msg = re.sub(r"\s+", " ", (message_text or "").strip())
    if not clean_msg:
        return False, {}, "SMS message body is empty."

    if is_dry_run() and not force_live:
        print(f"\n[PRACTICE MODE - SMS LIVE] To: {e164} | From: {_at_sender_id(sender_id) or 'DEFAULT'}\n{clean_msg}\n{'-'*50}")
        return True, {"message_id": "dry_run", "status": "DryRun", "cost": "", "number": e164}, None

    username = _at_username()
    api_key = _at_api_key()
    if not username or not api_key:
        return False, {}, "SMS not configured. Set live AT_USERNAME and AT_API_KEY in Render Environment."
    if username.lower() == "sandbox":
        return False, {}, "AT_USERNAME is set to 'sandbox'. Switch to your live Africa's Talking production app username."

    payload: dict[str, str] = {
        "username": username,
        "to": e164,
        "message": clean_msg,
    }
    sid = _at_sender_id(sender_id)
    if sid:
        payload["from"] = sid

    headers = {
        "apiKey": api_key,
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
    }

    try:
        resp = requests.post(AT_LIVE_SMS_URL, headers=headers, data=payload, timeout=20)
        if resp.status_code not in (200, 201):
            detail = (resp.text or "")[:250]
            print(f"[AT SMS ERROR] HTTP {resp.status_code} to {e164}: {detail}")
            return False, {"status": f"HTTP {resp.status_code}", "number": e164}, f"Africa's Talking error ({resp.status_code}): {detail}"

        data = resp.json() if resp.content else {}
        sms_data = data.get("SMSMessageData") or {}
        recipients = sms_data.get("Recipients") or []
        if not recipients:
            msg_summary = sms_data.get("Message") or "No recipient status returned."
            return False, {"status": "Rejected", "number": e164}, f"Africa's Talking rejected SMS: {msg_summary}"

        rec = recipients[0]
        status_code = int(rec.get("statusCode") or 0)
        status_text = str(rec.get("status") or "Unknown")
        meta = {
            "message_id": str(rec.get("messageId") or ""),
            "status": status_text,
            "status_code": status_code,
            "cost": str(rec.get("cost") or ""),
            "number": str(rec.get("number") or e164),
            "message_parts": rec.get("messageParts"),
        }
        # 100 = Processed, 101 = Sent, 102 = Queued
        if status_code in (100, 101, 102):
            return True, meta, None

        print(f"[AT SMS ERROR] statusCode={status_code} ({status_text}) to {e164}")
        return False, meta, f"SMS failed ({status_code}: {status_text})"
    except Exception as exc:
        print(f"[AT SMS ERROR] Request exception sending to {e164}: {exc}")
        return False, {"status": "Error", "number": e164}, f"Could not reach Africa's Talking API: {exc}"


# --- TELEGRAM BOT API (FREE FOREVER) ---
def _telegram_bot_token() -> str:
    return (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()


def telegram_webhook_secret() -> str:
    return (os.getenv("TELEGRAM_WEBHOOK_SECRET") or "").strip()


def is_telegram_configured() -> bool:
    tok = _telegram_bot_token()
    return bool(tok and ":" in tok and not tok.lower().startswith("your"))


def get_telegram_bot_username(force_refresh: bool = False) -> str:
    global _cached_tg_bot_username
    env_name = (os.getenv("TELEGRAM_BOT_USERNAME") or "").strip().lstrip("@")
    if env_name and not force_refresh:
        return env_name
    if _cached_tg_bot_username and not force_refresh:
        return _cached_tg_bot_username
    if not is_telegram_configured():
        return ""
    try:
        resp = requests.get(
            f"https://api.telegram.org/bot{_telegram_bot_token()}/getMe",
            timeout=10,
        )
        if resp.status_code == 200:
            data = resp.json()
            if data.get("ok"):
                _cached_tg_bot_username = (data.get("result") or {}).get("username") or ""
                return _cached_tg_bot_username
    except Exception as exc:
        print(f"[TELEGRAM WARN] getMe failed: {exc}")
    return env_name


def build_telegram_deeplink(start_param: str) -> str | None:
    username = get_telegram_bot_username()
    if not username:
        return None
    safe_param = re.sub(r"[^A-Za-z0-9_-]", "", start_param or "")[:64]
    if safe_param:
        return f"https://t.me/{username}?start={safe_param}"
    return f"https://t.me/{username}"


def send_telegram(
    chat_id: str | int,
    text: str,
    reply_markup: dict | None = None,
    parse_mode: str | None = None,
    force_live: bool = False,
) -> tuple[bool, str | None, str | None]:
    target = str(chat_id or "").strip()
    if not target:
        return False, None, "Missing Telegram chat ID."
    msg_text = (text or "").strip()[:4096]
    if not msg_text:
        return False, None, "Telegram message is empty."

    if is_dry_run() and not force_live:
        print(f"\n[PRACTICE MODE - TELEGRAM] Chat: {target}\n{msg_text}\n{'-'*50}")
        return True, "dry_run", None

    if not is_telegram_configured():
        return False, None, "TELEGRAM_BOT_TOKEN is not configured."

    payload: dict = {
        "chat_id": target,
        "text": msg_text,
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    if parse_mode:
        payload["parse_mode"] = parse_mode

    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{_telegram_bot_token()}/sendMessage",
            json=payload,
            timeout=15,
        )
        data = resp.json() if resp.content else {}
        if resp.status_code == 200 and data.get("ok"):
            mid = (data.get("result") or {}).get("message_id")
            return True, str(mid) if mid is not None else None, None
        desc = data.get("description") or resp.text[:200]
        print(f"[TELEGRAM ERROR] HTTP {resp.status_code} chat={target}: {desc}")
        return False, None, f"Telegram error: {desc}"
    except Exception as exc:
        print(f"[TELEGRAM ERROR] Exception chat={target}: {exc}")
        return False, None, f"Could not reach Telegram API: {exc}"


def answer_telegram_callback(callback_query_id: str, text: str = "", show_alert: bool = False) -> bool:
    if not is_telegram_configured() or not callback_query_id:
        return False
    payload: dict = {"callback_query_id": callback_query_id, "show_alert": bool(show_alert)}
    if text:
        payload["text"] = text[:200]
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{_telegram_bot_token()}/answerCallbackQuery",
            json=payload,
            timeout=8,
        )
        return resp.status_code == 200
    except Exception as exc:
        print(f"[TELEGRAM WARN] answerCallbackQuery failed: {exc}")
        return False


def edit_telegram_message(
    chat_id: str | int,
    message_id: int | str,
    text: str,
    reply_markup: dict | None = None,
) -> bool:
    if not is_telegram_configured() or not chat_id or not message_id:
        return False
    payload: dict = {
        "chat_id": str(chat_id),
        "message_id": int(message_id),
        "text": (text or "").strip()[:4096],
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{_telegram_bot_token()}/editMessageText",
            json=payload,
            timeout=10,
        )
        return resp.status_code == 200
    except Exception as exc:
        print(f"[TELEGRAM WARN] editMessageText failed: {exc}")
        return False


def set_telegram_webhook(webhook_url: str, secret_token: str = "") -> tuple[bool, str]:
    if not is_telegram_configured():
        return False, "Set TELEGRAM_BOT_TOKEN in Render Environment first."
    if not webhook_url.startswith("https://"):
        return False, "Telegram webhooks require an HTTPS URL (set APP_BASE_URL in Render)."
    payload: dict = {
        "url": webhook_url,
        "allowed_updates": ["message", "callback_query"],
        "drop_pending_updates": False,
    }
    sec = (secret_token or telegram_webhook_secret()).strip()
    if sec:
        payload["secret_token"] = sec[:256]
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{_telegram_bot_token()}/setWebhook",
            json=payload,
            timeout=15,
        )
        data = resp.json() if resp.content else {}
        if resp.status_code == 200 and data.get("ok"):
            return True, f"Telegram webhook activated at {webhook_url}."
        return False, f"Telegram rejected webhook: {data.get('description') or resp.text[:200]}"
    except Exception as exc:
        return False, f"Could not reach Telegram API: {exc}"


def get_telegram_webhook_info() -> dict | None:
    if not is_telegram_configured():
        return None
    try:
        resp = requests.get(
            f"https://api.telegram.org/bot{_telegram_bot_token()}/getWebhookInfo",
            timeout=10,
        )
        data = resp.json() if resp.content else {}
        return data.get("result") if data.get("ok") else None
    except Exception:
        return None


# --- SLACK INCOMING WEBHOOKS (FREE FOREVER) ---
def is_valid_slack_webhook(url: str | None) -> bool:
    raw = (url or "").strip()
    if not raw:
        return False
    try:
        parsed = urlparse(raw)
        if parsed.scheme != "https" or parsed.username or parsed.password:
            return False
        host = (parsed.hostname or "").lower()
        return host in ("hooks.slack.com", "hooks.slack-gov.com") and parsed.path.startswith("/services/")
    except Exception:
        return False


def effective_slack_webhook(workspace_url: str = "", allow_env_fallback: bool = True) -> str:
    ws = (workspace_url or "").strip()
    if ws:
        return ws
    return (os.getenv("SLACK_WEBHOOK_URL") or "").strip() if allow_env_fallback else ""


def is_slack_configured(workspace_url: str = "", allow_env_fallback: bool = True) -> bool:
    return is_valid_slack_webhook(effective_slack_webhook(workspace_url, allow_env_fallback=allow_env_fallback))


def send_slack_alert(
    title: str,
    message: str,
    webhook_url: str = "",
    action_url: str = "",
    allow_env_fallback: bool = True,
    force_live: bool = False,
) -> tuple[bool, str | None]:
    target = effective_slack_webhook(webhook_url, allow_env_fallback=allow_env_fallback)
    if not is_valid_slack_webhook(target):
        return False, "Valid Slack webhook URL (https://hooks.slack.com/services/...) is not configured."

    if is_dry_run() and not force_live:
        print(f"\n[PRACTICE MODE - SLACK ALERT] {title}\n{message}\n{'-'*50}")
        return True, None

    blocks: list[dict] = [
        {"type": "header", "text": {"type": "plain_text", "text": (title or "Invoice Alert")[:150]}},
        {"type": "section", "text": {"type": "mrkdwn", "text": (message or "")[:2900]}},
    ]
    if action_url and action_url.startswith(("http://", "https://")):
        blocks.append({
            "type": "actions",
            "elements": [{
                "type": "button",
                "text": {"type": "plain_text", "text": "Open Invoice"},
                "url": action_url,
            }],
        })

    payload = {"text": f"{title}: {message[:500]}", "blocks": blocks}
    try:
        resp = requests.post(target, json=payload, timeout=12)
        if 200 <= resp.status_code < 300:
            return True, None
        print(f"[SLACK ERROR] HTTP {resp.status_code}: {resp.text[:200]}")
        return False, f"Slack error ({resp.status_code}): {resp.text[:150]}"
    except Exception as exc:
        print(f"[SLACK ERROR] {exc}")
        return False, f"Could not reach Slack webhook: {exc}"


# --- MICROSOFT TEAMS WORKFLOWS WEBHOOK (FREE WITH TEAMS / M365) ---
def is_valid_teams_webhook(url: str | None) -> bool:
    raw = (url or "").strip()
    if not raw:
        return False
    try:
        parsed = urlparse(raw)
        if parsed.scheme != "https" or parsed.username or parsed.password:
            return False
        host = (parsed.hostname or "").lower()
        allowed_suffixes = (
            ".logic.azure.com",
            ".powerplatform.com",
            ".powerautomate.com",
            ".webhook.office.com",
        )
        return any(host.endswith(suf) for suf in allowed_suffixes)
    except Exception:
        return False


def effective_teams_webhook(workspace_url: str = "", allow_env_fallback: bool = True) -> str:
    ws = (workspace_url or "").strip()
    if ws:
        return ws
    return (os.getenv("TEAMS_WEBHOOK_URL") or "").strip() if allow_env_fallback else ""


def is_teams_configured(workspace_url: str = "", allow_env_fallback: bool = True) -> bool:
    return is_valid_teams_webhook(effective_teams_webhook(workspace_url, allow_env_fallback=allow_env_fallback))


def send_teams_alert(
    title: str,
    message: str,
    webhook_url: str = "",
    action_url: str = "",
    facts: list[tuple[str, str]] | None = None,
    allow_env_fallback: bool = True,
    force_live: bool = False,
) -> tuple[bool, str | None]:
    target = effective_teams_webhook(webhook_url, allow_env_fallback=allow_env_fallback)
    if not is_valid_teams_webhook(target):
        return False, "Valid Microsoft Teams Workflows webhook URL is not configured."

    if is_dry_run() and not force_live:
        print(f"\n[PRACTICE MODE - TEAMS ALERT] {title}\n{message}\n{'-'*50}")
        return True, None

    card_body: list[dict] = [
        {"type": "TextBlock", "text": (title or "Invoice Alert")[:150], "size": "Medium", "weight": "Bolder", "wrap": True},
        {"type": "TextBlock", "text": (message or "")[:2000], "wrap": True},
    ]
    if facts:
        card_body.append({
            "type": "FactSet",
            "facts": [{"title": str(k)[:80], "value": str(v)[:200]} for k, v in facts],
        })

    card: dict = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": card_body,
    }
    if action_url and action_url.startswith(("http://", "https://")):
        card["actions"] = [{"type": "Action.OpenUrl", "title": "Open Invoice", "url": action_url}]

    payload = {
        "type": "message",
        "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "content": card,
        }],
    }
    try:
        resp = requests.post(target, json=payload, timeout=12)
        if 200 <= resp.status_code < 300:
            return True, None
        print(f"[TEAMS ERROR] HTTP {resp.status_code}: {resp.text[:200]}")
        return False, f"Teams webhook error ({resp.status_code}): {resp.text[:150]}"
    except Exception as exc:
        print(f"[TEAMS ERROR] {exc}")
        return False, f"Could not reach Teams webhook: {exc}"


# --- EMAIL (BREVO HTTPS API + SMTP FALLBACK + 1-TAP ACTION FOOTER) ---
def _sanitize_header(value: str | None, max_len: int = 250) -> str:
    """Prevents CRLF email header injection."""
    cleaned = re.sub(r"[\r\n]+", " ", (value or "")).strip()
    return cleaned[:max_len]


def _build_html_email(
    body: str,
    business_name: str,
    payment_link: str = "",
    cta_label: str = "Pay Invoice Now",
    footer_note: str = "Simply reply directly to this email if you have any questions or would like to confirm a payment date.",
    action_url: str = "",
) -> str:
    safe_body = html.escape(body).replace("\n", "<br>")
    safe_brand = html.escape(business_name or "Invoice Chaser AI")
    safe_footer = html.escape(footer_note)
    cta_html = ""
    if payment_link and payment_link.startswith(("http://", "https://")):
        safe_link = html.escape(payment_link, quote=True)
        safe_label = html.escape(cta_label)
        cta_html = f"""
        <div style="margin: 22px 0;">
          <a href="{safe_link}"
             style="display:inline-block;padding:12px 24px;background:#0f172a;color:#ffffff;
                    text-decoration:none;border-radius:8px;font-weight:600;font-size:14px;">
            {safe_label} →
          </a>
        </div>
        """
    action_html = ""
    if action_url and action_url.startswith(("http://", "https://")):
        safe_act = html.escape(action_url, quote=True)
        action_html = f"""
        <div style="margin-top:20px;padding:14px 16px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;font-size:12px;color:#475569;">
          Already paid, scheduling a payment date, flagging an issue, or want to stop reminders?<br>
          <a href="{safe_act}" style="color:#4f46e5;font-weight:600;text-decoration:none;display:inline-block;margin-top:6px;">
            Update invoice status in 1 tap →
          </a>
        </div>
        """
    return f"""<!DOCTYPE html>
<html>
<body style="margin:0;padding:24px;background:#f8fafc;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;color:#1e293b;">
  <div style="max-width:580px;margin:0 auto;background:#ffffff;border:1px solid #e2e8f0;border-radius:12px;overflow:hidden;">
    <div style="padding:18px 24px;background:#0f172a;color:#ffffff;font-size:15px;font-weight:600;">
      {safe_brand}
    </div>
    <div style="padding:24px;font-size:14px;line-height:1.65;color:#334155;">
      {safe_body}
      {cta_html}
      {action_html}
    </div>
    <div style="padding:12px 24px;background:#f8fafc;border-top:1px solid #e2e8f0;font-size:11px;color:#94a3b8;">
      {safe_footer}
    </div>
  </div>
</body>
</html>"""


def _send_via_brevo(
    to_email: str,
    subject: str,
    body: str,
    html_body: str,
    business_name: str,
    sender_email: str,
    in_reply_to: str = "",
    reply_to: str = "",
) -> tuple[bool, str | None, str | None]:
    api_key = _brevo_api_key()
    url = "https://api.brevo.com/v3/smtp/email"
    headers = {
        "api-key": api_key,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    payload: dict = {
        "sender": {"name": _sanitize_header(business_name, 100) or "Billing Team", "email": sender_email},
        "to": [{"email": to_email}],
        "subject": subject,
        "textContent": body,
        "htmlContent": html_body,
    }
    if reply_to and "@" in reply_to:
        payload["replyTo"] = {"email": reply_to}

    custom_headers: dict[str, str] = {}
    if in_reply_to:
        safe_ref = _sanitize_header(in_reply_to, 300)
        custom_headers["In-Reply-To"] = safe_ref
        custom_headers["References"] = safe_ref
    if custom_headers:
        payload["headers"] = custom_headers

    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=20)
        if 200 <= resp.status_code < 300:
            data = resp.json() if resp.content else {}
            return True, data.get("messageId"), None
        detail = ""
        try:
            err_json = resp.json()
            detail = err_json.get("message") or err_json.get("code") or resp.text[:200]
        except Exception:
            detail = resp.text[:200]
        print(f"[BREVO ERROR] HTTP {resp.status_code} sending to {to_email}: {detail}")
        return False, None, f"Email provider error ({resp.status_code}): {detail}"
    except Exception as exc:
        print(f"[BREVO ERROR] Request failed sending to {to_email}: {exc}")
        return False, None, "Could not reach email provider API."


def send_email(
    to_email: str,
    subject: str,
    body: str,
    business_name: str = "Billing Team",
    payment_link: str = "",
    in_reply_to: str = "",
    reply_to: str = "",
    cta_label: str = "Pay Invoice Now",
    footer_note: str = "Simply reply directly to this email if you have any questions or would like to confirm a payment date.",
    action_url: str = "",
    force_live: bool = False,
) -> tuple[bool, str | None, str | None]:
    safe_to = _sanitize_header(to_email, 200)
    safe_subject = _sanitize_header(subject, 250)
    safe_brand = _sanitize_header(business_name or "Billing Team", 100)
    safe_reply_to = _sanitize_header(reply_to, 200)
    sender_addr = _sender_email()

    if not safe_to or "@" not in safe_to:
        return False, None, "Invalid recipient email address."

    plain_body = body
    if action_url and action_url.startswith(("http://", "https://")) and action_url not in plain_body:
        plain_body = (
            f"{plain_body}\n\n---\n"
            f"Already paid, confirm a payment date, report an issue, or stop reminders:\n"
            f"{action_url}"
        )

    domain = sender_addr.split("@")[1] if "@" in sender_addr else "localhost"
    fallback_msg_id = make_msgid(domain=domain)

    if is_dry_run() and not force_live:
        print(f"\n[PRACTICE MODE - EMAIL] From: {safe_brand} | To: {safe_to} | Reply-To: {safe_reply_to or sender_addr}\nSubject: {safe_subject}\n{plain_body}")
        if payment_link:
            print(f"Link: {payment_link}")
        print("-" * 50)
        return True, fallback_msg_id, None

    html_body = _build_html_email(
        body,
        safe_brand,
        payment_link,
        cta_label=cta_label,
        footer_note=footer_note,
        action_url=action_url,
    )

    if is_brevo_configured():
        ok, brevo_msg_id, err = _send_via_brevo(
            to_email=safe_to,
            subject=safe_subject,
            body=plain_body,
            html_body=html_body,
            business_name=safe_brand,
            sender_email=sender_addr,
            in_reply_to=in_reply_to,
            reply_to=safe_reply_to,
        )
        return ok, (brevo_msg_id or fallback_msg_id if ok else None), err

    email_address = (os.getenv("EMAIL_ADDRESS") or "").strip()
    email_password = (os.getenv("EMAIL_APP_PASSWORD") or "").strip()
    smtp_host = (os.getenv("SMTP_HOST") or "smtp.gmail.com").strip()
    smtp_port = int(os.getenv("SMTP_PORT") or "465")

    if not email_address or not email_password:
        return False, None, "Email is not configured. Set BREVO_API_KEY + BREVO_SENDER_EMAIL in Render Environment."

    msg = MIMEMultipart("alternative")
    msg["Subject"] = safe_subject
    msg["From"] = formataddr((safe_brand, email_address))
    msg["To"] = safe_to
    msg["Message-ID"] = fallback_msg_id
    if safe_reply_to:
        msg["Reply-To"] = safe_reply_to
    if in_reply_to:
        safe_ref = _sanitize_header(in_reply_to, 300)
        msg["In-Reply-To"] = safe_ref
        msg["References"] = safe_ref

    msg.attach(MIMEText(plain_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    try:
        if smtp_port == 587:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(email_address, email_password)
                server.sendmail(email_address, [safe_to], msg.as_string())
        else:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=20) as server:
                server.login(email_address, email_password)
                server.sendmail(email_address, [safe_to], msg.as_string())
        return True, fallback_msg_id, None
    except Exception as exc:
        print(f"[SMTP ERROR] Failed sending to {safe_to}: {exc}")
        return False, None, f"SMTP error: {exc}"


def send_whatsapp(to_phone: str, message_text: str) -> tuple[bool, str | None]:
    e164 = normalize_e164_phone(to_phone)
    clean_phone = e164.lstrip("+") if e164 else clean_phone_digits(to_phone)
    if not clean_phone:
        return False, "No phone number"

    if is_dry_run():
        print(f"\n[PRACTICE MODE - WHATSAPP API] To: {clean_phone}\n{message_text}\n{'-'*50}")
        return True, "dry_run"

    token = (os.getenv("WHATSAPP_TOKEN") or "").strip()
    phone_id = (os.getenv("WHATSAPP_PHONE_NUMBER_ID") or "").strip()
    if not token or not phone_id:
        return False, "WhatsApp Cloud API not configured"

    version = whatsapp_api_version()
    url = f"https://graph.facebook.com/{version}/{phone_id}/messages"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    payload = {
        "messaging_product": "whatsapp",
        "to": clean_phone,
        "type": "text",
        "text": {"body": message_text},
    }
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=15)
        if resp.status_code >= 300:
            print(f"[WHATSAPP ERROR] {resp.status_code}: {resp.text}")
            return False, f"HTTP {resp.status_code}"
        return True, None
    except Exception as exc:
        return False, str(exc)


def notify_owner(
    subject: str,
    message: str,
    owner_email: str = "",
    business_name: str = "Invoice Chaser",
    settings=None,
    action_url: str = "",
    force_live: bool = False,
) -> dict:
    """
    Dispatches owner alerts across every enabled, configured channel for the workspace:
    Email, Telegram Bot, Slack Incoming Webhook, and Microsoft Teams Workflows Webhook.
    """
    results: dict[str, bool] = {}
    allow_env = (settings is None) or (getattr(settings, "id", None) == 1)

    # 1. Email
    target_email = (
        owner_email
        or (getattr(settings, "owner_email", "") if settings else "")
        or (os.getenv("OWNER_EMAIL") if allow_env else "")
        or ""
    ).strip()
    if target_email:
        ok, _, _ = send_email(
            target_email,
            f"[ACTION NEEDED] {subject}",
            message,
            business_name=business_name,
            payment_link=action_url,
            cta_label="Open Invoice in Dashboard",
            force_live=force_live,
        )
        results["email"] = ok
    else:
        print(f"[OWNER ALERT] {subject}: {message}")

    # 2. Telegram (free forever)
    tg_enabled = True if not settings else (settings.telegram_alerts_enabled is not False)
    tg_chat = (
        (getattr(settings, "telegram_owner_chat_id", "") if settings else "")
        or (os.getenv("TELEGRAM_OWNER_CHAT_ID") if allow_env else "")
        or ""
    ).strip()
    if tg_enabled and tg_chat and is_telegram_configured():
        tg_body = f"ACTION NEEDED — {business_name}\n{subject}\n\n{message}"
        markup = (
            {"inline_keyboard": [[{"text": "Open Invoice", "url": action_url}]]}
            if action_url and action_url.startswith(("http://", "https://"))
            else None
        )
        ok, _, _ = send_telegram(tg_chat, tg_body, reply_markup=markup, force_live=force_live)
        results["telegram"] = ok

    # 3. Slack (free forever)
    slack_enabled = True if not settings else (settings.slack_alerts_enabled is not False)
    slack_url = getattr(settings, "slack_webhook_url", "") if settings else ""
    if slack_enabled and is_slack_configured(slack_url, allow_env_fallback=allow_env):
        ok, _ = send_slack_alert(
            f"{business_name}: {subject}",
            message,
            webhook_url=slack_url,
            action_url=action_url,
            allow_env_fallback=allow_env,
            force_live=force_live,
        )
        results["slack"] = ok

    # 4. Microsoft Teams Workflows (free with Teams/M365)
    teams_enabled = True if not settings else (settings.teams_alerts_enabled is not False)
    teams_url = getattr(settings, "teams_webhook_url", "") if settings else ""
    if teams_enabled and is_teams_configured(teams_url, allow_env_fallback=allow_env):
        ok, _ = send_teams_alert(
            f"{business_name}: {subject}",
            message,
            webhook_url=teams_url,
            action_url=action_url,
            allow_env_fallback=allow_env,
            force_live=force_live,
        )
        results["teams"] = ok

    return results


def send_digest_email(owner_email: str, business_name: str, subject: str, body: str) -> tuple[bool, str | None]:
    target = (owner_email or os.getenv("OWNER_EMAIL") or "").strip()
    if not target:
        return False, "Owner email is not set in Settings."
    ok, _, err = send_email(target, subject, body, business_name=f"{business_name} Digest")
    return ok, err


# --- IMAP REPLY POLLING ---
def _decode_str(value: str) -> str:
    if not value:
        return ""
    parts = decode_header(value)
    decoded = []
    for part, enc in parts:
        if isinstance(part, bytes):
            decoded.append(part.decode(enc or "utf-8", errors="ignore"))
        else:
            decoded.append(part)
    return "".join(decoded)


def _strip_html_tags(raw_html: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", "", raw_html or "")
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</p\s*>", "\n\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


def _extract_plain_body(msg) -> str:
    html_fallback = ""
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if "attachment" in disp.lower():
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            decoded = payload.decode(part.get_content_charset() or "utf-8", errors="ignore")
            if ctype == "text/plain":
                return decoded
            if ctype == "text/html" and not html_fallback:
                html_fallback = decoded
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            decoded = payload.decode(msg.get_content_charset() or "utf-8", errors="ignore")
            if msg.get_content_type() == "text/html":
                return _strip_html_tags(decoded)
            return decoded
    return _strip_html_tags(html_fallback) if html_fallback else ""


def strip_quoted_text(raw_body: str) -> str:
    text = (raw_body or "").replace("\r\n", "\n").strip()
    lines = text.split("\n")
    kept = []

    stop_patterns = [
        re.compile(r"^\s*On .+wrote:\s*$", re.IGNORECASE),
        re.compile(r"^\s*-{2,}\s*Original Message\s*-{2,}\s*$", re.IGNORECASE),
        re.compile(r"^\s*_{6,}\s*$"),
        re.compile(r"^\s*From:\s+.+@.+", re.IGNORECASE),
    ]

    for line in lines:
        if any(pat.match(line) for pat in stop_patterns):
            break
        if line.lstrip().startswith(">"):
            continue
        kept.append(line)

    cleaned = "\n".join(kept).strip()
    return cleaned if cleaned else text[:2000]


def fetch_unread_replies(known_inv_numbers: set[str], known_msg_ids: set[str]) -> list[dict]:
    if is_dry_run():
        return []

    email_address = (os.getenv("EMAIL_ADDRESS") or "").strip()
    email_password = (os.getenv("EMAIL_APP_PASSWORD") or "").strip()
    imap_host = (os.getenv("IMAP_HOST") or "imap.gmail.com").strip()
    if not email_address or not email_password:
        return []

    upper_inv_map = {n.upper(): n for n in known_inv_numbers}
    replies = []

    try:
        mail = imaplib.IMAP4_SSL(imap_host, timeout=15)
        mail.login(email_address, email_password)
        mail.select("INBOX")

        status, data = mail.search(None, "UNSEEN")
        if status != "OK" or not data[0]:
            mail.logout()
            return []

        for num in data[0].split():
            _, msg_data = mail.fetch(num, "(RFC822)")
            if not msg_data or not msg_data[0]:
                continue
            raw_email = msg_data[0][1]
            msg = email.message_from_bytes(raw_email)

            subject = _decode_str(msg.get("Subject", ""))
            sender = parseaddr(msg.get("From", ""))[1]
            in_reply_to = (msg.get("In-Reply-To") or "").strip()
            references = (msg.get("References") or "").strip()
            raw_body = _extract_plain_body(msg)
            clean_body = strip_quoted_text(raw_body)

            matched_inv = None
            bracket_match = re.search(r"\[([A-Za-z0-9\-_/]+)\]", subject)
            if bracket_match and bracket_match.group(1).upper() in upper_inv_map:
                matched_inv = upper_inv_map[bracket_match.group(1).upper()]

            matched_msg_id = None
            if known_msg_ids:
                thread_blob = f"{in_reply_to} {references}"
                for mid in known_msg_ids:
                    if mid and mid in thread_blob:
                        matched_msg_id = mid
                        break

            ctype_hdr = str(msg.get("Content-Type") or "").lower()
            is_bounce = (
                "mailer-daemon" in sender.lower()
                or "postmaster" in sender.lower()
                or "delivery-status" in ctype_hdr
                or "undelivered mail" in subject.lower()
                or "delivery status notification" in subject.lower()
            )

            if not matched_inv and not matched_msg_id and is_bounce:
                for inv_num in known_inv_numbers:
                    if f"[{inv_num}]" in raw_body or inv_num in raw_body:
                        matched_inv = inv_num
                        break

            if matched_inv or matched_msg_id:
                replies.append({
                    "invoice_number": matched_inv,
                    "matched_message_id": matched_msg_id,
                    "sender_email": sender,
                    "subject": subject,
                    "body": clean_body,
                    "is_bounce": is_bounce,
                    "channel": "EMAIL",
                })
                mail.store(num, "+FLAGS", "\\Seen")

        mail.logout()
    except Exception as exc:
        print(f"[IMAP ERROR] Could not fetch replies: {exc}")

    return replies