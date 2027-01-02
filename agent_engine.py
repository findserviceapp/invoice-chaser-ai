import os
import time
from datetime import datetime, date, timedelta
from sqlalchemy.orm import Session
from database import Invoice, InteractionLog, BusinessSettings, get_settings_for_workspace
import ai_brain
import auth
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


def build_action_url(inv: Invoice) -> str:
    base = channels.app_base_url()
    if not base:
        return ""
    token = auth.create_action_token(inv.id, inv.workspace_id, inv.invoice_number)
    return f"{base}/act/{token}"


def build_invoice_admin_url(inv: Invoice) -> str:
    base = channels.app_base_url()
    if not base:
        return ""
    return f"{base}/invoices/{inv.id}"


def build_telegram_reply_markup(inv: Invoice, action_url: str = "") -> dict:
    """All callback_data payloads stay well below Telegram's 64-byte limit."""
    rows: list[list[dict]] = []
    if inv.payment_link and inv.payment_link.startswith(("http://", "https://")):
        rows.append([{"text": "Pay Online", "url": inv.payment_link}])
    rows.append([
        {"text": "I've Paid", "callback_data": f"paid:{inv.id}"},
        {"text": "Pay in 3d", "callback_data": f"p3:{inv.id}"},
        {"text": "Pay in 7d", "callback_data": f"p7:{inv.id}"},
    ])
    rows.append([
        {"text": "Flag Issue", "callback_data": f"disp:{inv.id}"},
        {"text": "Stop Reminders", "callback_data": f"stop:{inv.id}"},
    ])
    if action_url and action_url.startswith(("http://", "https://")):
        rows.append([{"text": "Pick Exact Date / More Options", "url": action_url}])
    return {"inline_keyboard": rows}


def _build_sms_text(inv: Invoice, settings: BusinessSettings, stage: int, action_url: str = "") -> str:
    """
    Builds a crisp transactional SMS (no marketing/promotional text for CAK compliance).
    Prefers the 1-tap action link (or payment link) so clients can resolve immediately.
    """
    biz = (settings.business_name or "Billing").strip()[:24]
    first = (inv.customer_name or "there").strip().split(" ")[0][:16]
    amt = f"{inv.currency} {inv.amount_due:,.2f}"
    days = max(0, inv.days_overdue)
    link = action_url or (inv.payment_link or "").strip()

    if stage == 1:
        lead = f"Hi {first}, reminder from {biz}: Inv {inv.invoice_number} ({amt}) is due."
    elif stage == 2:
        lead = f"{biz} reminder: Inv {inv.invoice_number} ({amt}) is {days}d overdue."
    elif stage == 3:
        lead = f"Urgent from {biz}: Inv {inv.invoice_number} ({amt}) is {days}d overdue."
    else:
        lead = f"Final notice ({biz}): Inv {inv.invoice_number} ({amt}) is {days}d overdue."

    if link:
        return f"{lead} Update/Pay: {link}"
    return f"{lead} Please check your email for payment details."


