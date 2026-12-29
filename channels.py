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
from urllib.parse import quote
import requests
from database import reload_env

reload_env()


def is_dry_run() -> bool:
    return (os.getenv("DRY_RUN", "true") or "true").strip().lower() == "true"


def is_email_configured() -> bool:
    addr = (os.getenv("EMAIL_ADDRESS") or "").strip()
    pw = (os.getenv("EMAIL_APP_PASSWORD") or "").strip()
    return bool(addr and pw and "xxxx" not in pw and "yourtestagent" not in addr)


def is_whatsapp_api_configured() -> bool:
    return bool((os.getenv("WHATSAPP_TOKEN") or "").strip() and (os.getenv("WHATSAPP_PHONE_NUMBER_ID") or "").strip())


def clean_phone_digits(phone: str | None) -> str:
    return re.sub(r"[^\d]", "", phone or "")


def build_whatsapp_me_link(phone: str | None, message: str) -> str | None:
    digits = clean_phone_digits(phone)
    if not digits:
        return None
    return f"https://wa.me/{digits}?text={quote(message or '')}"


def _build_html_email(
    body: str,
    business_name: str,
    payment_link: str = "",
    cta_label: str = "Pay Invoice Now",
    footer_note: str = "Simply reply directly to this email if you have any questions or would like to confirm a payment date.",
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
    </div>
    <div style="padding:12px 24px;background:#f8fafc;border-top:1px solid #e2e8f0;font-size:11px;color:#94a3b8;">
      {safe_footer}
    </div>
  </div>
</body>
</html>"""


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
    force_live: bool = False,
) -> tuple[bool, str | None, str | None]:
    """
    Sends a multipart plain + clean HTML email.
    Returns (success, message_id, error_message).
    """
    email_address = (os.getenv("EMAIL_ADDRESS") or "").strip()
    email_password = (os.getenv("EMAIL_APP_PASSWORD") or "").strip()
    smtp_host = (os.getenv("SMTP_HOST") or "smtp.gmail.com").strip()
    smtp_port = int(os.getenv("SMTP_PORT") or "465")

    domain = email_address.split("@")[1] if "@" in email_address else "localhost"
    msg_id = make_msgid(domain=domain)

    if is_dry_run() and not force_live:
        print(f"\n[DRY RUN - EMAIL] From: {business_name} | To: {to_email}\nSubject: {subject}\n{body}")
        if payment_link:
            print(f"Link: {payment_link}")
        print("-" * 50)
        return True, msg_id, None

    if not email_address or not email_password:
        return False, None, "Email credentials missing in .env"

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = formataddr((business_name, email_address))
    msg["To"] = to_email
    msg["Message-ID"] = msg_id
    if reply_to:
        msg["Reply-To"] = reply_to
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to

    msg.attach(MIMEText(body, "plain", "utf-8"))
    msg.attach(
        MIMEText(
            _build_html_email(body, business_name, payment_link, cta_label=cta_label, footer_note=footer_note),
            "html",
            "utf-8",
        )
    )

    try:
        with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=20) as server:
            server.login(email_address, email_password)
            server.sendmail(email_address, [to_email], msg.as_string())
        return True, msg_id, None
    except Exception as exc:
        print(f"[SMTP ERROR] Failed sending to {to_email}: {exc}")
        return False, None, str(exc)


def send_whatsapp(to_phone: str, message_text: str) -> tuple[bool, str | None]:
    clean_phone = clean_phone_digits(to_phone)
    if not clean_phone:
        return False, "No phone number"

    if is_dry_run():
        print(f"\n[DRY RUN - WHATSAPP API] To: {clean_phone}\n{message_text}\n{'-'*50}")
        return True, "dry_run"

    token = (os.getenv("WHATSAPP_TOKEN") or "").strip()
    phone_id = (os.getenv("WHATSAPP_PHONE_NUMBER_ID") or "").strip()
    if not token or not phone_id:
        return False, "WhatsApp Cloud API not configured"

    url = f"https://graph.facebook.com/v21.0/{phone_id}/messages"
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


def notify_owner(subject: str, message: str, owner_email: str = "", business_name: str = "Invoice Chaser"):
    target = (owner_email or os.getenv("OWNER_EMAIL") or "").strip()
    if not target:
        print(f"[OWNER ALERT] {subject}: {message}")
        return
    send_email(target, f"[ACTION NEEDED] {subject}", message, business_name=business_name)


def send_digest_email(owner_email: str, business_name: str, subject: str, body: str) -> tuple[bool, str | None]:
    target = (owner_email or os.getenv("OWNER_EMAIL") or "").strip()
    if not target:
        return False, "Owner email is not set in Settings."
    ok, _, err = send_email(target, subject, body, business_name=f"{business_name} Digest")
    return ok, err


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


def _extract_plain_body(msg) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if ctype == "text/plain" and "attachment" not in disp.lower():
                payload = part.get_payload(decode=True)
                if payload:
                    return payload.decode(part.get_content_charset() or "utf-8", errors="ignore")
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            return payload.decode(msg.get_content_charset() or "utf-8", errors="ignore")
    return ""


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
        mail = imaplib.IMAP4_SSL(imap_host)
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
            if not matched_inv and known_msg_ids:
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
                })
                mail.store(num, "+FLAGS", "\\Seen")

        mail.logout()
    except Exception as exc:
        print(f"[IMAP ERROR] Could not fetch replies: {exc}")

    return replies