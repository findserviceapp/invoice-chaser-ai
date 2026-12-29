import os
import re
import json
import time
from datetime import date
from google import genai
from google.genai import types, errors
from database import reload_env

reload_env()

STAGE_GUIDELINES = {
    1: "Stage 1 (Polite & Warm): Friendly nudge assuming it simply slipped through the cracks. Keep under 90 words.",
    2: "Stage 2 (Friendly Check-in): Polite follow-up asking if there is any issue with the invoice or when payment is scheduled. Under 100 words.",
    3: "Stage 3 (Firm & Direct): Professional and firm. Note the invoice is significantly overdue and request a confirmed payment date by end of day. Under 110 words.",
    4: "Stage 4 (Final Notice): Serious, formal, calm final reminder stating that the account will be escalated to management / active work may pause if unpaid within 48 hours. Never sound abusive, threatening, or like a collection agency. Under 120 words.",
}

TONE_MODIFIERS = {
    "gentle": "Overall brand voice: extra warm, relationship-first, appreciative, and soft-spoken.",
    "balanced": "Overall brand voice: courteous, crisp, calm, and businesslike.",
    "firm": "Overall brand voice: concise, direct, professional, and decisive (still polite).",
}


def _get_client_and_model():
    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    model_name = (os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured.")
    return genai.Client(api_key=api_key), model_name


def _parse_json_response(raw_text: str) -> dict:
    cleaned = (raw_text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    return json.loads(cleaned)


def _generate_json_with_retry(prompt: str, temperature: float, max_retries: int = 3) -> dict:
    client, model_name = _get_client_and_model()
    last_error = None
    for attempt in range(max_retries):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=temperature,
                ),
            )
            return _parse_json_response(response.text)
        except errors.APIError as exc:
            last_error = exc
            retryable = isinstance(exc, errors.ServerError) or getattr(exc, "code", None) in (429, 500, 502, 503, 504)
            if retryable and attempt < max_retries - 1:
                wait_seconds = 2 ** (attempt + 1)
                print(f"[AI RETRY] Gemini {getattr(exc, 'code', 'error')}. Retrying in {wait_seconds}s...")
                time.sleep(wait_seconds)
                continue
            raise
    raise last_error


def _payment_block(invoice, settings) -> tuple[str, str]:
    link = (invoice.payment_link or "").strip()
    instructions = (invoice.payment_instructions or settings.default_payment_instructions or "").strip()
    if link and instructions:
        return (
            f"Online payment link: {link}\nAlternative payment details: {instructions}",
            f"Pay: {link}",
        )
    if link:
        return (f"Online payment link: {link}", link)
    if instructions:
        return (f"Payment details:\n{instructions}", instructions.splitlines()[0][:80])
    return ("Reply to this email for payment details.", "Reply for payment details.")


def _signature_text(settings) -> str:
    sig_name = (settings.email_signature_name or "Billing Team").strip()
    lines = [f"{sig_name}, {settings.business_name}"]
    if (settings.email_signature_phone or "").strip():
        lines.append(settings.email_signature_phone.strip())
    return "\n".join(lines)


