import os
import time
from datetime import datetime, date, timedelta
from sqlalchemy.orm import Session
from database import Invoice, InteractionLog, BusinessSettings, get_settings_for_workspace
import ai_brain
import channels


def group_totals_by_currency(invoices: list[Invoice]) -> dict[str, float]:
    totals: dict[str, float] = {}
    for inv in invoices:
        ccy = (inv.currency or "USD").upper()
        totals[ccy] = totals.get(ccy, 0.0) + float(inv.amount_due or 0.0)
    return dict(sorted(totals.items()))


def format_currency_totals(totals: dict[str, float], fallback_currency: str = "USD") -> str:
    if not totals:
        return f"{fallback_currency} 0.00"
    return " · ".join(f"{ccy} {amt:,.2f}" for ccy, amt in totals.items())


def _clear_pending_draft(inv: Invoice):
    inv.pending_subject = None
    inv.pending_email_body = None
    inv.pending_whatsapp_body = None
    inv.pending_stage = None
    inv.pending_is_broken_promise = False


def _stage1_days(settings: BusinessSettings) -> int:
    return max(0, settings.stage1_days if settings.stage1_days is not None else 1)


def _stage_schedule(settings: BusinessSettings) -> dict[int, int]:
    s1 = _stage1_days(settings)
    s2 = max(s1 + 1, settings.stage2_days if settings.stage2_days is not None else 7)
    s3 = max(s2 + 1, settings.stage3_days if settings.stage3_days is not None else 14)
    s4 = max(s3 + 1, settings.stage4_days if settings.stage4_days is not None else 21)
    return {1: s1, 2: s2, 3: s3, 4: s4}


def _reply_to_for(settings: BusinessSettings) -> str:
    """
    Routes client replies to the monitored IMAP inbox if configured,
    otherwise directly to the business owner's alert email.
    """
    if channels.is_imap_configured():
        return (os.getenv("EMAIL_ADDRESS") or "").strip()
    return (settings.owner_email or os.getenv("OWNER_EMAIL") or "").strip()


def _next_stage_for(inv: Invoice, settings: BusinessSettings) -> int | None:
    days = inv.days_overdue
    if days < _stage1_days(settings):
        return None

    min_gap = max(1, settings.min_gap_days if settings.min_gap_days is not None else 4)
    if inv.last_contacted_at:
        elapsed_seconds = (datetime.utcnow() - inv.last_contacted_at).total_seconds()
        # 30-minute grace buffer prevents hourly cron drift from delaying an escalation by a full day
        if elapsed_seconds < (min_gap * 86400 - 1800):
            return None

    next_stage = (inv.escalation_stage or 0) + 1
    if next_stage > 4:
        return None

    schedule = _stage_schedule(settings)
    if days >= schedule[next_stage]:
        return next_stage
    return None


def _deliver_reminder(
    db: Session,
    inv: Invoice,
    settings: BusinessSettings,
    stage: int,
    subject: str,
    email_body: str,
    whatsapp_body: str,
) -> tuple[bool, str | None]:
    email_ok, msg_id, err = channels.send_email(
        to_email=inv.customer_email,
        subject=subject,
        body=email_body,
        business_name=f"{settings.business_name} Billing",
        payment_link=inv.payment_link or "",
        in_reply_to=inv.last_message_id or "",
        reply_to=_reply_to_for(settings),
    )
    if not email_ok:
        db.add(InteractionLog(
            invoice_id=inv.id,
            direction="SYSTEM",
            channel="EMAIL",
            summary=f"Failed sending Stage {stage} Email",
            content=err or "Unknown email delivery error",
        ))
        return False, err

    if msg_id:
        inv.last_message_id = msg_id
    inv.last_whatsapp_draft = whatsapp_body or inv.last_whatsapp_draft
    inv.escalation_stage = stage
    inv.last_contacted_at = datetime.utcnow()
    _clear_pending_draft(inv)

    db.add(InteractionLog(
        invoice_id=inv.id,
        direction="OUTBOUND",
        channel="EMAIL",
        summary=f"Sent Stage {stage} Email",
        content=f"Subject: {subject}\n\n{email_body}",
    ))

    if stage >= 2 and inv.customer_phone and channels.is_whatsapp_api_configured():
        wa_ok, wa_err = channels.send_whatsapp(inv.customer_phone, whatsapp_body)
        if wa_ok:
            db.add(InteractionLog(
                invoice_id=inv.id,
                direction="OUTBOUND",
                channel="WHATSAPP",
                summary=f"Sent Stage {stage} WhatsApp",
                content=whatsapp_body,
            ))
        elif wa_err:
            print(f"[WHATSAPP WARN] {inv.invoice_number}: {wa_err}")

    if stage == 4:
        inv.status = "NEEDS_HUMAN"
        inv.ai_notes = "Final Stage 4 reminder sent. Consider calling the client directly."
        channels.notify_owner(
            f"Final Notice Sent: {inv.invoice_number} ({inv.customer_name})",
            f"Final Stage 4 reminder was sent for {inv.currency} {inv.amount_due:,.2f} "
            f"({inv.days_overdue} days overdue).\n\nConsider calling {inv.customer_name} directly.",
            owner_email=settings.owner_email,
            business_name=settings.business_name,
        )

    return True, None


