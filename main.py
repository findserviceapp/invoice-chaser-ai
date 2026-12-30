import asyncio
import os
import secrets
import threading
from datetime import date, datetime, timedelta
from urllib.parse import quote
from fastapi import BackgroundTasks, FastAPI, Depends, Request, UploadFile, File, HTTPException, Form
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from database import (
    init_db, get_db, get_settings_for_workspace,
    BusinessSettings, User, AuthToken, Invoice, InteractionLog,
)
import auth
import channels
import integrations
import agent_engine

_is_prod = bool((os.getenv("RENDER") or "").strip() or (os.getenv("APP_ENV") or "").lower() == "production")

app = FastAPI(
    title="Invoice Chaser AI",
    docs_url=None if _is_prod else "/docs",
    redoc_url=None if _is_prod else "/redoc",
    openapi_url=None if _is_prod else "/openapi.json",
)
templates = Jinja2Templates(directory="templates")

_cycle_lock = threading.Lock()
_autopilot_task: asyncio.Task | None = None


# --- PRODUCTION SECURITY MIDDLEWARE (CSRF + SECURITY HEADERS) ---
@app.middleware("http")
async def security_middleware(request: Request, call_next):
    # Block cross-site forged POST requests (CSRF protection)
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        if not auth.is_same_origin_request(request):
            return PlainTextResponse("Blocked cross-site request (CSRF protection).", status_code=403)

    response = await call_next(request)

    # Hardened browser security headers
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if auth.is_https_request(request):
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

    # Prevent browser/shared-computer caching of private dashboard pages
    content_type = (response.headers.get("content-type") or "").lower()
    if "text/html" in content_type:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"

    return response


def _cron_secret() -> str:
    return (os.getenv("CRON_SECRET") or "").strip()


def _verify_cron_auth(request: Request, secret: str) -> bool:
    expected = _cron_secret()
    if not expected:
        return False
    auth_hdr = (request.headers.get("authorization") or "").strip()
    bearer = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
    hdr_secret = (request.headers.get("x-cron-secret") or "").strip()
    provided = secret or bearer or hdr_secret
    return bool(provided and secrets.compare_digest(provided, expected))


def _autopilot_interval_minutes() -> int:
    raw = (os.getenv("AUTO_CYCLE_INTERVAL_MINUTES") or "15").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 15


def _stage1_days(settings: BusinessSettings) -> int:
    return max(0, settings.stage1_days if settings.stage1_days is not None else 1)


def _base_url(request: Request) -> str:
    explicit = (os.getenv("APP_BASE_URL") or "").strip().rstrip("/")
    if explicit:
        return explicit
    url = str(request.base_url).rstrip("/")
    if auth.is_https_request(request) and url.startswith("http://"):
        url = "https://" + url[len("http://"):]
    return url


def _redirect(path: str, msg: str = "", msg_type: str = "success") -> RedirectResponse:
    if msg:
        sep = "&" if "?" in path else "?"
        path = f"{path}{sep}msg={quote(msg)}&msg_type={quote(msg_type)}"
    return RedirectResponse(url=path, status_code=303)


def _set_login_cookie(resp: RedirectResponse, request: Request, user: User) -> RedirectResponse:
    resp.set_cookie(
        key=auth.COOKIE_NAME,
        value=auth.create_session_token(user.id, user.workspace_id, user.password_hash),
        max_age=auth.SESSION_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=auth.is_https_request(request),
        path="/",
    )
    return resp


def _get_current_context(request: Request, db: Session) -> tuple[User | None, BusinessSettings | None]:
    sess = auth.get_session_from_request(request)
    if not sess:
        return None, None
    user_id, ws_id, pwd_fp = sess
    user = db.query(User).filter(User.id == user_id, User.workspace_id == ws_id).first()
    if not user or not auth.verify_session_fingerprint(user.password_hash, pwd_fp):
        return None, None
    ws = get_settings_for_workspace(db, ws_id)
    if not ws:
        return None, None
    return user, ws


def _unauth_redirect(db: Session) -> RedirectResponse:
    if db.query(User).count() == 0:
        return RedirectResponse(url="/signup", status_code=303)
    return RedirectResponse(url="/login", status_code=303)


def _default_wa_text(inv: Invoice, business_name: str) -> str:
    if inv.last_whatsapp_draft:
        return inv.last_whatsapp_draft
    pay_part = f" Pay here: {inv.payment_link}" if inv.payment_link else ""
    return (
        f"Hi {inv.customer_name}, quick check-in from {business_name} on invoice "
        f"{inv.invoice_number} ({inv.currency} {inv.amount_due:,.2f}).{pay_part}"
    )


def _run_cycle_locked(
    db: Session,
    workspace_id: int | None,
    ignore_weekend: bool = False,
    check_replies: bool = True,
) -> dict:
    with _cycle_lock:
        return agent_engine.run_chasing_cycle(
            db,
            workspace_id=workspace_id,
            ignore_weekend=ignore_weekend,
            check_replies=check_replies,
        )


def _run_cycle_in_background(
    workspace_id: int | None,
    ignore_weekend: bool = False,
    check_replies: bool = True,
) -> None:
    gen = get_db()
    db = next(gen)
    try:
        _run_cycle_locked(db, workspace_id=workspace_id, ignore_weekend=ignore_weekend, check_replies=check_replies)
    except Exception as exc:
        print(f"[Autopilot] Background cycle error: {exc}")
    finally:
        try:
            next(gen)
        except StopIteration:
            pass
        gen.close()


