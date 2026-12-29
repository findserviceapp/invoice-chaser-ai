import os
import re
import csv
import io
from datetime import datetime, date
import stripe
from sqlalchemy.orm import Session
from database import Invoice, InteractionLog

SAMPLE_CSV = (
    "invoice_number,customer_name,customer_email,customer_phone,amount_due,currency,due_date,payment_link,payment_instructions,client_notes\n"
    "INV-2001,Acme Retail Ltd,accounts@acmeretail.example,254712345678,1250.00,USD,2026-12-10,https://pay.stripe.com/example/2001,,Long-term client - keep extra friendly\n"
    "INV-2002,Savannah Logistics,billing@savannah.example,254798765432,45000.00,KES,2026-12-18,,M-Pesa Paybill 123456 Acc INV-2002,Send to accounts department\n"
)

HEADER_ALIASES = {
    "invoice_number": {
        "invoicenumber", "invoice", "invoiceno", "invno", "inv", "docnumber",
        "number", "ref", "reference", "invoiceid", "docno",
    },
    "customer_name": {
        "customername", "customer", "client", "clientname", "contactname",
        "contact", "company", "name", "billto", "accountname",
    },
    "customer_email": {
        "customeremail", "email", "clientemail", "contactemail",
        "emailaddress", "billingemail", "customeremailaddress",
    },
    "customer_phone": {
        "customerphone", "phone", "mobile", "whatsapp", "tel",
        "telephone", "phonenumber", "cell",
    },
    "amount_due": {
        "amountdue", "amount", "balance", "balancedue", "total", "totaldue",
        "remaining", "openbalance", "amountremaining", "owing", "unpaidamount",
    },
    "currency": {"currency", "curr", "currencycode", "ccy"},
    "due_date": {"duedate", "due", "paymentdue", "maturitydate", "date_due"},
    "payment_link": {
        "paymentlink", "paylink", "link", "url", "invoiceurl",
        "stripeurl", "paymenturl", "hostedinvoiceurl",
    },
    "payment_instructions": {
        "paymentinstructions", "bankdetails", "instructions", "paydetails", "mpesa",
    },
    "client_notes": {"clientnotes", "notes", "note", "memo", "comment", "comments"},
}


def _normalize_header(h: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (h or "").lower())


def _map_headers(raw_headers: list[str]) -> dict[str, str]:
    mapping = {}
    normalized = {_normalize_header(h): h for h in raw_headers if h}
    for canonical, aliases in HEADER_ALIASES.items():
        for norm_h, orig_h in normalized.items():
            if norm_h == _normalize_header(canonical) or norm_h in aliases:
                mapping[canonical] = orig_h
                break
    return mapping


def parse_amount(raw: str) -> float:
    text = (raw or "").strip()
    if not text:
        raise ValueError("Missing amount")
    negative = text.startswith("(") and text.endswith(")")
    cleaned = re.sub(r"[^\d.,\-]", "", text)
    if not cleaned:
        raise ValueError(f"Invalid amount '{raw}'")

    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        after_comma = cleaned.split(",")[-1]
        if len(after_comma) in (1, 2):
            cleaned = cleaned.replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")

    val = float(cleaned)
    return -abs(val) if negative else val


def parse_date_flexible(raw: str) -> date:
    text = (raw or "").strip()
    if not text:
        raise ValueError("Missing due date")
    if "T" in text:
        text = text.split("T", 1)[0]
    if re.match(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}\s+", text):
        text = text.split(" ", 1)[0]

    formats = [
        "%Y-%m-%d", "%Y/%m/%d",
        "%d/%m/%Y", "%m/%d/%Y",
        "%d-%m-%Y", "%d.%m.%Y",
        "%d %b %Y", "%d %B %Y",
        "%b %d, %Y", "%B %d, %Y",
        "%b %d %Y", "%B %d %Y",
    ]
    for fmt in formats:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unrecognized date '{raw}' (use YYYY-MM-DD or DD/MM/YYYY)")


def _decode_csv_bytes(raw_bytes: bytes) -> str:
    try:
        return raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw_bytes.decode("latin-1", errors="ignore")