def approve_and_send_draft(
    db: Session,
    workspace_id: int,
    invoice_id: int,
    subject: str,
    email_body: str,
    whatsapp_body: str = "",
) -> tuple[bool, str]:
    settings = get_settings_for_workspace(db, workspace_id)
    inv = db.query(Invoice).filter(Invoice.id == invoice_id, Invoice.workspace_id == workspace_id).first()
    if not inv or not settings:
        return False, "Invoice not found."
    if inv.status == "PAID":
        _clear_pending_draft(inv)
        db.commit()
        return False, "Invoice is already marked PAID."

    stage = inv.pending_stage or max((inv.escalation_stage or 0) + 1, 1)
    if f"[{inv.invoice_number}]" not in subject:
        subject = f"{subject.strip()} [{inv.invoice_number}]"

    ok, err = _deliver_reminder(db, inv, settings, stage, subject.strip(), email_body.strip(), whatsapp_body.strip())
    db.commit()
    if not ok:
        return False, f"Failed to send email: {err}"
    return True, f"Stage {stage} reminder sent to {inv.customer_email}."


def discard_draft(db: Session, workspace_id: int, invoice_id: int) -> tuple[bool, str]:
    inv = db.query(Invoice).filter(Invoice.id == invoice_id, Invoice.workspace_id == workspace_id).first()
    if not inv:
        return False, "Invoice not found."
    _clear_pending_draft(inv)
    db.add(InteractionLog(
        invoice_id=inv.id,
        direction="SYSTEM",
        channel="INTERNAL",
        summary="Owner discarded pending draft",
        content="Draft removed without sending.",
    ))
    db.commit()
    return True, f"Draft for {inv.invoice_number} discarded."


def send_manual_message(db: Session, workspace_id: int, invoice_id: int, subject: str, body: str) -> tuple[bool, str]:
    settings = get_settings_for_workspace(db, workspace_id)
    inv = db.query(Invoice).filter(Invoice.id == invoice_id, Invoice.workspace_id == workspace_id).first()
    if not inv or not settings:
        return False, "Invoice not found."

    if f"[{inv.invoice_number}]" not in subject:
        subject = f"{subject.strip()} [{inv.invoice_number}]"

    ok, msg_id, err = channels.send_email(
        to_email=inv.customer_email,
        subject=subject,
        body=body,
        business_name=f"{settings.business_name} Billing",
        payment_link=inv.payment_link or "",
        in_reply_to=inv.last_message_id or "",
        reply_to=_reply_to_for(settings),
    )
    if not ok:
        return False, f"Email failed: {err}"

    if msg_id:
        inv.last_message_id = msg_id
    inv.last_contacted_at = datetime.utcnow()
    db.add(InteractionLog(
        invoice_id=inv.id,
        direction="OUTBOUND",
        channel="EMAIL",
        summary="Owner sent manual email",
        content=f"Subject: {subject}\n\n{body}",
    ))
    db.commit()
    return True, f"Manual email sent to {inv.customer_email}."