async def _autopilot_loop() -> None:
    interval_min = _autopilot_interval_minutes()
    if interval_min <= 0:
        return
    await asyncio.sleep(30)
    while True:
        try:
            await asyncio.to_thread(_run_cycle_in_background, None, False, True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[Autopilot] Loop error: {exc}")
        await asyncio.sleep(interval_min * 60)


def _next_action_label(inv: Invoice, settings: BusinessSettings) -> str:
    if inv.status == "PAID":
        return "Stopped automatically"
    if inv.status == "PAUSED":
        return "Paused until you resume"
    if inv.status == "NEEDS_HUMAN":
        return "Paused — waiting for your reply"
    if inv.status == "PROMISED":
        return f"Auto-resumes after {inv.snoozed_date}" if inv.snoozed_date else "Paused on client promise"
    if inv.has_pending_draft:
        return "Draft ready for your approval"

    due = inv.due_date
    if isinstance(due, datetime):
        due = due.date()
    if not due:
        return "Autopilot monitoring"

    stage = inv.escalation_stage or 0
    if stage >= 4:
        return "All 4 reminders completed"

    s1 = _stage1_days(settings)
    s2 = max(s1 + 1, settings.stage2_days if settings.stage2_days is not None else 7)
    s3 = max(s2 + 1, settings.stage3_days if settings.stage3_days is not None else 14)
    s4 = max(s3 + 1, settings.stage4_days if settings.stage4_days is not None else 21)
    min_gap = max(1, settings.min_gap_days if settings.min_gap_days is not None else 4)

    stage_days_map = {0: s1, 1: s2, 2: s3, 3: s4}
    target_date = due + timedelta(days=stage_days_map[stage])

    if inv.last_contacted_at:
        min_gap_date = (inv.last_contacted_at + timedelta(days=min_gap)).date()
        if min_gap_date > target_date:
            target_date = min_gap_date

    ordinal = {0: "1st", 1: "2nd", 2: "3rd", 3: "4th"}[stage]
    if target_date > date.today():
        return f"{ordinal} reminder auto-starts {target_date.strftime('%b %d')}"
    return f"{ordinal} reminder queued on Autopilot"


def _issue_auth_email(request: Request, db: Session, user: User, purpose: str) -> tuple[bool, str]:
    raw_token, token_hash = auth.generate_one_time_token()
    db.add(AuthToken(
        user_id=user.id,
        token_hash=token_hash,
        purpose=purpose,
        expires_at=datetime.utcnow() + timedelta(minutes=15),
    ))
    db.commit()

    base = _base_url(request)
    if purpose == "magic_login":
        link = f"{base}/auth/magic?token={raw_token}"
        subject = "Your 1-Click Sign-In Link — Invoice Chaser AI"
        body = (
            f"Hi {user.full_name},\n\n"
            f"Click the button below to sign straight into your Invoice Chaser AI dashboard "
            f"(no password needed). This link expires in 15 minutes and can only be used once.\n\n"
            f"Direct link: {link}\n\n"
            f"If you didn't request this, you can safely ignore this email."
        )
        cta_label = "Sign In to Dashboard"
    else:
        link = f"{base}/reset-password?token={raw_token}"
        subject = "Reset Your Password — Invoice Chaser AI"
        body = (
            f"Hi {user.full_name},\n\n"
            f"Click the button below to choose a new password for your Invoice Chaser AI account. "
            f"This link expires in 15 minutes.\n\n"
            f"Direct link: {link}\n\n"
            f"If you didn't request a password reset, you can safely ignore this email."
        )
        cta_label = "Reset My Password"

    ok, _, err = channels.send_email(
        to_email=user.email,
        subject=subject,
        body=body,
        business_name="Invoice Chaser AI",
        payment_link=link,
        cta_label=cta_label,
        footer_note="Security notice: this is a one-time link valid for 15 minutes.",
    )
    return ok, err or ""


@app.on_event("startup")
async def on_startup():
    global _autopilot_task
    init_db()
    if _autopilot_interval_minutes() > 0:
        _autopilot_task = asyncio.create_task(_autopilot_loop())


@app.on_event("shutdown")
async def on_shutdown():
    global _autopilot_task
    if _autopilot_task and not _autopilot_task.done():
        _autopilot_task.cancel()
        try:
            await _autopilot_task
        except asyncio.CancelledError:
            pass


@app.get("/health")
def health_check():
    return {
        "status": "ok",
        "email_provider": channels.email_provider_name(),
        "dry_run": channels.is_dry_run(),
        "autopilot_interval_minutes": _autopilot_interval_minutes(),
    }


# --- SELF-SERVE AUTH & ONBOARDING ---
@app.get("/signup", response_class=HTMLResponse)
def signup_page(request: Request, db: Session = Depends(get_db)):
    user, _ = _get_current_context(request, db)
    if user:
        return RedirectResponse(url="/", status_code=303)
    return templates.TemplateResponse("signup.html", {
        "request": request,
        "error": "",
        "is_first_account": db.query(User).count() == 0,
        "default_currency": "USD",
    })


@app.post("/signup")
def signup_submit(
    request: Request,
    full_name: str = Form(...),
    business_name: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    default_currency: str = Form("USD"),
    db: Session = Depends(get_db),
):
    ip = auth.get_client_ip(request)
    allowed, retry = auth.check_rate_limit(f"signup:{ip}", limit=5, window_seconds=3600)
    chosen_ccy = (default_currency.strip() or "USD").upper()[:5]

    if not allowed:
        return templates.TemplateResponse("signup.html", {
            "request": request,
            "error": f"Too many sign-up attempts. Please try again in {max(1, retry // 60)} minute(s).",
            "is_first_account": False,
            "default_currency": chosen_ccy,
        }, status_code=429)

    clean_email = email.strip().lower()
    pw_ok, pw_err = auth.validate_password_strength(password)
    if "@" not in clean_email or not pw_ok:
        return templates.TemplateResponse("signup.html", {
            "request": request,
            "error": pw_err if not pw_ok else "Please enter a valid email address.",
            "is_first_account": db.query(User).count() == 0,
            "default_currency": chosen_ccy,
        }, status_code=400)

    if db.query(User).filter(User.email == clean_email).first():
        return templates.TemplateResponse("signup.html", {
            "request": request,
            "error": "An account with this email already exists. Please sign in instead.",
            "is_first_account": False,
            "default_currency": chosen_ccy,
        }, status_code=400)

    existing_users = db.query(User).count()
    existing_ws = db.query(BusinessSettings).filter(BusinessSettings.id == 1).first()
    if existing_users == 0 and existing_ws:
        ws = existing_ws
        ws.business_name = business_name.strip() or ws.business_name
        ws.owner_email = clean_email
        ws.default_currency = chosen_ccy
    else:
        ws = BusinessSettings(
            business_name=business_name.strip() or "My Business",
            owner_email=clean_email,
            default_currency=chosen_ccy,
            default_payment_instructions="",
            email_signature_name=full_name.strip() or "Billing Team",
            tone_style="balanced",
            send_mode="review_first",
            stage1_days=1,
            stage2_days=7,
            stage3_days=14,
            stage4_days=21,
            min_gap_days=4,
            skip_weekends=True,
            show_demo_tools=False,
        )
        db.add(ws)
        db.flush()

    user = User(
        workspace_id=ws.id,
        full_name=full_name.strip() or "Owner",
        email=clean_email,
        password_hash=auth.hash_password(password),
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    resp = _redirect("/", f"Welcome, {user.full_name}! Add an overdue invoice and reminders start automatically.", "success")
    return _set_login_cookie(resp, request, user)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, msg: str = "", msg_type: str = "info", db: Session = Depends(get_db)):
    user, _ = _get_current_context(request, db)
    if user:
        return RedirectResponse(url="/", status_code=303)
    if db.query(User).count() == 0:
        return RedirectResponse(url="/signup", status_code=303)
    return templates.TemplateResponse("login.html", {
        "request": request,
        "error": "",
        "msg": msg,
        "msg_type": msg_type,
        "dry_run": channels.is_dry_run(),
    })


@app.post("/login")
def login_submit(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    ip = auth.get_client_ip(request)
    clean_email = email.strip().lower()

    ip_ok, retry = auth.check_rate_limit(f"login:ip:{ip}", limit=10, window_seconds=900)
    acct_ok, acct_retry = auth.check_rate_limit(f"login:email:{clean_email}", limit=8, window_seconds=900)
    if not ip_ok or not acct_ok:
        wait_min = max(1, max(retry, acct_retry) // 60)
        return templates.TemplateResponse("login.html", {
            "request": request,
            "error": f"Too many login attempts. Please wait {wait_min} minute(s) or use a 1-click sign-in link.",
            "msg": "",
            "msg_type": "info",
            "dry_run": channels.is_dry_run(),
        }, status_code=429)

    user = db.query(User).filter(User.email == clean_email).first()
    if not user:
        auth.verify_password_dummy(password)
        valid = False
    else:
        valid = auth.verify_password(password, user.password_hash)

    if not valid or not user:
        return templates.TemplateResponse("login.html", {
            "request": request,
            "error": "Incorrect email or password. Try again or use a 1-click sign-in link.",
            "msg": "",
            "msg_type": "info",
            "dry_run": channels.is_dry_run(),
        }, status_code=401)

    resp = RedirectResponse(url="/", status_code=303)
    return _set_login_cookie(resp, request, user)


@app.post("/magic-link")
def request_magic_link(request: Request, email: str = Form(...), db: Session = Depends(get_db)):
    ip = auth.get_client_ip(request)
    clean_email = email.strip().lower()
    ok_ip, _ = auth.check_rate_limit(f"magic:ip:{ip}", limit=5, window_seconds=900)
    ok_em, _ = auth.check_rate_limit(f"magic:email:{clean_email}", limit=3, window_seconds=900)
    if not ok_ip or not ok_em:
        return _redirect("/login", "Too many link requests. Please wait a few minutes before trying again.", "error")

    user = db.query(User).filter(User.email == clean_email).first()
    if user:
        _issue_auth_email(request, db, user, purpose="magic_login")
    note = (
        "Check your server log for the 1-click sign-in link (Practice Mode is on)."
        if channels.is_dry_run()
        else "If an account exists for that email, we've sent a 1-click sign-in link (valid for 15 minutes)."
    )
    return _redirect("/login", note, "success")


@app.get("/auth/magic")
def consume_magic_link(request: Request, token: str = "", db: Session = Depends(get_db)):
    t_hash = auth.hash_token(token)
    rec = (
        db.query(AuthToken)
        .filter(AuthToken.token_hash == t_hash, AuthToken.purpose == "magic_login", AuthToken.used_at.is_(None))
        .first()
    )
    if not rec or rec.expires_at < datetime.utcnow():
        return _redirect("/login", "That sign-in link has expired or was already used. Request a fresh one below.", "error")

    rec.used_at = datetime.utcnow()
    db.commit()
    user = db.query(User).filter(User.id == rec.user_id).first()
    if not user:
        return _redirect("/login", "Account not found.", "error")

    resp = _redirect("/", f"Signed in as {user.email}.", "success")
    return _set_login_cookie(resp, request, user)


@app.get("/forgot-password", response_class=HTMLResponse)
def forgot_password_page(request: Request):
    return templates.TemplateResponse("forgot_password.html", {
        "request": request,
        "dry_run": channels.is_dry_run(),
    })


@app.post("/forgot-password")
def forgot_password_submit(
    request: Request,
    email: str = Form(...),
    mode: str = Form("password_reset"),
    db: Session = Depends(get_db),
):
    ip = auth.get_client_ip(request)
    clean_email = email.strip().lower()
    ok_ip, _ = auth.check_rate_limit(f"forgot:ip:{ip}", limit=5, window_seconds=900)
    ok_em, _ = auth.check_rate_limit(f"forgot:email:{clean_email}", limit=3, window_seconds=900)
    if not ok_ip or not ok_em:
        return _redirect("/login", "Too many reset requests. Please wait a few minutes.", "error")

    user = db.query(User).filter(User.email == clean_email).first()
    purpose = "magic_login" if mode == "magic_login" else "password_reset"
    if user:
        _issue_auth_email(request, db, user, purpose=purpose)

    action_text = "1-click sign-in link" if purpose == "magic_login" else "password reset link"
    note = (
        f"Check your server log for the {action_text} (Practice Mode is on)."
        if channels.is_dry_run()
        else f"If an account exists for {clean_email}, we sent a {action_text} valid for 15 minutes."
    )
    return _redirect("/login", note, "success")


@app.get("/reset-password", response_class=HTMLResponse)
def reset_password_page(request: Request, token: str = "", db: Session = Depends(get_db)):
    t_hash = auth.hash_token(token)
    rec = (
        db.query(AuthToken)
        .filter(AuthToken.token_hash == t_hash, AuthToken.purpose == "password_reset", AuthToken.used_at.is_(None))
        .first()
    )
    if not rec or rec.expires_at < datetime.utcnow():
        return _redirect("/login", "That reset link has expired or was already used. Request a new one.", "error")
    return templates.TemplateResponse("reset_password.html", {"request": request, "token": token, "error": ""})


@app.post("/reset-password")
def reset_password_submit(
    request: Request,
    token: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    db: Session = Depends(get_db),
):
    ip = auth.get_client_ip(request)
    allowed, _ = auth.check_rate_limit(f"reset:ip:{ip}", limit=10, window_seconds=900)
    if not allowed:
        return _redirect("/login", "Too many attempts. Please try again later.", "error")

    pw_ok, pw_err = auth.validate_password_strength(new_password)
    if not pw_ok or new_password != confirm_password:
        return templates.TemplateResponse("reset_password.html", {
            "request": request,
            "token": token,
            "error": pw_err if not pw_ok else "Passwords must match.",
        }, status_code=400)

    t_hash = auth.hash_token(token)
    rec = (
        db.query(AuthToken)
        .filter(AuthToken.token_hash == t_hash, AuthToken.purpose == "password_reset", AuthToken.used_at.is_(None))
        .first()
    )
    if not rec or rec.expires_at < datetime.utcnow():
        return _redirect("/login", "Reset link expired. Please request a fresh one.", "error")

    user = db.query(User).filter(User.id == rec.user_id).first()
    if not user:
        return _redirect("/login", "Account not found.", "error")

    user.password_hash = auth.hash_password(new_password)
    rec.used_at = datetime.utcnow()
    db.commit()

    resp = _redirect("/", "Your password has been updated and all other devices have been signed out.", "success")
    return _set_login_cookie(resp, request, user)


@app.post("/logout")
def logout():
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie(auth.COOKIE_NAME, path="/")
    return resp


# --- DASHBOARD ---
@app.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    tab: str = "all",
    q: str = "",
    msg: str = "",
    msg_type: str = "success",
    db: Session = Depends(get_db),
):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)

    all_invoices = (
        db.query(Invoice)
        .filter(Invoice.workspace_id == settings.id)
        .order_by(Invoice.due_date.asc())
        .all()
    )

    overdue_invs = [i for i in all_invoices if i.status in ("OPEN", "PROMISED", "NEEDS_HUMAN") and i.days_overdue > 0]
    promised_invs = [i for i in all_invoices if i.status == "PROMISED"]
    paid_invs = [i for i in all_invoices if i.status == "PAID"]
    human_invs = [i for i in all_invoices if i.status == "NEEDS_HUMAN"]
    review_invs = [i for i in all_invoices if i.has_pending_draft]
    chasing_invs = [i for i in all_invoices if i.status == "OPEN"]
    paused_invs = [i for i in all_invoices if i.status == "PAUSED"]

    has_demo_invoices = any(i.source == "DEMO" or i.invoice_number in ("INV-1001", "INV-1002", "INV-1003") for i in all_invoices)

    counts = {
        "all": len(all_invoices),
        "review": len(review_invs),
        "human": len(human_invs),
        "chasing": len(chasing_invs),
        "promised": len(promised_invs),
        "paid": len(paid_invs),
        "paused": len(paused_invs),
    }

    tab_map = {
        "review": review_invs,
        "human": human_invs,
        "chasing": chasing_invs,
        "promised": promised_invs,
        "paid": paid_invs,
        "paused": paused_invs,
    }
    filtered = tab_map.get(tab, all_invoices)

    query = q.strip().lower()
    if query:
        filtered = [
            i for i in filtered
            if query in (i.invoice_number or "").lower()
            or query in (i.customer_name or "").lower()
            or query in (i.customer_email or "").lower()
        ]

    wa_links = {
        inv.id: channels.build_whatsapp_me_link(inv.customer_phone, _default_wa_text(inv, settings.business_name))
        for inv in all_invoices
    }
    pending_wa_links = {
        inv.id: channels.build_whatsapp_me_link(inv.customer_phone, inv.pending_whatsapp_body or "")
        for inv in review_invs
    }
    next_actions = {
        inv.id: _next_action_label(inv, settings)
        for inv in all_invoices
    }

    step_payment_ready = bool(
        (settings.default_payment_instructions or "").strip()
        or any((i.payment_link or "").strip() or (i.payment_instructions or "").strip() for i in all_invoices)
    )
    step_has_invoice = len(all_invoices) > 0
    step_has_sent = any((i.escalation_stage or 0) > 0 for i in all_invoices)
    completed_steps = int(step_payment_ready) + int(step_has_invoice) + int(step_has_sent)
    show_onboarding = completed_steps < 3

    warnings = []
    if not channels.is_email_configured() and not channels.is_dry_run():
        warnings.append("Live email provider is not configured. Add BREVO_API_KEY and BREVO_SENDER_EMAIL in Render Environment.")
    if not settings.owner_email:
        warnings.append("Add your alert email in Settings so you get notified immediately when a client disputes an invoice.")

    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "user": user,
        "settings": settings,
        "invoices": filtered,
        "review_invoices": review_invs,
        "wa_links": wa_links,
        "pending_wa_links": pending_wa_links,
        "next_actions": next_actions,
        "counts": counts,
        "active_tab": tab,
        "search_q": q,
        "total_overdue_str": agent_engine.format_currency_totals(
            agent_engine.group_totals_by_currency(overdue_invs), settings.default_currency
        ),
        "total_promised_str": agent_engine.format_currency_totals(
            agent_engine.group_totals_by_currency(promised_invs), settings.default_currency
        ),
        "total_recovered_str": agent_engine.format_currency_totals(
            agent_engine.group_totals_by_currency(paid_invs), settings.default_currency
        ),
        "needs_human_count": len(human_invs),
        "has_demo_invoices": has_demo_invoices,
        "dry_run": channels.is_dry_run(),
        "autopilot_minutes": _autopilot_interval_minutes(),
        "wa_api_enabled": channels.is_whatsapp_api_configured(),
        "stripe_enabled": bool((os.getenv("STRIPE_API_KEY") or "").strip()),
        "warnings": warnings,
        "show_onboarding": show_onboarding,
        "completed_steps": completed_steps,
        "step_payment_ready": step_payment_ready,
        "step_has_invoice": step_has_invoice,
        "step_has_sent": step_has_sent,
        "msg": msg,
        "msg_type": msg_type,
        "today_iso": date.today().isoformat(),
    })


