import os
import re
import json
import time
from datetime import date
from dotenv import load_dotenv
from google import genai
from google.genai import types, errors

load_dotenv(override=True)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()

client = genai.Client(api_key=GEMINI_API_KEY)

STAGE_GUIDELINES = {
    1: "Stage 1 (Polite & Warm): Friendly nudge assuming it simply slipped through the cracks. Keep it under 90 words.",
    2: "Stage 2 (Friendly Check-in): Polite follow-up asking if they received the invoice or if anything is holding up payment. Under 100 words.",
    3: "Stage 3 (Firm & Direct): Professional, firm tone. Note that the invoice is now significantly overdue and request a confirmed payment date by end of day. Under 110 words.",
    4: "Stage 4 (Final Notice): Serious, formal, calm final reminder stating that the account will be escalated to management / services may be paused if unpaid within 48 hours. Never sound abusive or illegal. Under 120 words.",
}


def _parse_json_response(raw_text: str) -> dict:
    """Safely parses JSON even if the model wraps it in markdown code fences."""
    cleaned = (raw_text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    return json.loads(cleaned)


def _generate_json_with_retry(prompt: str, temperature: float, max_retries: int = 3) -> dict:
    """Calls Gemini with automatic backoff on temporary 503/429 spikes."""
    last_error = None
    for attempt in range(max_retries):
        try:
            response = client.models.generate_content(
                model=MODEL_NAME,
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
                print(f"[AI RETRY] Gemini returned {getattr(exc, 'code', 'error')}. Retrying in {wait_seconds}s...")
                time.sleep(wait_seconds)
                continue
            raise
    raise last_error


def _fallback_reminder(invoice, stage: int, business_name: str, was_broken_promise: bool) -> dict:
    """Clean deterministic fallback used only if Gemini remains unavailable after retries."""
    pay_line = invoice.payment_link or "Reply to this email for bank transfer details"
    amount_str = f"{invoice.currency} {invoice.amount_due:,.2f}"
    promise_note = "We noticed the previously agreed payment date has now passed. " if was_broken_promise else ""

    if stage == 1:
        subject = f"Friendly reminder: Invoice [{invoice.invoice_number}] from {business_name}"
        email_body = (
            f"Hi {invoice.customer_name},\n\n"
            f"Hope you're doing well! Just a quick friendly nudge regarding invoice {invoice.invoice_number} "
            f"for {amount_str}, which was due on {invoice.due_date.isoformat()}.\n\n"
            f"{promise_note}You can settle it directly here:\n{pay_line}\n\n"
            f"Thanks so much,\nBilling Team, {business_name}"
        )
        wa_body = f"Hi {invoice.customer_name}, quick reminder on invoice {invoice.invoice_number} ({amount_str}). Pay easily here: {pay_line}"
    elif stage == 2:
        subject = f"Checking in on Invoice [{invoice.invoice_number}] - {business_name}"
        email_body = (
            f"Hi {invoice.customer_name},\n\n"
            f"Following up on invoice {invoice.invoice_number} ({amount_str}), now {invoice.days_overdue} days past due. "
            f"{promise_note}Please let us know if anything is holding up payment or when we can expect it.\n\n"
            f"Payment link: {pay_line}\n\n"
            f"Best regards,\nBilling Team, {business_name}"
        )
        wa_body = f"Hi {invoice.customer_name}, checking in on overdue invoice {invoice.invoice_number} ({amount_str}). Any issues, or can you settle here? {pay_line}"
    elif stage == 3:
        subject = f"Action Required: Overdue Invoice [{invoice.invoice_number}] - {business_name}"
        email_body = (
            f"Hi {invoice.customer_name},\n\n"
            f"Invoice {invoice.invoice_number} for {amount_str} is now {invoice.days_overdue} days overdue. "
            f"{promise_note}Please arrange payment today or reply with a confirmed payment date by end of day.\n\n"
            f"Payment link: {pay_line}\n\n"
            f"Regards,\nBilling Team, {business_name}"
        )
        wa_body = f"Hi {invoice.customer_name}, invoice {invoice.invoice_number} ({amount_str}) is {invoice.days_overdue} days overdue. Please pay today or share a firm date: {pay_line}"
    else:
        subject = f"Final Notice: Overdue Invoice [{invoice.invoice_number}] - {business_name}"
        email_body = (
            f"Hi {invoice.customer_name},\n\n"
            f"This is a final reminder regarding invoice {invoice.invoice_number} for {amount_str}, "
            f"now {invoice.days_overdue} days past due. {promise_note}"
            f"Please complete payment within 48 hours to avoid account escalation or service interruption.\n\n"
            f"Payment link: {pay_line}\n\n"
            f"Sincerely,\nBilling Team, {business_name}"
        )
        wa_body = f"Final notice for invoice {invoice.invoice_number} ({amount_str}, {invoice.days_overdue}d overdue). Please settle within 48h to avoid escalation: {pay_line}"

    return {"subject": subject, "email_body": email_body, "whatsapp_body": wa_body}


def draft_reminder(invoice, stage: int, business_name: str, was_broken_promise: bool = False) -> dict:
    """Returns JSON with subject, email_body, and whatsapp_body."""
    tone_guide = STAGE_GUIDELINES.get(stage, STAGE_GUIDELINES[3])
    broken_context = (
        "NOTE: The client previously promised to pay by a date that has now passed. "
        "Politely reference that the agreed date has passed without payment."
        if was_broken_promise else ""
    )

    prompt = f"""
You are a polite, sharp accounts-receivable assistant writing on behalf of {business_name}.
Draft an overdue invoice follow-up.

Invoice Details:
- Invoice Number: {invoice.invoice_number}
- Client Name: {invoice.customer_name}
- Amount Due: {invoice.currency} {invoice.amount_due:,.2f}
- Original Due Date: {invoice.due_date.isoformat()} ({invoice.days_overdue} days overdue)
- Payment Link: {invoice.payment_link or 'Reply for bank details'}

Instructions:
- {tone_guide}
- {broken_context}
- You MUST include the tag [{invoice.invoice_number}] in the email subject line so replies track automatically.
- Include the payment link clearly so they can pay in one click.
- Sign off as "Billing Team, {business_name}".
- Also write a shorter, conversational WhatsApp version (under 45 words) with the payment link.

Return ONLY valid JSON with these exact keys:
{{
  "subject": "string",
  "email_body": "string",
  "whatsapp_body": "string"
}}
"""
    try:
        return _generate_json_with_retry(prompt, temperature=0.4)
    except Exception as exc:
        print(f"[AI FALLBACK] Using built-in template for {invoice.invoice_number} because Gemini failed: {exc}")
        return _fallback_reminder(invoice, stage, business_name, was_broken_promise)


def analyze_client_reply(reply_text: str, invoice, business_name: str) -> dict:
    """
    Classifies an incoming client email reply and extracts any promised payment date.
    Intents: PROMISE_TO_PAY, ALREADY_PAID, DISPUTE, OUT_OF_OFFICE, NEEDS_HUMAN
    """
    today_str = date.today().isoformat()
    weekday_str = date.today().strftime("%A")

    prompt = f"""
You are an accounts-receivable AI analyzing a client's reply to an overdue invoice reminder.
Today's date is {today_str} ({weekday_str}).

Invoice: {invoice.invoice_number} for {invoice.currency} {invoice.amount_due:,.2f} (Client: {invoice.customer_name}).
Client's Reply:
\"\"\"{reply_text[:2000]}\"\"\"

Classify the intent into ONE of these exact values:
- "PROMISE_TO_PAY": Client commits to paying on a specific day/timeframe (e.g., "Friday", "next week", "on the 15th"). Convert relative dates like "Friday" into an exact YYYY-MM-DD date based on today ({today_str}).
- "ALREADY_PAID": Client claims they already sent payment or attaches/mentions a remittance.
- "DISPUTE": Client questions the amount, deliverables, quality, or says they don't owe it.
- "OUT_OF_OFFICE": Automated vacation/OOO responder. Extract return date as promised_date if mentioned.
- "NEEDS_HUMAN": Client asks for a payment plan, calls, complex billing change, or expresses anger.

Also draft a brief, polite acknowledgment reply ONLY if intent is PROMISE_TO_PAY (e.g., "Thanks for the update! I've noted payment for [Date] and paused reminders until then."). Otherwise leave auto_reply empty.

Return ONLY valid JSON with these exact keys:
{{
  "intent": "PROMISE_TO_PAY | ALREADY_PAID | DISPUTE | OUT_OF_OFFICE | NEEDS_HUMAN",
  "promised_date": "YYYY-MM-DD or null",
  "summary": "1-sentence summary for the business owner",
  "auto_reply": "string or null"
}}
"""
    try:
        return _generate_json_with_retry(prompt, temperature=0.1)
    except Exception as exc:
        print(f"[AI FALLBACK] Escalating reply for {invoice.invoice_number} to human because Gemini failed: {exc}")
        return {
            "intent": "NEEDS_HUMAN",
            "promised_date": None,
            "summary": "AI was temporarily unavailable to parse this reply; please review manually.",
            "auto_reply": None,
        }