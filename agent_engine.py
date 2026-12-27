import os
import time
from datetime import datetime, date, timedelta
from dotenv import load_dotenv
from sqlalchemy.orm import Session
from database import Invoice, InteractionLog
import ai_brain
import channels

load_dotenv(override=True)
BUSINESS_NAME = os.getenv("BUSINESS_NAME", "Our Company")

# Minimum days overdue for each escalation stage
STAGE_SCHEDULE = {
    1: 1,   # Day +1 overdue: Polite email
    2: 7,   # Day +7 overdue: Email + WhatsApp check-in
    3: 14,  # Day +14 overdue: Firm Email + WhatsApp
    4: 21,  # Day +21 overdue: Final notice + Alert Owner
}


def process_incoming_replies(db: Session, simulated_replies: list[dict] | None = None) -> int:
    """Checks inbox (or simulated replies for testing) and updates invoice states."""
    replies = simulated_replies if simulated_replies is not None else channels.fetch_unread_replies()
    processed = 0

    for rep in replies:
        try:
            inv = (
                db.query(Invoice)
                .filter(Invoice.invoice_number == rep["invoice_number"])
                .first()
            )
            if not inv or inv.status == "PAID":
                continue

            analysis = ai_brain.analyze_client_reply(rep["body"], inv, BUSINESS_NAME)
            intent = analysis.get("intent", "NEEDS_HUMAN")
            summary = analysis.get("summary", "Client replied.")
            promised_str = analysis.get("promised_date")

            db.add(InteractionLog(
                invoice_id=inv.id,
                direction="INBOUND",
                channel="EMAIL",
                summary=f"Reply classified: {intent}",
                content=f"{summary}\n\nOriginal:\n{rep['body'][:500]}",
            ))

            if intent in ("PROMISE_TO_PAY", "OUT_OF_OFFICE") and promised_str:
                try:
                    promised_date = date.fromisoformat(promised_str)
                except ValueError:
                    promised_date = date.today() + timedelta(days=5)

                inv.status = "PROMISED"
                inv.snoozed_until = datetime.combine(promised_date, datetime.min.time())
                inv.ai_notes = f"{summary} (Paused until {promised_date.isoformat()})"

                auto_reply = analysis.get("auto_reply")
                if auto_reply and intent == "PROMISE_TO_PAY":
                    channels.send_email(
                        inv.customer_email,
                        f"Re: Invoice [{inv.invoice_number}]",
                        auto_reply,
                    )
                    db.add(InteractionLog(
                        invoice_id=inv.id,
                        direction="OUTBOUND",
                        channel="EMAIL",
                        summary="Auto-acknowledged payment promise",
                        content=auto_reply,
                    ))

            elif intent == "ALREADY_PAID":
                inv.status = "NEEDS_HUMAN"
                inv.ai_notes = f"Client says already paid: {summary}"
                channels.notify_owner(
                    f"Verify Payment: {inv.invoice_number} ({inv.customer_name})",
                    f"{inv.customer_name} replied claiming invoice {inv.invoice_number} "
                    f"({inv.currency} {inv.amount_due:,.2f}) is already paid.\n\n"
                    f"Summary: {summary}\n\nCheck your bank and mark as PAID in the dashboard.",
                )

            else:
                inv.status = "NEEDS_HUMAN"
                inv.ai_notes = f"Escalated ({intent}): {summary}"
                channels.notify_owner(
                    f"Human Needed: {inv.invoice_number} ({inv.customer_name})",
                    f"Client replied with intent [{intent}]. Chasing has been PAUSED.\n\n"
                    f"Summary: {summary}\n\nMessage:\n{rep['body'][:800]}",
                )

            db.commit()
            processed += 1
        except Exception as exc:
            db.rollback()
            print(f"[ERROR] Failed processing reply for {rep.get('invoice_number')}: {exc}")

    return processed