def _next_stage_for(inv: Invoice, settings: BusinessSettings) -> int | None:
    if inv.reminders_opted_out:
        return None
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
    if inv.reminders_opted_out:
        return False, "Client opted out of reminders."

    action_url = build_action_url(inv)
    admin_url = build_invoice_admin_url(inv)

    # 1. Primary formal channel: Email (with 1-tap self-service action link)
    email_ok, msg_id, err = channels.send_email(
        to_email=inv.customer_email,
        subject=subject,
        body=email_body,
        business_name=f"{settings.business_name} Billing",
        payment_link=inv.payment_link or "",
        in_reply_to=inv.last_message_id or "",
        reply_to=_reply_to_for(settings),
        action_url=action_url,
    )
    if not email_ok:
        db.add(InteractionLog(
            invoice_id=inv.id,
            direction="SYSTEM",
            channel="EMAIL",
            summary=f"Failed sending Stage {stage} Email",
            content=err or "Unknown email delivery error",
            delivery_status="Failed",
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
        external_ref=msg_id or "",
        delivery_status="Sent",
    ))

    # 2. Telegram Bot (FREE forever — runs whenever client opted in & linked Telegram)
    tg_chat = (inv.customer_telegram_chat_id or "").strip()
    if tg_chat and (inv.telegram_opt_in is not False) and channels.is_telegram_configured():
        tg_text = whatsapp_body.strip() if whatsapp_body else _build_sms_text(inv, settings, stage, action_url="")
        tg_header = f"{settings.business_name} — Invoice {inv.invoice_number} ({inv.currency} {inv.amount_due:,.2f})\n\n"
        tg_ok, tg_mid, tg_err = channels.send_telegram(
            tg_chat,
            tg_header + tg_text,
            reply_markup=build_telegram_reply_markup(inv, action_url=action_url),
        )
        if tg_ok:
            db.add(InteractionLog(
                invoice_id=inv.id,
                direction="OUTBOUND",
                channel="TELEGRAM",
                summary=f"Sent Stage {stage} Telegram",
                content=tg_text,
                external_ref=tg_mid or "",
                delivery_status="Sent",
            ))
        elif tg_err:
            db.add(InteractionLog(
                invoice_id=inv.id,
                direction="SYSTEM",
                channel="TELEGRAM",
                summary=f"Stage {stage} Telegram failed",
                content=tg_err,
                delivery_status="Failed",
            ))

    # 3. WhatsApp Cloud API (v27.0, optional if configured)
    if (
        stage >= 2
        and inv.customer_phone
        and (inv.whatsapp_opt_in is not False)
        and channels.is_whatsapp_api_configured()
    ):
        wa_ok, wa_err = channels.send_whatsapp(inv.customer_phone, whatsapp_body)
        if wa_ok:
            db.add(InteractionLog(
                invoice_id=inv.id,
                direction="OUTBOUND",
                channel="WHATSAPP",
                summary=f"Sent Stage {stage} WhatsApp",
                content=whatsapp_body,
                delivery_status="Sent",
            ))
        elif wa_err:
            print(f"[WHATSAPP WARN] {inv.invoice_number}: {wa_err}")

    # 4. Africa's Talking LIVE Real-Time SMS (respects Workspace toggle, min stage & client consent)
    sms_enabled = (settings.sms_enabled is not False)
    sms_min_stage = max(1, min(4, settings.sms_min_stage if settings.sms_min_stage is not None else 2))
    if (
        sms_enabled
        and stage >= sms_min_stage
        and inv.customer_phone
        and (inv.sms_opt_in is not False)
        and channels.is_sms_configured()
    ):
        sms_body = _build_sms_text(inv, settings, stage, action_url=action_url)
        sms_ok, sms_meta, sms_err = channels.send_sms(
            inv.customer_phone,
            sms_body,
            sender_id=settings.sms_sender_id or "",
        )
        inv.last_sms_message_id = sms_meta.get("message_id") or inv.last_sms_message_id
        inv.last_sms_status = sms_meta.get("status") or ("Sent" if sms_ok else "Failed")
        if sms_ok:
            db.add(InteractionLog(
                invoice_id=inv.id,
                direction="OUTBOUND",
                channel="SMS",
                summary=f"Sent Stage {stage} SMS ({sms_meta.get('status') or 'Sent'})",
                content=f"To: {sms_meta.get('number') or inv.customer_phone}\n{sms_body}",
                external_ref=sms_meta.get("message_id") or "",
                delivery_status=sms_meta.get("status") or "Sent",
                cost_info=sms_meta.get("cost") or "",
            ))
        else:
            db.add(InteractionLog(
                invoice_id=inv.id,
                direction="SYSTEM",
                channel="SMS",
                summary=f"Failed Stage {stage} SMS",
                content=sms_err or "Africa's Talking SMS failed",
                external_ref=sms_meta.get("message_id") or "",
                delivery_status=sms_meta.get("status") or "Failed",
            ))

    # 5. Stage 4 Escalation -> notify owner on ALL enabled channels
    if stage == 4:
        inv.status = "NEEDS_HUMAN"
        inv.ai_notes = "Final Stage 4 reminder sent. Consider calling the client directly."
        channels.notify_owner(
            f"Final Notice Sent: {inv.invoice_number} ({inv.customer_name})",
            f"Final Stage 4 reminder was sent for {inv.currency} {inv.amount_due:,.2f} "
            f"({inv.days_overdue} days overdue).\n\nConsider calling {inv.customer_name} directly.",
            owner_email=settings.owner_email,
            business_name=settings.business_name,
            settings=settings,
            action_url=admin_url,
        )

    return True, None