# --- SETTINGS & PASSWORD MANAGEMENT ---
@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, msg: str = "", msg_type: str = "success", db: Session = Depends(get_db)):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)
    return templates.TemplateResponse("settings.html", {
        "request": request,
        "user": user,
        "settings": settings,
        "dry_run": channels.is_dry_run(),
        "autopilot_minutes": _autopilot_interval_minutes(),
        "email_configured": channels.is_email_configured(),
        "email_provider": channels.email_provider_name(),
        "wa_api_enabled": channels.is_whatsapp_api_configured(),
        "stripe_enabled": bool((os.getenv("STRIPE_API_KEY") or "").strip()),
        "msg": msg,
        "msg_type": msg_type,
    })


@app.post("/settings")
def save_settings(
    request: Request,
    business_name: str = Form(...),
    owner_email: str = Form(""),
    default_currency: str = Form("USD"),
    default_payment_instructions: str = Form(""),
    email_signature_name: str = Form("Billing Team"),
    email_signature_phone: str = Form(""),
    tone_style: str = Form("balanced"),
    send_mode: str = Form("review_first"),
    stage1_days: int = Form(1),
    stage2_days: int = Form(7),
    stage3_days: int = Form(14),
    stage4_days: int = Form(21),
    min_gap_days: int = Form(4),
    skip_weekends: bool = Form(False),
    show_demo_tools: bool = Form(False),
    db: Session = Depends(get_db),
):
    user, s = _get_current_context(request, db)
    if not user or not s:
        return _unauth_redirect(db)

    s.business_name = business_name.strip() or "My Business"
    s.owner_email = owner_email.strip()
    s.default_currency = (default_currency.strip() or "USD").upper()[:5]
    s.default_payment_instructions = default_payment_instructions.strip()
    s.email_signature_name = email_signature_name.strip() or "Billing Team"
    s.email_signature_phone = email_signature_phone.strip()
    s.tone_style = tone_style if tone_style in ("gentle", "balanced", "firm") else "balanced"
    s.send_mode = send_mode if send_mode in ("review_first", "auto_send") else "review_first"
    s.stage1_days = max(0, stage1_days)
    s.stage2_days = max(s.stage1_days + 1, stage2_days)
    s.stage3_days = max(s.stage2_days + 1, stage3_days)
    s.stage4_days = max(s.stage3_days + 1, stage4_days)
    s.min_gap_days = max(1, min_gap_days)
    s.skip_weekends = bool(skip_weekends)
    s.show_demo_tools = bool(show_demo_tools)
    db.commit()
    return _redirect("/settings", "Your business settings have been saved.", "success")