def import_csv_invoices(
    db: Session,
    raw_bytes: bytes,
    workspace_id: int,
    default_currency: str = "USD",
    update_existing: bool = True,
) -> dict:
    csv_text = _decode_csv_bytes(raw_bytes).strip()
    if not csv_text:
        return {"added": 0, "updated": 0, "marked_paid": 0, "skipped": 0, "errors": ["CSV file is empty."]}

    sample = csv_text[:2048]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel

    reader = csv.DictReader(io.StringIO(csv_text), dialect=dialect)
    if not reader.fieldnames:
        return {"added": 0, "updated": 0, "marked_paid": 0, "skipped": 0, "errors": ["Could not detect CSV column headers."]}

    col_map = _map_headers(reader.fieldnames)
    missing_req = [k for k in ("invoice_number", "customer_email", "amount_due", "due_date") if k not in col_map]
    if missing_req:
        return {
            "added": 0,
            "updated": 0,
            "marked_paid": 0,
            "skipped": 0,
            "errors": [f"Missing required column(s): {', '.join(missing_req)}. Download the Sample CSV template to match headers."],
        }

    def val(row: dict, key: str) -> str:
        header = col_map.get(key)
        return (row.get(header) or "").strip() if header else ""

    added = updated = marked_paid = skipped = 0
    errors = []

    for row_idx, row in enumerate(reader, start=2):
        inv_num = val(row, "invoice_number")
        email_addr = val(row, "customer_email")
        if not inv_num and not email_addr:
            continue
        if not inv_num or not email_addr or "@" not in email_addr:
            errors.append(f"Row {row_idx}: missing/invalid invoice number or email.")
            skipped += 1
            continue

        try:
            amount = parse_amount(val(row, "amount_due"))
            due_dt = parse_date_flexible(val(row, "due_date"))
        except ValueError as exc:
            errors.append(f"Row {row_idx} ({inv_num}): {exc}")
            skipped += 1
            continue

        currency = (val(row, "currency") or default_currency or "USD").upper()[:5]
        name = val(row, "customer_name") or email_addr.split("@")[0].replace(".", " ").title()
        phone = val(row, "customer_phone")
        link = val(row, "payment_link")
        pay_instr = val(row, "payment_instructions")
        notes = val(row, "client_notes")

        existing = (
            db.query(Invoice)
            .filter(Invoice.workspace_id == workspace_id, Invoice.invoice_number == inv_num)
            .first()
        )
        if existing:
            if not update_existing:
                skipped += 1
                continue
            if amount <= 0 and existing.status != "PAID":
                existing.status = "PAID"
                existing.amount_due = 0.0
                existing.paid_at = datetime.utcnow()
                existing.pending_email_body = None
                existing.pending_subject = None
                existing.pending_whatsapp_body = None
                existing.pending_stage = None
                db.add(InteractionLog(
                    invoice_id=existing.id,
                    direction="SYSTEM",
                    channel="INTERNAL",
                    summary="Marked PAID via CSV sync",
                    content="Updated CSV showed 0.00 balance due. Chasing stopped automatically.",
                ))
                marked_paid += 1
            else:
                existing.amount_due = amount
                existing.customer_name = name
                existing.customer_email = email_addr
                existing.due_date = due_dt
                existing.currency = currency
                if phone:
                    existing.customer_phone = phone
                if link:
                    existing.payment_link = link
                if pay_instr:
                    existing.payment_instructions = pay_instr
                if notes:
                    existing.client_notes = notes
                updated += 1
            continue

        if amount <= 0:
            skipped += 1
            continue

        db.add(Invoice(
            workspace_id=workspace_id,
            external_id=f"W{workspace_id}-CSV-{inv_num}",
            source="CSV",
            invoice_number=inv_num,
            customer_name=name,
            customer_email=email_addr,
            customer_phone=phone,
            amount_due=amount,
            currency=currency,
            due_date=due_dt,
            payment_link=link,
            payment_instructions=pay_instr,
            client_notes=notes,
            status="OPEN",
        ))
        added += 1

    db.commit()
    return {
        "added": added,
        "updated": updated,
        "marked_paid": marked_paid,
        "skipped": skipped,
        "errors": errors[:10],
    }