def _match_reply_to_invoice(
    db: Session,
    rep: dict,
    workspace_id: int | None,
    is_simulated: bool,
) -> Invoice | None:
    """
    Strictly tenant-safe invoice matcher so two businesses with the same
    invoice number (e.g. INV-1001) never leak replies across workspaces.
    """
    base_q = db.query(Invoice).filter(Invoice.status != "PAID")
    if workspace_id is not None:
        base_q = base_q.filter(Invoice.workspace_id == workspace_id)

    # 1. Exact Message-ID thread match (globally unique per email)
    if rep.get("matched_message_id"):
        inv = base_q.filter(Invoice.last_message_id == rep["matched_message_id"]).first()
        if inv:
            return inv

    inv_num = (rep.get("invoice_number") or "").strip()
    sender = (rep.get("sender_email") or "").strip().lower()
    if not inv_num:
        return None

    # 2. Exact invoice number + exact client email match
    if sender:
        inv = base_q.filter(
            Invoice.invoice_number == inv_num,
            Invoice.customer_email.ilike(sender),
        ).first()
        if inv:
            return inv

    # 3. Simulated replies are always scoped to the logged-in owner's workspace
    if is_simulated and workspace_id is not None:
        return base_q.filter(Invoice.invoice_number == inv_num).first()

    # 4. Safe fallback for colleague replies or bounces: only match if unambiguous
    candidates = base_q.filter(Invoice.invoice_number == inv_num).all()
    if len(candidates) == 1:
        only_inv = candidates[0]
        if rep.get("is_bounce"):
            return only_inv
        sender_domain = sender.split("@")[1] if "@" in sender else ""
        client_domain = (only_inv.customer_email or "").lower().split("@")[1] if "@" in (only_inv.customer_email or "") else ""
        if sender_domain and sender_domain == client_domain:
            return only_inv
        if workspace_id is not None:
            return only_inv

    # Multiple workspaces share this invoice number and sender didn't match — never guess
    if len(candidates) > 1 and sender and "@" in sender:
        sender_domain = sender.split("@")[1]
        domain_matches = [
            c for c in candidates
            if "@" in (c.customer_email or "") and c.customer_email.lower().split("@")[1] == sender_domain
        ]
        if len(domain_matches) == 1:
            return domain_matches[0]

    return None


def process_incoming_replies(
    db: Session,
    workspace_id: int | None = None,
    simulated_replies: list[dict] | None = None,
) -> int:
    is_simulated = simulated_replies is not None
    if is_simulated:
        replies = simulated_replies
    else:
        q = db.query(Invoice).filter(Invoice.status != "PAID")
        if workspace_id is not None:
            q = q.filter(Invoice.workspace_id == workspace_id)
        open_invs = q.all()
        inv_numbers = {i.invoice_number for i in open_invs if i.invoice_number}
        msg_ids = {i.last_message_id for i in open_invs if i.last_message_id}
        replies = channels.fetch_unread_replies(inv_numbers, msg_ids)

    processed = 0
    for rep in replies:
        try:
            inv = _match_reply_to_invoice(db, rep, workspace_id, is_simulated=is_simulated)
            if not inv:
                continue

            settings = get_settings_for_workspace(db, inv.workspace_id)
            if not settings:
                continue

            if rep.get("is_bounce"):
                _clear_pending_draft(inv)
                inv.status = "NEEDS_HUMAN"
                inv.ai_notes = f"Email bounced for {inv.customer_email}. Please verify client's email address."
                db.add(InteractionLog(
                    invoice_id=inv.id,
                    direction="INBOUND",
                    channel="EMAIL",
                    summary="Email bounce detected",
                    content=rep.get("body", "")[:500],
                ))
                channels.notify_owner(
                    f"Email Bounced: {inv.invoice_number} ({inv.customer_name})",
                    f"Delivery to {inv.customer_email} bounced. Update the email address on the invoice page.",
                    owner_email=settings.owner_email,
                    business_name=settings.business_name,
                )
                db.commit()
                processed += 1
                continue

            analysis = ai_brain.analyze_client_reply(rep["body"], inv, settings)
            intent = analysis.get("intent", "NEEDS_HUMAN")
            summary = analysis.get("summary", "Client replied.")
            promised_str = analysis.get("promised_date")

            db.add(InteractionLog(
                invoice_id=inv.id,
                direction="INBOUND",
                channel="EMAIL",
                summary=f"Reply classified: {intent}",
                content=f"{summary}\n\nClient said:\n{rep['body'][:600]}",
            ))

            if intent in ("PROMISE_TO_PAY", "OUT_OF_OFFICE") and promised_str:
                try:
                    promised_date = date.fromisoformat(promised_str)
                except ValueError:
                    promised_date = date.today() + timedelta(days=5)

                _clear_pending_draft(inv)
                inv.status = "PROMISED"
                inv.snoozed_until = datetime.combine(promised_date, datetime.min.time())
                inv.ai_notes = f"{summary} (Paused until {promised_date.isoformat()})"

                auto_reply = analysis.get("auto_reply")
                if auto_reply and intent == "PROMISE_TO_PAY":
                    ok, msg_id, _ = channels.send_email(
                        to_email=inv.customer_email,
                        subject=f"Re: Invoice [{inv.invoice_number}]",
                        body=auto_reply,
                        business_name=f"{settings.business_name} Billing",
                        in_reply_to=inv.last_message_id or "",
                        reply_to=_reply_to_for(settings),
                    )
                    if ok:
                        if msg_id:
                            inv.last_message_id = msg_id
                        db.add(InteractionLog(
                            invoice_id=inv.id,
                            direction="OUTBOUND",
                            channel="EMAIL",
                            summary="Auto-acknowledged payment promise",
                            content=auto_reply,
                        ))

            elif intent == "ALREADY_PAID":
                _clear_pending_draft(inv)
                inv.status = "NEEDS_HUMAN"
                inv.ai_notes = f"Client claims already paid: {summary}"
                channels.notify_owner(
                    f"Verify Payment: {inv.invoice_number} ({inv.customer_name})",
                    f"{inv.customer_name} replied claiming invoice {inv.invoice_number} "
                    f"({inv.currency} {inv.amount_due:,.2f}) is already paid.\n\n"
                    f"Summary: {summary}\n\nCheck your bank/M-Pesa statement and mark PAID in the dashboard.",
                    owner_email=settings.owner_email,
                    business_name=settings.business_name,
                )

            else:
                _clear_pending_draft(inv)
                inv.status = "NEEDS_HUMAN"
                inv.ai_notes = f"Escalated ({intent}): {summary}"
                channels.notify_owner(
                    f"Human Needed ({intent}): {inv.invoice_number} ({inv.customer_name})",
                    f"Automated chasing is PAUSED.\n\nSummary: {summary}\n\nMessage:\n{rep['body'][:800]}",
                    owner_email=settings.owner_email,
                    business_name=settings.business_name,
                )

            db.commit()
            processed += 1
        except Exception as exc:
            db.rollback()
            print(f"[ERROR] Failed processing reply for {rep.get('invoice_number')}: {exc}")

    return processed