@app.post("/settings/password")
def change_password(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    db: Session = Depends(get_db),
):
    user, _ = _get_current_context(request, db)
    if not user:
        return _unauth_redirect(db)

    if not auth.verify_password(current_password, user.password_hash):
        return _redirect("/settings", "Current password is incorrect.", "error")

    pw_ok, pw_err = auth.validate_password_strength(new_password)
    if not pw_ok or new_password != confirm_password:
        return _redirect("/settings", pw_err if not pw_ok else "New passwords must match.", "error")

    user.password_hash = auth.hash_password(new_password)
    db.commit()
    resp = _redirect("/settings", "Password updated. All other logged-in devices have been signed out.", "success")
    return _set_login_cookie(resp, request, user)


# --- INVOICE CRUD & DETAIL (STRICTLY WORKSPACE-SCOPED) ---
@app.post("/invoices/approve-all-drafts")
def approve_all_drafts(request: Request, db: Session = Depends(get_db)):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)

    all_invs = db.query(Invoice).filter(Invoice.workspace_id == settings.id).all()
    pending = [i for i in all_invs if i.has_pending_draft]
    if not pending:
        return _redirect("/", "No pending drafts to send.", "info")

    sent = 0
    failed = 0
    for inv in pending:
        ok, _ = agent_engine.approve_and_send_draft(
            db,
            settings.id,
            inv.id,
            inv.pending_subject or "",
            inv.pending_email_body or "",
            inv.pending_whatsapp_body or "",
        )
        if ok:
            sent += 1
        else:
            failed += 1

    if failed:
        return _redirect("/?tab=review", f"Sent {sent} reminder(s), but {failed} failed. Check your email settings.", "error")
    return _redirect("/", f"All {sent} polite reminder(s) approved and sent!", "success")