def handle_client_action(
    db: Session,
    inv: Invoice,
    action: str,
    note: str = "",
    promised_date_str: str = "",
    channel: str = "WEB_ACTION",
    actor: str = "",
) -> tuple[bool, str]:
    """
    Unified handler for 1-tap web action links (/act/<token>) and Telegram inline buttons.
    Updates invoice status, logs full consent/audit record, and alerts owner on all channels.
    """
    settings = get_settings_for_workspace(db, inv.workspace_id)
    if not settings:
        return False, "Workspace settings not found."

    if inv.status == "PAID":
        return True, f"Invoice {inv.invoice_number} is already marked as Paid — thank you!"

    clean_note = (note or "").strip()[:800]
    admin_url = build_invoice_admin_url(inv)
    who = actor or inv.customer_name

    if action == "already_paid":
        _clear_pending_draft(inv)
        inv.status = "NEEDS_HUMAN"
        inv.ai_notes = f"Client reported already paid via {channel}" + (f": {clean_note[:160]}" if clean_note else ".")
        db.add(InteractionLog(
            invoice_id=inv.id,
            direction="INBOUND",
            channel=channel,
            summary="Client clicked: I've Already Paid",
            content=f"Reported by {who}." + (f"\nReference/Note: {clean_note}" if clean_note else ""),
        ))
        db.commit()
        channels.notify_owner(
            f"Verify Payment: {inv.invoice_number} ({inv.customer_name})",
            f"{inv.customer_name} marked {inv.invoice_number} ({inv.currency} {inv.amount_due:,.2f}) "
            f"as ALREADY PAID via {channel}.\n"
            + (f"Reference/Note: {clean_note}\n\n" if clean_note else "\n")
            + "Please verify your bank/M-Pesa statement and click Mark Paid.",
            owner_email=settings.owner_email,
            business_name=settings.business_name,
            settings=settings,
            action_url=admin_url,
        )
        return True, "Thank you! Reminders are paused while the team confirms your payment."

    if action == "promise":
        try:
            promised_date = date.fromisoformat((promised_date_str or "").strip())
        except ValueError:
            promised_date = date.today() + timedelta(days=3)
        if promised_date < date.today():
            return False, "Please pick today or a future date."
        max_date = date.today() + timedelta(days=90)
        if promised_date > max_date:
            promised_date = max_date

        _clear_pending_draft(inv)
        inv.status = "PROMISED"
        inv.snoozed_until = datetime.combine(promised_date, datetime.min.time())
        inv.ai_notes = f"Client promised payment on {promised_date.isoformat()} via {channel}."
        db.add(InteractionLog(
            invoice_id=inv.id,
            direction="INBOUND",
            channel=channel,
            summary=f"Client promised payment on {promised_date.isoformat()}",
            content=f"Confirmed by {who}." + (f"\nNote: {clean_note}" if clean_note else ""),
        ))
        db.commit()
        channels.notify_owner(
            f"Payment Date Confirmed: {inv.invoice_number}",
            f"{inv.customer_name} confirmed they will pay {inv.currency} {inv.amount_due:,.2f} "
            f"on {promised_date.isoformat()} (via {channel}). Reminders are paused until then.",
            owner_email=settings.owner_email,
            business_name=settings.business_name,
            settings=settings,
            action_url=admin_url,
        )
        return True, f"Confirmed — thank you! Reminders are paused until {promised_date.isoformat()}."

    if action == "dispute":
        _clear_pending_draft(inv)
        inv.status = "NEEDS_HUMAN"
        inv.ai_notes = f"Client flagged an issue via {channel}" + (f": {clean_note[:160]}" if clean_note else ".")
        db.add(InteractionLog(
            invoice_id=inv.id,
            direction="INBOUND",
            channel=channel,
            summary="Client reported an issue / dispute",
            content=f"Flagged by {who}." + (f"\nDetails: {clean_note}" if clean_note else ""),
        ))
        db.commit()
        channels.notify_owner(
            f"Issue Flagged: {inv.invoice_number} ({inv.customer_name})",
            f"{inv.customer_name} flagged an issue on {inv.invoice_number} "
            f"({inv.currency} {inv.amount_due:,.2f}) via {channel}. Automated chasing is PAUSED.\n\n"
            + (f"Details: {clean_note}" if clean_note else "No extra note provided."),
            owner_email=settings.owner_email,
            business_name=settings.business_name,
            settings=settings,
            action_url=admin_url,
        )
        return True, "Got it — reminders are paused and a team member will follow up with you shortly."

    if action == "opt_out":
        _clear_pending_draft(inv)
        inv.reminders_opted_out = True
        inv.sms_opt_in = False
        inv.whatsapp_opt_in = False
        inv.telegram_opt_in = False
        inv.opted_out_at = datetime.utcnow()
        if inv.status in ("OPEN", "PROMISED"):
            inv.status = "PAUSED"
        inv.ai_notes = f"Client opted out of automated reminders on {date.today().isoformat()} ({channel})."
        db.add(InteractionLog(
            invoice_id=inv.id,
            direction="INBOUND",
            channel=channel,
            summary="Client opted out of reminders",
            content=f"Opt-out recorded for {who} across Email, SMS, WhatsApp, and Telegram."
            + (f"\nReason: {clean_note}" if clean_note else ""),
        ))
        db.commit()
        channels.notify_owner(
            f"Opt-Out Recorded: {inv.invoice_number} ({inv.customer_name})",
            f"{inv.customer_name} opted out of automated reminders for {inv.invoice_number} "
            f"via {channel}. All channels are paused; reach out personally if needed.",
            owner_email=settings.owner_email,
            business_name=settings.business_name,
            settings=settings,
            action_url=admin_url,
        )
        return True, "You've been unsubscribed from automated reminders for this invoice."

    return False, "Unknown action."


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
        return False, f"Failed to send reminder: {err}"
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
        action_url=build_action_url(inv),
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
        external_ref=msg_id or "",
        delivery_status="Sent",
    ))
    db.commit()
    return True, f"Manual email sent to {inv.customer_email}."