def _fallback_reminder(invoice, stage: int, settings, was_broken_promise: bool) -> dict:
    pay_email, pay_wa = _payment_block(invoice, settings)
    amount_str = f"{invoice.currency} {invoice.amount_due:,.2f}"
    sig = _signature_text(settings)
    promise_note = (
        "We noticed the previously agreed payment date has passed without payment arriving. "
        if was_broken_promise else ""
    )

    if stage == 1:
        subject = f"Friendly reminder: Invoice [{invoice.invoice_number}] from {settings.business_name}"
        email_body = (
            f"Hi {invoice.customer_name},\n\n"
            f"Hope you're doing well! Just a quick nudge regarding invoice {invoice.invoice_number} "
            f"for {amount_str}, due on {invoice.due_date.isoformat()}.\n\n"
            f"{promise_note}{pay_email}\n\n"
            f"Thanks so much,\n{sig}"
        )
        wa_body = f"Hi {invoice.customer_name}, quick reminder on invoice {invoice.invoice_number} ({amount_str}). {pay_wa}"
    elif stage == 2:
        subject = f"Checking in on Invoice [{invoice.invoice_number}] - {settings.business_name}"
        email_body = (
            f"Hi {invoice.customer_name},\n\n"
            f"Following up on invoice {invoice.invoice_number} ({amount_str}), now {invoice.days_overdue} days past due. "
            f"{promise_note}Please let us know if anything is holding up payment or when we can expect it.\n\n"
            f"{pay_email}\n\n"
            f"Best regards,\n{sig}"
        )
        wa_body = f"Hi {invoice.customer_name}, checking in on overdue invoice {invoice.invoice_number} ({amount_str}). Any issues, or when should we expect it? {pay_wa}"
    elif stage == 3:
        subject = f"Action Required: Overdue Invoice [{invoice.invoice_number}] - {settings.business_name}"
        email_body = (
            f"Hi {invoice.customer_name},\n\n"
            f"Invoice {invoice.invoice_number} for {amount_str} is now {invoice.days_overdue} days overdue. "
            f"{promise_note}Please arrange payment today or reply with a confirmed payment date by end of day.\n\n"
            f"{pay_email}\n\n"
            f"Regards,\n{sig}"
        )
        wa_body = f"Hi {invoice.customer_name}, invoice {invoice.invoice_number} ({amount_str}) is {invoice.days_overdue}d overdue. Please share a firm payment date today: {pay_wa}"
    else:
        subject = f"Final Notice: Overdue Invoice [{invoice.invoice_number}] - {settings.business_name}"
        email_body = (
            f"Hi {invoice.customer_name},\n\n"
            f"This is a final reminder regarding invoice {invoice.invoice_number} for {amount_str}, "
            f"now {invoice.days_overdue} days past due. {promise_note}"
            f"Please complete payment within 48 hours to avoid account escalation or service interruption.\n\n"
            f"{pay_email}\n\n"
            f"Sincerely,\n{sig}"
        )
        wa_body = f"Final notice for invoice {invoice.invoice_number} ({amount_str}, {invoice.days_overdue}d overdue). Please settle within 48h to avoid escalation: {pay_wa}"

    return {"subject": subject, "email_body": email_body, "whatsapp_body": wa_body}


def draft_reminder(invoice, stage: int, settings, was_broken_promise: bool = False) -> dict:
    tone_guide = STAGE_GUIDELINES.get(stage, STAGE_GUIDELINES[3])
    brand_voice = TONE_MODIFIERS.get(settings.tone_style, TONE_MODIFIERS["balanced"])
    pay_email, _ = _payment_block(invoice, settings)
    sig = _signature_text(settings)

    broken_context = (
        f"IMPORTANT: The client previously promised to pay and missed that date (total missed promises: {invoice.promised_count or 1}). "
        "Politely note that the agreed payment date passed without payment."
        if was_broken_promise else ""
    )
    vip_note = (
        f"INTERNAL OWNER NOTE ABOUT THIS CLIENT (apply subtly, never quote verbatim): {invoice.client_notes}"
        if (invoice.client_notes or "").strip() else ""
    )

    prompt = f"""
You are a polite, sharp accounts-receivable assistant writing on behalf of {settings.business_name}.
Draft an overdue invoice follow-up email AND a short WhatsApp follow-up.

Invoice Details:
- Invoice Number: {invoice.invoice_number}
- Client Name: {invoice.customer_name}
- Amount Due: {invoice.currency} {invoice.amount_due:,.2f}
- Original Due Date: {invoice.due_date.isoformat()} ({invoice.days_overdue} days overdue)
- Payment Info:
{pay_email}

Instructions:
- {tone_guide}
- {brand_voice}
- {broken_context}
- {vip_note}
- Include the EXACT tag [{invoice.invoice_number}] in the email subject line so replies track automatically.
- Include the exact payment link or payment details clearly.
- Sign off exactly as:
{sig}
- Also write a natural, conversational WhatsApp version (under 45 words) referencing the invoice number, amount, and payment info.
- Do NOT invent discounts, late fees, legal threats, or credit-reporting threats.

Return ONLY valid JSON with these exact keys:
{{
  "subject": "string",
  "email_body": "string",
  "whatsapp_body": "string"
}}
"""
    try:
        data = _generate_json_with_retry(prompt, temperature=0.35)
        if f"[{invoice.invoice_number}]" not in data.get("subject", ""):
            data["subject"] = f"{data.get('subject', 'Invoice Reminder')} [{invoice.invoice_number}]"
        return data
    except Exception as exc:
        print(f"[AI FALLBACK] Template used for {invoice.invoice_number}: {exc}")
        return _fallback_reminder(invoice, stage, settings, was_broken_promise)