@app.post("/invoices/create")
def create_invoice(
    request: Request,
    invoice_number: str = Form(...),
    customer_name: str = Form(...),
    customer_email: str = Form(...),
    customer_phone: str = Form(""),
    amount_due: str = Form(...),
    currency: str = Form("USD"),
    due_date: str = Form(...),
    payment_link: str = Form(""),
    payment_instructions: str = Form(""),
    client_notes: str = Form(""),
    start_immediately: bool = Form(False),
    db: Session = Depends(get_db),
):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)

    inv_num = invoice_number.strip()
    if not inv_num or "@" not in customer_email:
        return _redirect("/", "Please enter a valid invoice number and client email.", "error")
    if db.query(Invoice).filter(Invoice.workspace_id == settings.id, Invoice.invoice_number == inv_num).first():
        return _redirect("/", f"Invoice {inv_num} already exists in your workspace.", "error")

    try:
        amt = integrations.parse_amount(amount_due)
        due_dt = integrations.parse_date_flexible(due_date)
    except ValueError as exc:
        return _redirect("/", f"Invalid input: {exc}", "error")

    if amt <= 0:
        return _redirect("/", "Amount due must be greater than zero.", "error")

    inv = Invoice(
        workspace_id=settings.id,
        external_id=f"W{settings.id}-MANUAL-{inv_num}",
        source="MANUAL",
        invoice_number=inv_num,
        customer_name=customer_name.strip(),
        customer_email=customer_email.strip(),
        customer_phone=customer_phone.strip(),
        amount_due=amt,
        currency=(currency.strip() or settings.default_currency or "USD").upper()[:5],
        due_date=due_dt,
        payment_link=payment_link.strip(),
        payment_instructions=payment_instructions.strip(),
        client_notes=client_notes.strip(),
        status="OPEN",
    )
    db.add(inv)
    db.commit()
    db.refresh(inv)

    stage1 = _stage1_days(settings)
    if start_immediately and inv.days_overdue >= stage1:
        res = _run_cycle_locked(db, workspace_id=settings.id, ignore_weekend=True, check_replies=False)
        if res.get("drafts_queued", 0) > 0:
            return _redirect(
                "/?tab=review",
                f"Invoice {inv_num} added — your 1st polite reminder is already drafted below! Review and click Approve & Send.",
                "success",
            )
        if res.get("reminders_sent", 0) > 0:
            return _redirect(
                "/",
                f"Invoice {inv_num} added — 1st polite reminder sent immediately!",
                "success",
            )
        if res.get("errors", 0) > 0:
            return _redirect(
                "/",
                f"Invoice {inv_num} added, but email delivery failed. Check your Brevo API key & verified sender in Render.",
                "error",
            )

    due_only = due_dt.date() if isinstance(due_dt, datetime) else due_dt
    start_on = due_only + timedelta(days=stage1)
    if start_on > date.today():
        return _redirect(
            "/",
            f"Invoice {inv_num} added! Autopilot is on — reminders will start automatically on {start_on.strftime('%b %d, %Y')}.",
            "success",
        )
    return _redirect("/", f"Invoice {inv_num} added and queued on Autopilot.", "success")


