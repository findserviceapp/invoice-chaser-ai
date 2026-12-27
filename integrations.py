import os
import csv
import io
from datetime import datetime, date
import stripe
from sqlalchemy.orm import Session
from database import Invoice, InteractionLog

stripe.api_key = os.getenv("STRIPE_API_KEY", "")


def sync_stripe_invoices(db: Session) -> dict:
    """Pulls open & paid invoices from Stripe and syncs local state."""
    if not stripe.api_key:
        return {"status": "skipped", "message": "STRIPE_API_KEY not configured"}

    added, updated, marked_paid = 0, 0, 0

    # 1. Fetch open invoices
    open_invoices = stripe.Invoice.list(status="open", limit=100)
    for inv in open_invoices.auto_paging_iter():
        due_ts = inv.due_date or inv.created
        due_dt = datetime.utcfromtimestamp(due_ts).date()
        amount = (inv.amount_remaining or 0) / 100.0
        currency = (inv.currency or "usd").upper()

        existing = db.query(Invoice).filter(Invoice.external_id == inv.id).first()
        if existing:
            existing.amount_due = amount
            existing.payment_link = inv.hosted_invoice_url
            updated += 1
        else:
            new_inv = Invoice(
                external_id=inv.id,
                source="STRIPE",
                invoice_number=inv.number or inv.id[-8:].upper(),
                customer_name=inv.customer_name or "Valued Client",
                customer_email=inv.customer_email or "",
                customer_phone=inv.customer_phone or "",
                amount_due=amount,
                currency=currency,
                due_date=due_dt,
                payment_link=inv.hosted_invoice_url or "",
                status="OPEN",
            )
            if new_inv.customer_email:
                db.add(new_inv)
                added += 1

    # 2. Check if any tracked Stripe invoices are now paid
    tracked_open = (
        db.query(Invoice)
        .filter(Invoice.source == "STRIPE", Invoice.status.notin_(["PAID", "PAUSED"]))
        .all()
    )
    for local_inv in tracked_open:
        remote = stripe.Invoice.retrieve(local_inv.external_id)
        if remote.status == "paid":
            local_inv.status = "PAID"
            local_inv.paid_at = datetime.utcnow()
            db.add(InteractionLog(
                invoice_id=local_inv.id,
                direction="SYSTEM",
                channel="INTERNAL",
                summary="Paid via Stripe",
                content="Stripe confirmed full payment. Chasing stopped automatically.",
            ))
            marked_paid += 1

    db.commit()
    return {"status": "ok", "added": added, "updated": updated, "marked_paid": marked_paid}


def import_csv_invoices(db: Session, csv_text: str) -> dict:
    """
    Universal importer for QuickBooks, Xero, Wave, or Google Sheets exports.
    Expected CSV headers:
    invoice_number,customer_name,customer_email,customer_phone,amount_due,currency,due_date,payment_link
    """
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    added, skipped = 0, 0

    for row in reader:
        inv_num = (row.get("invoice_number") or "").strip()
        email_addr = (row.get("customer_email") or "").strip()
        if not inv_num or not email_addr:
            skipped += 1
            continue

        ext_id = f"CSV-{inv_num}"
        if db.query(Invoice).filter(Invoice.external_id == ext_id).first():
            skipped += 1
            continue

        due_dt = date.fromisoformat(row["due_date"].strip())
        inv = Invoice(
            external_id=ext_id,
            source="CSV",
            invoice_number=inv_num,
            customer_name=(row.get("customer_name") or "Client").strip(),
            customer_email=email_addr,
            customer_phone=(row.get("customer_phone") or "").strip(),
            amount_due=float(row["amount_due"]),
            currency=(row.get("currency") or "USD").strip().upper(),
            due_date=due_dt,
            payment_link=(row.get("payment_link") or "").strip(),
            status="OPEN",
        )
        db.add(inv)
        added += 1

    db.commit()
    return {"status": "ok", "added": added, "skipped": skipped}