def run_chasing_cycle(
    db: Session,
    workspace_id: int | None = None,
    ignore_weekend: bool = False,
    check_replies: bool = True,
) -> dict:
    replies_handled = process_incoming_replies(db, workspace_id=workspace_id) if check_replies else 0
    today = date.today()

    if workspace_id is not None:
        ws = get_settings_for_workspace(db, workspace_id)
        workspaces = [ws] if ws else []
    else:
        workspaces = db.query(BusinessSettings).all()

    sent_count = queued_count = escalated_count = error_count = 0

    for settings in workspaces:
        if settings.skip_weekends and not ignore_weekend and today.weekday() >= 5:
            continue

        candidates = (
            db.query(Invoice)
            .filter(Invoice.workspace_id == settings.id, Invoice.status.in_(["OPEN", "PROMISED"]))
            .all()
        )

        for inv in candidates:
            try:
                was_broken_promise = False

                if inv.status == "PROMISED":
                    snooze_date = inv.snoozed_date
                    if snooze_date and today <= snooze_date:
                        continue
                    inv.status = "OPEN"
                    inv.snoozed_until = None
                    inv.promised_count = (inv.promised_count or 0) + 1
                    was_broken_promise = True
                    inv.ai_notes = f"Missed payment promise #{inv.promised_count} (was {snooze_date}). Resuming chase."
                    db.add(InteractionLog(
                        invoice_id=inv.id,
                        direction="SYSTEM",
                        channel="INTERNAL",
                        summary=f"Missed promised payment date ({snooze_date})",
                        content=f"Client did not pay by promised date #{inv.promised_count}. Resuming polite follow-up.",
                    ))
                    if inv.promised_count >= 2:
                        channels.notify_owner(
                            f"Repeat Missed Promise ({inv.promised_count}x): {inv.invoice_number}",
                            f"{inv.customer_name} has now missed {inv.promised_count} promised payment dates "
                            f"for {inv.currency} {inv.amount_due:,.2f}. Consider a personal phone call.",
                            owner_email=settings.owner_email,
                            business_name=settings.business_name,
                        )

                if settings.send_mode == "review_first" and inv.has_pending_draft:
                    continue

                next_stage = _next_stage_for(inv, settings)
                if was_broken_promise and next_stage is None and (inv.escalation_stage or 0) < 4:
                    next_stage = min((inv.escalation_stage or 0) + 1, 4)

                if not next_stage:
                    if was_broken_promise:
                        db.commit()
                    continue

                draft = ai_brain.draft_reminder(inv, next_stage, settings, was_broken_promise)
                inv.last_whatsapp_draft = draft.get("whatsapp_body", "")

                if settings.send_mode == "review_first":
                    inv.pending_subject = draft["subject"]
                    inv.pending_email_body = draft["email_body"]
                    inv.pending_whatsapp_body = draft["whatsapp_body"]
                    inv.pending_stage = next_stage
                    inv.pending_is_broken_promise = was_broken_promise
                    db.commit()
                    queued_count += 1
                else:
                    ok, _ = _deliver_reminder(
                        db, inv, settings, next_stage,
                        draft["subject"], draft["email_body"], draft["whatsapp_body"],
                    )
                    db.commit()
                    if ok:
                        sent_count += 1
                        if next_stage == 4:
                            escalated_count += 1
                    else:
                        error_count += 1

                if (sent_count + queued_count) > 1:
                    time.sleep(0.3)

            except Exception as exc:
                db.rollback()
                error_count += 1
                print(f"[ERROR] Failed chasing {inv.invoice_number}: {exc}")

    return {
        "replies_handled": replies_handled,
        "reminders_sent": sent_count,
        "drafts_queued": queued_count,
        "escalated_to_owner": escalated_count,
        "errors": error_count,
    }