@app.get("/invoices/{invoice_id}", response_class=HTMLResponse)
def invoice_detail(
    request: Request,
    invoice_id: int,
    msg: str = "",
    msg_type: str = "success",
    db: Session = Depends(get_db),
):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)

    inv = db.query(Invoice).filter(Invoice.id == invoice_id, Invoice.workspace_id == settings.id).first()
    if not inv:
        return _redirect("/", "Invoice not found.", "error")

    wa_link = channels.build_whatsapp_me_link(
        inv.customer_phone, _default_wa_text(inv, settings.business_name)
    )
    return templates.TemplateResponse("invoice_detail.html", {
        "request": request,
        "user": user,
        "settings": settings,
        "inv": inv,
        "wa_link": wa_link,
        "default_subject": f"Update regarding Invoice [{inv.invoice_number}] - {settings.business_name}",
        "dry_run": channels.is_dry_run(),
        "msg": msg,
        "msg_type": msg_type,
    })


@app.post("/invoices/{invoice_id}/update")
def update_invoice(
    request: Request,
    invoice_id: int,
    customer_name: str = Form(...),
    customer_email: str = Form(...),
    customer_phone: str = Form(""),
    amount_due: str = Form(...),
    currency: str = Form("USD"),
    due_date: str = Form(...),
    payment_link: str = Form(""),
    payment_instructions: str = Form(""),
    client_notes: str = Form(""),
    db: Session = Depends(get_db),
):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)

    inv = db.query(Invoice).filter(Invoice.id == invoice_id, Invoice.workspace_id == settings.id).first()
    if not inv:
        return _redirect("/", "Invoice not found.", "error")

    try:
        inv.amount_due = integrations.parse_amount(amount_due)
        inv.due_date = integrations.parse_date_flexible(due_date)
    except ValueError as exc:
        return _redirect(f"/invoices/{invoice_id}", f"Invalid value: {exc}", "error")

    inv.customer_name = customer_name.strip()
    inv.customer_email = customer_email.strip()
    inv.customer_phone = customer_phone.strip()
    inv.currency = (currency.strip() or "USD").upper()[:5]
    inv.payment_link = payment_link.strip()
    inv.payment_instructions = payment_instructions.strip()
    inv.client_notes = client_notes.strip()
    db.commit()
    db.refresh(inv)

    if (
        inv.status == "OPEN"
        and (inv.escalation_stage or 0) == 0
        and not inv.has_pending_draft
        and inv.days_overdue >= _stage1_days(settings)
    ):
        res = _run_cycle_locked(db, workspace_id=settings.id, ignore_weekend=True, check_replies=False)
        if res.get("drafts_queued", 0) > 0:
            return _redirect(f"/invoices/{invoice_id}", "Saved! Because this invoice is overdue, your 1st reminder draft is now ready above.", "success")
        if res.get("reminders_sent", 0) > 0:
            return _redirect(f"/invoices/{invoice_id}", "Saved! Because this invoice is overdue, the 1st polite reminder was sent automatically.", "success")

    return _redirect(f"/invoices/{invoice_id}", "Invoice details saved.", "success")


@app.post("/invoices/{invoice_id}/status")
def update_invoice_status(
    request: Request,
    invoice_id: int,
    new_status: str = Form(...),
    db: Session = Depends(get_db),
):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)

    inv = db.query(Invoice).filter(Invoice.id == invoice_id, Invoice.workspace_id == settings.id).first()
    if not inv:
        return _redirect("/", "Invoice not found.", "error")

    if new_status not in ("OPEN", "PAUSED", "PAID", "NEEDS_HUMAN"):
        return _redirect("/", "Invalid status.", "error")

    inv.status = new_status
    if new_status == "PAID":
        inv.paid_at = datetime.utcnow()
        inv.pending_email_body = None
        inv.pending_subject = None
        inv.pending_whatsapp_body = None
        inv.pending_stage = None
    elif new_status == "OPEN":
        inv.ai_notes = "" if "Escalated" in (inv.ai_notes or "") or "bounced" in (inv.ai_notes or "").lower() else inv.ai_notes

    db.add(InteractionLog(
        invoice_id=inv.id,
        direction="SYSTEM",
        channel="INTERNAL",
        summary=f"Owner changed status to {new_status}",
        content="Manual status update from dashboard.",
    ))
    db.commit()

    referer = request.headers.get("referer") or "/"
    target = f"/invoices/{invoice_id}" if f"/invoices/{invoice_id}" in referer else "/"
    friendly = {
        "PAID": f"{inv.invoice_number} marked as Paid — all reminders stopped.",
        "PAUSED": f"{inv.invoice_number} paused — no reminders will go out until you resume.",
        "OPEN": f"{inv.invoice_number} is now active on Autopilot.",
    }.get(new_status, f"{inv.invoice_number} updated.")
    return _redirect(target, friendly, "success")


