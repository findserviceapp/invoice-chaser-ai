import os
import re
import smtplib
import imaplib
import email
from email.mime.text import MIMEText
from email.header import decode_header
import requests
from dotenv import load_dotenv

load_dotenv()

DRY_RUN = os.getenv("DRY_RUN", "true").lower() == "true"
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
IMAP_HOST = os.getenv("IMAP_HOST", "imap.gmail.com")
EMAIL_ADDRESS = os.getenv("EMAIL_ADDRESS", "")
EMAIL_APP_PASSWORD = os.getenv("EMAIL_APP_PASSWORD", "")
OWNER_EMAIL = os.getenv("OWNER_EMAIL", "")
WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN", "")
WHATSAPP_PHONE_NUMBER_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")


def send_email(to_email: str, subject: str, body: str) -> bool:
    if DRY_RUN:
        print(f"\n[DRY RUN - EMAIL] To: {to_email}\nSubject: {subject}\n{body}\n{'-'*50}")
        return True

    if not EMAIL_ADDRESS or not EMAIL_APP_PASSWORD:
        print("[ERROR] Email credentials missing in .env")
        return False

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = EMAIL_ADDRESS
    msg["To"] = to_email

    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT) as server:
        server.login(EMAIL_ADDRESS, EMAIL_APP_PASSWORD)
        server.sendmail(EMAIL_ADDRESS, [to_email], msg.as_string())
    return True


def send_whatsapp(to_phone: str, message_text: str) -> bool:
    if not to_phone:
        return False

    clean_phone = re.sub(r"[^\d]", "", to_phone)
    if DRY_RUN:
        print(f"\n[DRY RUN - WHATSAPP] To: {clean_phone}\n{message_text}\n{'-'*50}")
        return True

    if not WHATSAPP_TOKEN or not WHATSAPP_PHONE_NUMBER_ID:
        return False

    url = f"https://graph.facebook.com/v21.0/{WHATSAPP_PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "to": clean_phone,
        "type": "text",
        "text": {"body": message_text},
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=15)
    if resp.status_code >= 300:
        print(f"[WHATSAPP ERROR] {resp.status_code}: {resp.text}")
        return False
    return True


def notify_owner(subject: str, message: str):
    if not OWNER_EMAIL:
        print(f"[OWNER ALERT] {subject}: {message}")
        return
    send_email(OWNER_EMAIL, f"[ACTION NEEDED] {subject}", message)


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
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition")):
                payload = part.get_payload(decode=True)
                if payload:
                    return payload.decode(part.get_content_charset() or "utf-8", errors="ignore")
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            return payload.decode(msg.get_content_charset() or "utf-8", errors="ignore")
    return ""


def fetch_unread_replies() -> list[dict]:
    """Reads unread emails via IMAP and matches [INV-XXXX] tags in the subject."""
    if not EMAIL_ADDRESS or not EMAIL_APP_PASSWORD:
        return []

    replies = []
    try:
        mail = imaplib.IMAP4_SSL(IMAP_HOST)
        mail.login(EMAIL_ADDRESS, EMAIL_APP_PASSWORD)
        mail.select("INBOX")

        status, data = mail.search(None, "UNSEEN")
        if status != "OK" or not data[0]:
            mail.logout()
            return []

        for num in data[0].split():
            _, msg_data = mail.fetch(num, "(RFC822)")
            raw_email = msg_data[0][1]
            msg = email.message_from_bytes(raw_email)

            subject = _decode_str(msg.get("Subject", ""))
            sender = email.utils.parseaddr(msg.get("From", ""))[1]
            body = _extract_plain_body(msg).strip()

            # Match invoice number inside brackets e.g. [INV-1042]
            match = re.search(r"\[([A-Za-z0-9\-_]+)\]", subject)
            invoice_number = match.group(1) if match else None

            if invoice_number:
                replies.append({
                    "invoice_number": invoice_number,
                    "sender_email": sender,
                    "subject": subject,
                    "body": body,
                })
                # Mark as seen so we don't process twice
                mail.store(num, "+FLAGS", "\\Seen")

        mail.logout()
    except Exception as exc:
        print(f"[IMAP ERROR] Could not fetch replies: {exc}")

    return replies