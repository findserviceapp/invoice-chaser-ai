import os
from datetime import date, datetime, timedelta
from fastapi import FastAPI, Depends, Request, UploadFile, File, HTTPException, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from database import init_db, get_db, Invoice, InteractionLog
import integrations
import agent_engine

app = FastAPI(title="Invoice Chaser AI Agent")
templates = Jinja2Templates(directory="templates")
CRON_SECRET = os.getenv("CRON_SECRET", "change-this-to-a-random-password-123")
DRY_RUN = os.getenv("DRY_RUN", "true").lower() == "true"


@app.on_event("startup")
def on_startup():
    init_db()


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, db: Session = Depends(get_db)):
    invoices = db.query(Invoice).order_by(Invoice.due_date.asc()).all()

    total_overdue = sum(i.amount_due for i in invoices if i.status in ("OPEN", "PROMISED", "NEEDS_HUMAN") and i.days_overdue > 0)
    total_promised = sum(i.amount_due for i in invoices if i.status == "PROMISED")
    total_recovered = sum(i.amount_due for i in invoices if i.status == "PAID")
    needs_human_count = sum(1 for i in invoices if i.status == "NEEDS_HUMAN")

    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "invoices": invoices,
        "total_overdue": total_overdue,
        "total_promised": total_promised,
        "total_recovered": total_recovered,
        "needs_human_count": needs_human_count,
        "dry_run": DRY_RUN,
        "business_name": os.getenv("BUSINESS_NAME", "Acme Studio"),
    })


@app.post("/api/seed-demo")
def seed_demo_invoices(db: Session = Depends(get_db)):
    """Adds 3 realistic overdue invoices for instant local testing."""
    demos = [
        ("DEMO-1001", "INV-1001", "Sarah Jenkins (Apex Retail)", "sarah@example.com", "15550101001", 1850.00, 3),
        ("DEMO-1002", "INV-1002", "Marcus Vance (Vance Logistics)", "marcus@example.com", "15550102002", 4200.00, 12),
        ("DEMO-1003", "INV-1003", "Elena Rostova (Bright Media)", "elena@example.com", "", 950.00, 22),
    ]
    for ext_id, num, name, email_addr, phone, amt, days_ago in demos:
        if not db.query(Invoice).filter(Invoice.external_id == ext_id).first():
            db.add(Invoice(
                external_id=ext_id,
                source="MANUAL",
                invoice_number=num,
                customer_name=name,
                customer_email=email_addr,
                customer_phone=phone,
                amount_due=amt,
                currency="USD",
                due_date=date.today() - timedelta(days=days_ago),
                payment_link=f"https://pay.stripe.com/demo/{num.lower()}",
                status="OPEN",
            ))
    db.commit()
    return RedirectResponse(url="/", status_code=303)


@app.post("/api/sync/stripe")
def trigger_stripe_sync(db: Session = Depends(get_db)):
    integrations.sync_stripe_invoices(db)
    return RedirectResponse(url="/", status_code=303)


@app.post("/api/upload-csv")
async def upload_csv(file: UploadFile = File(...), db: Session = Depends(get_db)):
    content = (await file.read()).decode("utf-8")
    integrations.import_csv_invoices(db, content)
    return RedirectResponse(url="/", status_code=303)


@app.post("/api/run-agent")
def trigger_agent_from_ui(db: Session = Depends(get_db)):
    agent_engine.run_chasing_cycle(db)
    return RedirectResponse(url="/", status_code=303)


@app.get("/api/cron/run")
def trigger_agent_cron(secret: str, db: Session = Depends(get_db)):
    """Secured endpoint pinged by cron-job.org every few hours."""
    if secret != CRON_SECRET:
        raise HTTPException(status_code=401, detail="Invalid cron secret")
    stripe_res = integrations.sync_stripe_invoices(db)
    chase_res = agent_engine.run_chasing_cycle(db)
    return {"stripe_sync": stripe_res, "chasing_cycle": chase_res}


@app.post("/api/invoices/{invoice_id}/status")
def update_invoice_status(invoice_id: int, new_status: str = Form(...), db: Session = Depends(get_db)):
    inv = db.query(Invoice).filter(Invoice.id == invoice_id).first()
    if not inv:
        raise HTTPException(status_code=404, detail="Invoice not found")
    inv.status = new_status
    if new_status == "PAID":
        inv.paid_at = datetime.utcnow()
    db.add(InteractionLog(
        invoice_id=inv.id,
        direction="SYSTEM",
        channel="INTERNAL",
        summary=f"Owner changed status to {new_status}",
        content="Manual status update from dashboard.",
    ))
    db.commit()
    return RedirectResponse(url="/", status_code=303)


@app.post("/api/simulate-reply")
def simulate_client_reply(
    invoice_number: str = Form(...),
    reply_text: str = Form(...),
    db: Session = Depends(get_db),
):
    """Test how the AI parses replies like 'Hey sorry, I will pay this Friday'."""
    agent_engine.process_incoming_replies(db, simulated_replies=[{
        "invoice_number": invoice_number.strip(),
        "sender_email": "client@example.com",
        "subject": f"Re: Invoice [{invoice_number.strip()}]",
        "body": reply_text,
    }])
    return RedirectResponse(url="/", status_code=303)