@app.post("/invoices/{invoice_id}/delete")
def delete_invoice(request: Request, invoice_id: int, db: Session = Depends(get_db)):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)

    inv = db.query(Invoice).filter(Invoice.id == invoice_id, Invoice.workspace_id == settings.id).first()
    if inv:
        num = inv.invoice_number
        db.delete(inv)
        db.commit()
        return _redirect("/", f"Deleted invoice {num}.", "info")
    return _redirect("/", "Invoice not found.", "error")


@app.post("/invoices/{invoice_id}/approve-draft")
def approve_draft(
    request: Request,
    invoice_id: int,
    subject: str = Form(...),
    email_body: str = Form(...),
    whatsapp_body: str = Form(""),
    db: Session = Depends(get_db),
):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)
    ok, message = agent_engine.approve_and_send_draft(db, settings.id, invoice_id, subject, email_body, whatsapp_body)
    return _redirect("/?tab=review" if not ok else "/", message, "success" if ok else "error")


@app.post("/invoices/{invoice_id}/discard-draft")
def discard_draft(request: Request, invoice_id: int, db: Session = Depends(get_db)):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)
    ok, message = agent_engine.discard_draft(db, settings.id, invoice_id)
    return _redirect("/", message, "info" if ok else "error")


@app.post("/invoices/{invoice_id}/send-custom")
def send_custom(
    request: Request,
    invoice_id: int,
    subject: str = Form(...),
    body: str = Form(...),
    db: Session = Depends(get_db),
):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)
    ok, message = agent_engine.send_manual_message(db, settings.id, invoice_id, subject, body)
    return _redirect(f"/invoices/{invoice_id}", message, "success" if ok else "error")


# --- IMPORTS / EXPORTS / SYNC / AGENT ---
@app.get("/api/sample-csv")
def download_sample_csv(request: Request, db: Session = Depends(get_db)):
    user, _ = _get_current_context(request, db)
    if not user:
        return _unauth_redirect(db)
    return Response(
        content=integrations.SAMPLE_CSV,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="invoice-chaser-template.csv"'},
    )


@app.get("/api/export-csv")
def export_csv(request: Request, db: Session = Depends(get_db)):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)
    invoices = (
        db.query(Invoice)
        .filter(Invoice.workspace_id == settings.id)
        .order_by(Invoice.due_date.asc())
        .all()
    )
    csv_data = integrations.export_invoices_csv(invoices)
    filename = f"invoice-recovery-report-{date.today().isoformat()}.csv"
    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/upload-csv")
async def upload_csv(
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    update_existing: bool = Form(True),
    start_immediately: bool = Form(False),
    db: Session = Depends(get_db),
):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)

    raw = await file.read()
    if len(raw) > 5 * 1024 * 1024:
        return _redirect("/", "CSV file is too large (max 5 MB).", "error")

    res = integrations.import_csv_invoices(
        db, raw, workspace_id=settings.id, default_currency=settings.default_currency, update_existing=update_existing
    )
    summary = f"CSV imported: {res['added']} added, {res['updated']} updated, {res['marked_paid']} marked paid, {res['skipped']} skipped."

    touched = res["added"] + res["updated"]
    target_path = "/"
    if start_immediately and touched > 0:
        if touched <= 5:
            cycle = _run_cycle_locked(db, workspace_id=settings.id, ignore_weekend=True, check_replies=False)
            if cycle.get("drafts_queued", 0) > 0:
                summary += f" {cycle['drafts_queued']} reminder draft(s) are already ready below for your approval!"
                target_path = "/?tab=review"
            elif cycle.get("reminders_sent", 0) > 0:
                summary += f" {cycle['reminders_sent']} polite reminder(s) sent immediately!"
            elif cycle.get("errors", 0) > 0:
                summary += f" ({cycle['errors']} email send error(s) — check Brevo settings.)"
        else:
            background_tasks.add_task(_run_cycle_in_background, settings.id, True, False)
            summary += " Autopilot is preparing reminders for overdue invoices in the background right now (refresh in a few seconds)."

    if res["errors"]:
        summary += " Issues: " + " | ".join(res["errors"][:3])
        return _redirect(target_path, summary, "error" if (touched == 0 and res["marked_paid"] == 0) else "info")
    return _redirect(target_path, summary, "success")


@app.post("/api/sync/stripe")
def trigger_stripe_sync(request: Request, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)

    res = integrations.sync_stripe_invoices(db, workspace_id=settings.id, default_currency=settings.default_currency)
    if res["status"] == "skipped":
        return _redirect("/", "Stripe is not connected yet. Add STRIPE_API_KEY in server settings or import a CSV file.", "info")
    if res["status"] == "error":
        return _redirect("/", f"Stripe sync failed: {res.get('message')}", "error")

    summary = f"Stripe synced: {res['added']} added, {res['updated']} updated, {res['marked_paid']} marked paid."
    touched = res["added"] + res["updated"]
    target_path = "/"
    if touched > 0:
        if touched <= 5:
            cycle = _run_cycle_locked(db, workspace_id=settings.id, ignore_weekend=True, check_replies=False)
            if cycle.get("drafts_queued", 0) > 0:
                summary += f" {cycle['drafts_queued']} reminder draft(s) ready below!"
                target_path = "/?tab=review"
            elif cycle.get("reminders_sent", 0) > 0:
                summary += f" {cycle['reminders_sent']} reminder(s) sent automatically!"
        else:
            background_tasks.add_task(_run_cycle_in_background, settings.id, True, False)
            summary += " Autopilot is preparing reminders in the background right now."

    return _redirect(target_path, summary, "success")