def analyze_client_reply(reply_text: str, invoice, settings) -> dict:
    """
    Classifies an incoming client email reply and extracts any promised payment date.
    Intents: PROMISE_TO_PAY, ALREADY_PAID, DISPUTE, OUT_OF_OFFICE, REQUEST_DETAILS, UPDATE_CONTACT, NEEDS_HUMAN
    """
    today_str = date.today().isoformat()
    weekday_str = date.today().strftime("%A")
    sig = _signature_text(settings)

    prompt = f"""
You are an accounts-receivable AI analyzing a client's reply to an overdue invoice reminder.
Today's date is {today_str} ({weekday_str}).

Invoice: {invoice.invoice_number} for {invoice.currency} {invoice.amount_due:,.2f} (Client: {invoice.customer_name}).
Client's Reply (quoted history already removed):
\"\"\"{reply_text[:2000]}\"\"\"

Classify the intent into ONE of these exact values:
- "PROMISE_TO_PAY": Client commits to paying on a day/timeframe (e.g., "Friday", "end of month", "Jan 5"). Convert relative dates into exact YYYY-MM-DD based on today ({today_str}). If vague (e.g. "soon" or "next week"), pick the closest realistic business day.
- "ALREADY_PAID": Client claims payment was already sent / attaches receipt / gives transaction ref.
- "DISPUTE": Client questions amount, deliverables, quality, or denies owing it.
- "OUT_OF_OFFICE": Automated vacation responder. Extract return date as promised_date if stated.
- "REQUEST_DETAILS": Client asks to resend invoice PDF, PO number, tax cert, bank/M-Pesa details, or payment link.
- "UPDATE_CONTACT": Client asks to forward reminders to a different email/person (e.g. "send to accounts@...").
- "NEEDS_HUMAN": Client asks for a payment plan, phone call, extension negotiation, or sounds upset/angry.

Also draft a brief, polite acknowledgment reply ONLY if intent is PROMISE_TO_PAY (e.g., "Thanks for the update! I've noted payment for [Date] and paused reminders until then.\n\n{sig}"). Otherwise leave auto_reply null.

Return ONLY valid JSON with these exact keys:
{{
  "intent": "PROMISE_TO_PAY | ALREADY_PAID | DISPUTE | OUT_OF_OFFICE | REQUEST_DETAILS | UPDATE_CONTACT | NEEDS_HUMAN",
  "promised_date": "YYYY-MM-DD or null",
  "summary": "1-sentence summary for the business owner",
  "auto_reply": "string or null"
}}
"""
    try:
        return _generate_json_with_retry(prompt, temperature=0.1)
    except Exception as exc:
        print(f"[AI FALLBACK] Escalating reply for {invoice.invoice_number}: {exc}")
        return {
            "intent": "NEEDS_HUMAN",
            "promised_date": None,
            "summary": "AI was temporarily unavailable to classify this reply; please review manually.",
            "auto_reply": None,
        }