def send_weekly_digest(db: Session, workspace_id: int) -> tuple[bool, str]:
    settings = get_settings_for_workspace(db, workspace_id)
    if not settings or not settings.owner_email:
        return False, "Set your Owner Alert Email inside Settings first."

    cutoff = datetime.utcnow() - timedelta(days=7)
    all_invs = db.query(Invoice).filter(Invoice.workspace_id == workspace_id).all()

    paid_this_week = [i for i in all_invs if i.status == "PAID" and i.paid_at and i.paid_at >= cutoff]
    overdue_open = [i for i in all_invs if i.status in ("OPEN", "PROMISED", "NEEDS_HUMAN") and i.days_overdue > 0]
    promised = [i for i in all_invs if i.status == "PROMISED"]
    needs_human = [i for i in all_invs if i.status == "NEEDS_HUMAN"]
    pending_review = [i for i in all_invs if i.has_pending_draft]

    rec_str = format_currency_totals(group_totals_by_currency(paid_this_week), settings.default_currency)
    out_str = format_currency_totals(group_totals_by_currency(overdue_open), settings.default_currency)
    prom_str = format_currency_totals(group_totals_by_currency(promised), settings.default_currency)

    subject = f"Weekly Cash-Recovery Report — {settings.business_name} ({date.today().isoformat()})"
    body_lines = [
        "Hi,",
        "",
        f"Here is your 7-day accounts-receivable summary for {settings.business_name}:",
        "",
        f"• Recovered (last 7 days): {rec_str} ({len(paid_this_week)} invoice(s))",
        f"• Promised to pay: {prom_str} ({len(promised)} invoice(s))",
        f"• Total overdue outstanding: {out_str} ({len(overdue_open)} invoice(s))",
        f"• Needs your attention: {len(needs_human)} invoice(s)",
        f"• Drafts awaiting approval: {len(pending_review)} invoice(s)",
        "",
    ]
    if needs_human:
        body_lines.append("Invoices needing you:")
        for inv in needs_human[:10]:
            body_lines.append(f"  - {inv.invoice_number} ({inv.customer_name}): {inv.currency} {inv.amount_due:,.2f} — {inv.ai_notes}")
        body_lines.append("")
    body_lines.append("Keep cash flowing,\nYour Invoice Chaser Agent")

    ok, err = channels.send_digest_email(settings.owner_email, settings.business_name, subject, "\n".join(body_lines))
    if not ok:
        return False, f"Failed to send digest: {err}"
    return True, f"Weekly digest sent to {settings.owner_email}."