def _next_stage_for(inv: Invoice) -> int | None:
    """Determines whether the invoice is ready for the next escalation stage."""
    days = inv.days_overdue
    if days < 1:
        return None

    # Never contact more than once every 4 days unless a promised date just broke
    if inv.last_contacted_at and (datetime.utcnow() - inv.last_contacted_at).days < 4:
        return None

    next_stage = inv.escalation_stage + 1
    if next_stage > 4:
        return None

    if days >= STAGE_SCHEDULE[next_stage]:
        return next_stage
    return None


def run_chasing_cycle(db: Session) -> dict:
    """Main daily workflow: read replies first, then chase eligible overdue invoices."""
    replies_handled = process_incoming_replies(db)
    today = date.today()
    sent_count = 0
    escalated_count = 0
    error_count = 0

    candidates = (
        db.query(Invoice)
        .filter(Invoice.status.in_(["OPEN", "PROMISED"]))
        .all()
    )

    for inv in candidates:
        try:
            was_broken_promise = False

            # Respect active payment promises until the day AFTER the promised date
            if inv.status == "PROMISED":
                snooze_date = (
                    inv.snoozed_until.date()
                    if isinstance(inv.snoozed_until, datetime)
                    else inv.snoozed_until
                )
                if snooze_date and today <= snooze_date:
                    continue
                inv.status = "OPEN"
                was_broken_promise = True
                inv.ai_notes = f"Promised date ({snooze_date}) passed unpaid. Resuming chase."

            next_stage = _next_stage_for(inv)
            if was_broken_promise and next_stage is None and inv.escalation_stage < 4:
                next_stage = min(inv.escalation_stage + 1, 4)

            if not next_stage:
                continue

            draft = ai_brain.draft_reminder(inv, next_stage, BUSINESS_NAME, was_broken_promise)

            # 1. Send Email
            email_ok = channels.send_email(
                inv.customer_email,
                draft["subject"],
                draft["email_body"],
            )
            if email_ok:
                db.add(InteractionLog(
                    invoice_id=inv.id,
                    direction="OUTBOUND",
                    channel="EMAIL",
                    summary=f"Sent Stage {next_stage} Email",
                    content=f"Subject: {draft['subject']}\n\n{draft['email_body']}",
                ))

            # 2. Send WhatsApp from Stage 2 onward if phone number exists
            if next_stage >= 2 and inv.customer_phone:
                wa_ok = channels.send_whatsapp(inv.customer_phone, draft["whatsapp_body"])
                if wa_ok:
                    db.add(InteractionLog(
                        invoice_id=inv.id,
                        direction="OUTBOUND",
                        channel="WHATSAPP",
                        summary=f"Sent Stage {next_stage} WhatsApp",
                        content=draft["whatsapp_body"],
                    ))

            inv.escalation_stage = next_stage
            inv.last_contacted_at = datetime.utcnow()

            # 3. On Stage 4, alert the business owner to step in if still unpaid
            if next_stage == 4:
                inv.status = "NEEDS_HUMAN"
                inv.ai_notes = "Final Stage 4 reminder sent. Owner review recommended."
                channels.notify_owner(
                    f"Final Notice Sent: {inv.invoice_number} ({inv.customer_name})",
                    f"Sent final Stage 4 reminder for {inv.currency} {inv.amount_due:,.2f} "
                    f"({inv.days_overdue} days overdue). Consider calling the client directly.",
                )
                escalated_count += 1

            # Commit immediately per invoice so sent reminders are never lost or duplicated
            db.commit()
            sent_count += 1

            # Gentle pacing between API calls to avoid free-tier burst spikes
            time.sleep(1.5)

        except Exception as exc:
            db.rollback()
            error_count += 1
            print(f"[ERROR] Failed chasing invoice {inv.invoice_number}: {exc}")

    return {
        "replies_handled": replies_handled,
        "reminders_sent": sent_count,
        "escalated_to_owner": escalated_count,
        "errors": error_count,
    }