def sync_stripe_invoices(db: Session, workspace_id: int, default_currency: str = "USD") -> dict:
    api_key = (os.getenv("STRIPE_API_KEY") or "").strip()
    if not api_key:
        return {"status": "skipped", "message": "STRIPE_API_KEY not configured", "added": 0, "updated": 0, "marked_paid": 0}

    stripe.api_key = api_key
    added = updated = marked_paid = 0

    try:
        open_invoices = stripe.Invoice.list(status="open", limit=100)
        for inv in open_invoices.auto_paging_iter():
            due_ts = inv.due_date or inv.created
            due_dt = datetime.utcfromtimestamp(due_ts).date()
            amount = (inv.amount_remaining or 0) / 100.0
            currency = (inv.currency or default_currency or "usd").upper()
            ext_id = f"W{workspace_id}-STRIPE-{inv.id}"

            existing = (
                db.query(Invoice)
                .filter(Invoice.workspace_id == workspace_id, Invoice.external_id.in_([ext_id, inv.id]))
                .first()
            )
            if existing:
                existing.amount_due = amount
                existing.payment_link = inv.hosted_invoice_url or existing.payment_link
                updated += 1
            elif inv.customer_email:
                db.add(Invoice(
                    workspace_id=workspace_id,
                    external_id=ext_id,
                    source="STRIPE",
                    invoice_number=inv.number or inv.id[-8:].upper(),
                    customer_name=inv.customer_name or "Valued Client",
                    customer_email=inv.customer_email,
                    customer_phone=inv.customer_phone or "",
                    amount_due=amount,
                    currency=currency,
                    due_date=due_dt,
                    payment_link=inv.hosted_invoice_url or "",
                    status="OPEN",
                ))
                added += 1

        tracked_open = (
            db.query(Invoice)
            .filter(Invoice.workspace_id == workspace_id, Invoice.source == "STRIPE", Invoice.status.notin_(["PAID"]))
            .all()
        )
        prefix = f"W{workspace_id}-STRIPE-"
        for local_inv in tracked_open:
            raw_stripe_id = local_inv.external_id[len(prefix):] if local_inv.external_id.startswith(prefix) else local_inv.external_id
            remote = stripe.Invoice.retrieve(raw_stripe_id)
            if remote.status == "paid":
                local_inv.status = "PAID"
                local_inv.paid_at = datetime.utcnow()
                local_inv.pending_email_body = None
                local_inv.pending_subject = None
                local_inv.pending_whatsapp_body = None
                local_inv.pending_stage = None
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
    except Exception as exc:
        db.rollback()
        print(f"[STRIPE ERROR] {exc}")
        return {"status": "error", "message": str(exc), "added": 0, "updated": 0, "marked_paid": 0}


def _csv_safe(value) -> str:
    text = str(value if value is not None else "")
    if text and text[0] in ("=", "+", "-", "@"):
        return f"'{text}"
    return text


def export_invoices_csv(invoices: list[Invoice]) -> str:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "invoice_number", "source", "customer_name", "customer_email", "customer_phone",
        "currency", "amount_due", "due_date", "days_overdue", "status", "escalation_stage",
        "promised_date", "broken_promises", "payment_link", "paid_at", "ai_notes",
    ])
    for inv in invoices:
        writer.writerow([
            _csv_safe(inv.invoice_number),
            _csv_safe(inv.source),
            _csv_safe(inv.customer_name),
            _csv_safe(inv.customer_email),
            _csv_safe(inv.customer_phone),
            _csv_safe(inv.currency),
            f"{inv.amount_due:.2f}",
            inv.due_date.isoformat() if inv.due_date else "",
            max(inv.days_overdue, 0) if inv.status != "PAID" else 0,
            _csv_safe(inv.status),
            inv.escalation_stage,
            inv.snoozed_date.isoformat() if inv.snoozed_date else "",
            inv.promised_count or 0,
            _csv_safe(inv.payment_link),
            inv.paid_at.strftime("%Y-%m-%d %H:%M") if inv.paid_at else "",
            _csv_safe(inv.ai_notes),
        ])
    return output.getvalue()