def _match_reply_to_invoice(
    db: Session,
    rep: dict,
    workspace_id: int | None,
    is_simulated: bool,
) -> Invoice | None:
    base_q = db.query(Invoice).filter(Invoice.status != "PAID")
    if workspace_id is not None:
        base_q = base_q.filter(Invoice.workspace_id == workspace_id)

    # 1. Direct invoice_id match (used by Telegram / webhook handlers)
    if rep.get("invoice_id"):
        inv = base_q.filter(Invoice.id == int(rep["invoice_id"])).first()
        if inv:
            return inv

    # 2. Exact Message-ID thread match
    if rep.get("matched_message_id"):
        inv = base_q.filter(Invoice.last_message_id == rep["matched_message_id"]).first()
        if inv:
            return inv

    inv_num = (rep.get("invoice_number") or "").strip()
    sender = (rep.get("sender_email") or "").strip().lower()
    if not inv_num:
        return None

    # 3. Exact invoice number + exact client email match
    if sender:
        inv = base_q.filter(
            Invoice.invoice_number == inv_num,
            Invoice.customer_email.ilike(sender),
        ).first()
        if inv:
            return inv

    # 4. Simulated replies are scoped to the owner's workspace
    if is_simulated and workspace_id is not None:
        return base_q.filter(Invoice.invoice_number == inv_num).first()

    # 5. Safe fallback for colleague replies or bounces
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

            src_channel = (rep.get("channel") or "EMAIL").upper()
            admin_url = build_invoice_admin_url(inv)

            if rep.get("is_bounce"):
                _clear_pending_draft(inv)
                inv.status = "NEEDS_HUMAN"
                inv.ai_notes = f"Email bounced for {inv.customer_email}. Please verify client's email address."
                db.add(InteractionLog(
                    invoice_id=inv.id,
                    direction="INBOUND",
                    channel=src_channel,
                    summary="Email bounce detected",
                    content=rep.get("body", "")[:500],
                ))
                channels.notify_owner(
                    f"Email Bounced: {inv.invoice_number} ({inv.customer_name})",
                    f"Delivery to {inv.customer_email} bounced. Update the email address on the invoice page.",
                    owner_email=settings.owner_email,
                    business_name=settings.business_name,
                    settings=settings,
                    action_url=admin_url,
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
                channel=src_channel,
                summary=f"Reply classified ({src_channel}): {intent}",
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
                    tg_reply_chat = (rep.get("reply_telegram_chat_id") or "").strip()
                    if src_channel == "TELEGRAM" and tg_reply_chat and channels.is_telegram_configured():
                        tg_ok, tg_mid, _ = channels.send_telegram(tg_reply_chat, auto_reply)
                        if tg_ok:
                            db.add(InteractionLog(
                                invoice_id=inv.id,
                                direction="OUTBOUND",
                                channel="TELEGRAM",
                                summary="Auto-acknowledged payment promise",
                                content=auto_reply,
                                external_ref=tg_mid or "",
                                delivery_status="Sent",
                            ))
                    else:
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
                                external_ref=msg_id or "",
                                delivery_status="Sent",
                            ))

            elif intent == "ALREADY_PAID":
                _clear_pending_draft(inv)
                inv.status = "NEEDS_HUMAN"
                inv.ai_notes = f"Client claims already paid: {summary}"
                channels.notify_owner(
                    f"Verify Payment: {inv.invoice_number} ({inv.customer_name})",
                    f"{inv.customer_name} replied via {src_channel} claiming invoice {inv.invoice_number} "
                    f"({inv.currency} {inv.amount_due:,.2f}) is already paid.\n\n"
                    f"Summary: {summary}\n\nCheck your bank/M-Pesa statement and mark PAID in the dashboard.",
                    owner_email=settings.owner_email,
                    business_name=settings.business_name,
                    settings=settings,
                    action_url=admin_url,
                )

            else:
                _clear_pending_draft(inv)
                inv.status = "NEEDS_HUMAN"
                inv.ai_notes = f"Escalated ({intent}): {summary}"
                channels.notify_owner(
                    f"Human Needed ({intent}): {inv.invoice_number} ({inv.customer_name})",
                    f"Automated chasing is PAUSED (reply via {src_channel}).\n\nSummary: {summary}\n\nMessage:\n{rep['body'][:800]}",
                    owner_email=settings.owner_email,
                    business_name=settings.business_name,
                    settings=settings,
                    action_url=admin_url,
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
                if inv.reminders_opted_out:
                    continue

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
                            settings=settings,
                            action_url=build_invoice_admin_url(inv),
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