@app.post("/api/run-agent")
def trigger_agent_from_ui(request: Request, db: Session = Depends(get_db)):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)

    res = _run_cycle_locked(db, workspace_id=settings.id, ignore_weekend=True, check_replies=True)
    if res["drafts_queued"] > 0:
        msg = f"Checked! {res['drafts_queued']} polite reminder draft(s) are ready below for your approval ({res['replies_handled']} replies read)."
        return _redirect("/?tab=review", msg, "success")

    parts = [
        f"{res['replies_handled']} reply(ies) checked",
        f"{res['reminders_sent']} reminder(s) sent",
    ]
    if res["escalated_to_owner"]:
        parts.append(f"{res['escalated_to_owner']} flagged for you")
    if res["errors"]:
        parts.append(f"{res['errors']} error(s)")
    if res["reminders_sent"] == 0 and res["replies_handled"] == 0 and not res["errors"]:
        return _redirect("/", "All caught up! Autopilot is watching your invoices and inbox automatically.", "info")
    return _redirect("/", "Done: " + ", ".join(parts) + ".", "error" if res["errors"] else "success")


@app.post("/api/send-digest")
def send_digest_now(request: Request, db: Session = Depends(get_db)):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)
    ok, message = agent_engine.send_weekly_digest(db, settings.id)
    return _redirect("/settings", message, "success" if ok else "error")


# --- CRON ENDPOINTS (RUNS ACROSS ALL CUSTOMER WORKSPACES) ---
@app.get("/api/cron/run")
def trigger_agent_cron(request: Request, secret: str = "", db: Session = Depends(get_db)):
    if not _verify_cron_auth(request, secret):
        raise HTTPException(status_code=401, detail="Invalid cron secret")

    first_ws = db.query(BusinessSettings).order_by(BusinessSettings.id.asc()).first()
    stripe_res = integrations.sync_stripe_invoices(db, first_ws.id, first_ws.default_currency) if first_ws else {"status": "skipped"}
    chase_res = _run_cycle_locked(db, workspace_id=None, ignore_weekend=False, check_replies=True)
    return {"stripe_sync": stripe_res, "chasing_cycle": chase_res}


@app.get("/api/cron/digest")
def trigger_digest_cron(request: Request, secret: str = "", db: Session = Depends(get_db)):
    if not _verify_cron_auth(request, secret):
        raise HTTPException(status_code=401, detail="Invalid cron secret")
    results = []
    for ws in db.query(BusinessSettings).all():
        ok, msg = agent_engine.send_weekly_digest(db, ws.id)
        results.append({"workspace": ws.business_name, "ok": ok, "message": msg})
    return {"digests": results}


# --- OPTIONAL DEMO / TEST TOOLS ---
@app.post("/api/seed-demo")
def seed_demo_invoices(request: Request, db: Session = Depends(get_db)):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)
    demos = [
        ("INV-1001", "Sarah Jenkins (Apex Retail)", "sarah@example.com", "15550101001", 1850.00, 3),
        ("INV-1002", "Marcus Vance (Vance Logistics)", "marcus@example.com", "15550102002", 4200.00, 12),
        ("INV-1003", "Elena Rostova (Bright Media)", "elena@example.com", "", 950.00, 22),
    ]
    added = 0
    for num, name, email_addr, phone, amt, days_ago in demos:
        if not db.query(Invoice).filter(Invoice.workspace_id == settings.id, Invoice.invoice_number == num).first():
            db.add(Invoice(
                workspace_id=settings.id,
                external_id=f"W{settings.id}-DEMO-{num}",
                source="DEMO",
                invoice_number=num,
                customer_name=name,
                customer_email=email_addr,
                customer_phone=phone,
                amount_due=amt,
                currency=settings.default_currency or "USD",
                due_date=date.today() - timedelta(days=days_ago),
                payment_link=f"https://pay.stripe.com/demo/{num.lower()}",
                status="OPEN",
            ))
            added += 1
    db.commit()

    if added > 0:
        cycle = _run_cycle_locked(db, workspace_id=settings.id, ignore_weekend=True, check_replies=False)
        if cycle.get("drafts_queued", 0) > 0:
            return _redirect(
                "/?tab=review",
                f"Loaded {added} sample invoice(s) and automatically drafted {cycle['drafts_queued']} polite reminder(s) below!",
                "success",
            )
        if cycle.get("reminders_sent", 0) > 0:
            return _redirect(
                "/",
                f"Loaded {added} sample invoice(s) and sent {cycle['reminders_sent']} reminder(s) automatically!",
                "success",
            )
    return _redirect("/", f"Loaded {added} sample invoice(s).", "info")


@app.post("/api/clear-demo")
def clear_demo_invoices(request: Request, db: Session = Depends(get_db)):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)
    demos = (
        db.query(Invoice)
        .filter(Invoice.workspace_id == settings.id, Invoice.invoice_number.in_(["INV-1001", "INV-1002", "INV-1003"]))
        .all()
    )
    count = len(demos)
    for d in demos:
        db.delete(d)
    db.commit()
    return _redirect("/", f"Cleared {count} sample invoice(s).", "info")


@app.post("/api/simulate-reply")
def simulate_client_reply(
    request: Request,
    invoice_number: str = Form(...),
    reply_text: str = Form(...),
    db: Session = Depends(get_db),
):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)
    handled = agent_engine.process_incoming_replies(
        db,
        workspace_id=settings.id,
        simulated_replies=[{
            "invoice_number": invoice_number.strip(),
            "sender_email": "client@example.com",
            "subject": f"Re: Invoice [{invoice_number.strip()}]",
            "body": reply_text,
            "is_bounce": False,
        }],
    )
    return _redirect("/", f"Simulated client reply processed ({handled} invoice updated).", "info")