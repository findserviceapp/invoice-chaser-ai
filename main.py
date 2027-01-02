import asyncio
import html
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
    path = request.url.path or ""
    is_external_webhook = path.startswith("/webhooks/")

    # Block cross-site forged POST requests (CSRF protection) on browser routes
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and not is_external_webhook:
        if not auth.is_same_origin_request(request):
            return PlainTextResponse("Blocked cross-site request (CSRF protection).", status_code=403)

    response = await call_next(request)

    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if auth.is_https_request(request):
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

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
    explicit = channels.app_base_url()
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


def _action_url_for_request(request: Request, inv: Invoice) -> str:
    token = auth.create_action_token(inv.id, inv.workspace_id, inv.invoice_number)
    return f"{_base_url(request)}/act/{token}"


def _tg_client_link_for(inv: Invoice) -> str | None:
    if not channels.is_telegram_configured():
        return None
    token = auth.create_telegram_client_token(inv.id, inv.workspace_id)
    return channels.build_telegram_deeplink(f"c_{token}")


def _build_settings_context(
    request: Request,
    user: User,
    settings: BusinessSettings,
    msg: str = "",
    msg_type: str = "success",
    tg_owner_link: str = "",
) -> dict:
    base = _base_url(request)
    allow_env = settings.id == 1
    ws_slack = (settings.slack_webhook_url or "").strip()
    ws_teams = (settings.teams_webhook_url or "").strip()
    env_slack = (os.getenv("SLACK_WEBHOOK_URL") or "").strip() if allow_env else ""
    env_teams = (os.getenv("TEAMS_WEBHOOK_URL") or "").strip() if allow_env else ""

    return {
        "request": request,
        "user": user,
        "settings": settings,
        "dry_run": channels.is_dry_run(),
        "autopilot_minutes": _autopilot_interval_minutes(),
        "email_configured": channels.is_email_configured(),
        "email_provider": channels.email_provider_name(),
        "wa_api_enabled": channels.is_whatsapp_api_configured(),
        "wa_api_version": channels.whatsapp_api_version(),
        "sms_configured": channels.is_sms_configured(),
        "sms_provider": channels.sms_provider_status(),
        "sms_sandbox_blocked": channels.is_at_sandbox_username(),
        "at_dlr_url_preview": f"{base}/webhooks/africastalking/dlr?token=YOUR_AT_WEBHOOK_TOKEN",
        "at_webhook_token_set": bool(channels.at_webhook_token()),
        "tg_configured": channels.is_telegram_configured(),
        "tg_bot_username": channels.get_telegram_bot_username() if channels.is_telegram_configured() else "",
        "tg_webhook_url": f"{base}/webhooks/telegram",
        "tg_webhook_secret_set": bool(channels.telegram_webhook_secret()),
        "tg_owner_connected": bool((settings.telegram_owner_chat_id or "").strip()),
        "tg_owner_link": tg_owner_link,
        "slack_configured": channels.is_slack_configured(ws_slack, allow_env_fallback=allow_env),
        "slack_using_env": bool(not ws_slack and env_slack and channels.is_valid_slack_webhook(env_slack)),
        "teams_configured": channels.is_teams_configured(ws_teams, allow_env_fallback=allow_env),
        "teams_using_env": bool(not ws_teams and env_teams and channels.is_valid_teams_webhook(env_teams)),
        "app_base_url": channels.app_base_url(),
        "stripe_enabled": bool((os.getenv("STRIPE_API_KEY") or "").strip()),
        "msg": msg,
        "msg_type": msg_type,
    }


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
    if inv.reminders_opted_out:
        return "Client opted out"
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


def _render_action_page(
    inv: Invoice,
    settings: BusinessSettings,
    token: str,
    banner_msg: str = "",
    banner_type: str = "success",
    tg_link: str | None = None,
) -> HTMLResponse:
    safe_biz = html.escape(settings.business_name or "Billing Team")
    safe_inv_num = html.escape(inv.invoice_number or "")
    safe_name = html.escape(inv.customer_name or "there")
    safe_amount = html.escape(f"{inv.currency} {inv.amount_due:,.2f}")
    safe_due = html.escape(inv.due_date.isoformat() if inv.due_date else "")
    safe_token = html.escape(token, quote=True)
    default_promise = (date.today() + timedelta(days=3)).isoformat()
    min_promise = date.today().isoformat()
    max_promise = (date.today() + timedelta(days=90)).isoformat()

    banner_html = ""
    if banner_msg:
        cls = (
            "bg-rose-50 text-rose-800 border-rose-200"
            if banner_type == "error"
            else "bg-emerald-50 text-emerald-800 border-emerald-200"
        )
        banner_html = f'<div class="p-4 rounded-xl border text-sm font-medium {cls}">{html.escape(banner_msg)}</div>'

    pay_html = ""
    if inv.status != "PAID":
        pay_link = (inv.payment_link or "").strip()
        pay_inst = (inv.payment_instructions or settings.default_payment_instructions or "").strip()
        inner = ""
        if pay_link.startswith(("http://", "https://")):
            safe_pay_link = html.escape(pay_link, quote=True)
            inner += (
                f'<a href="{safe_pay_link}" target="_blank" rel="noopener" '
                f'class="block w-full text-center px-4 py-3 text-sm font-semibold bg-slate-900 text-white rounded-xl hover:bg-slate-800">'
                f'Pay {safe_amount} Now →</a>'
            )
        if pay_inst:
            safe_inst = html.escape(pay_inst).replace("\n", "<br>")
            inner += (
                f'<div class="p-3 rounded-lg bg-slate-50 border border-slate-200 text-xs text-slate-700 leading-relaxed">'
                f'<div class="font-semibold text-slate-900 mb-1">Payment Instructions</div>{safe_inst}</div>'
            )
        if inner:
            pay_html = f'<div class="space-y-3">{inner}</div>'

    tg_html = ""
    if tg_link and inv.status != "PAID" and not inv.reminders_opted_out:
        safe_tg = html.escape(tg_link, quote=True)
        tg_html = (
            f'<div class="p-4 rounded-xl bg-sky-50 border border-sky-200 text-xs text-sky-900 flex flex-wrap items-center justify-between gap-2">'
            f'<span>Prefer instant updates &amp; 1-tap buttons in Telegram?</span>'
            f'<a href="{safe_tg}" target="_blank" rel="noopener" '
            f'class="px-3 py-1.5 font-semibold bg-sky-600 text-white rounded-lg hover:bg-sky-700">Open Telegram</a>'
            f'</div>'
        )

    if inv.status == "PAID":
        body_html = (
            '<div class="p-5 rounded-xl bg-emerald-50 border border-emerald-200 text-center space-y-1">'
            '<div class="text-base font-bold text-emerald-900">Invoice Paid — Thank You!</div>'
            '<p class="text-xs text-emerald-700">All automated reminders for this invoice have stopped permanently.</p>'
            '</div>'
        )
    elif inv.reminders_opted_out:
        body_html = (
            '<div class="p-5 rounded-xl bg-slate-100 border border-slate-200 text-center space-y-1">'
            '<div class="text-base font-bold text-slate-900">Reminders Unsubscribed</div>'
            '<p class="text-xs text-slate-600">You will no longer receive automated reminders for this invoice. '
            'Please contact the billing team directly if you need help.</p>'
            '</div>'
        )
    else:
        body_html = f"""
        {pay_html}
        <div class="grid grid-cols-1 gap-3 pt-2">
          <form action="/act/{safe_token}" method="post" class="p-4 rounded-xl border border-emerald-200 bg-emerald-50/40 space-y-2.5">
            <input type="hidden" name="action" value="already_paid" />
            <div class="text-sm font-bold text-slate-900">I've Already Paid</div>
            <input name="note" maxlength="500" placeholder="Optional: M-Pesa code or bank transfer reference"
                   class="w-full px-3 py-2 text-xs bg-white border border-slate-300 rounded-lg" />
            <button class="w-full py-2 text-xs font-semibold bg-emerald-600 text-white rounded-lg hover:bg-emerald-700">
              Confirm Payment Sent
            </button>
          </form>

          <form action="/act/{safe_token}" method="post" class="p-4 rounded-xl border border-blue-200 bg-blue-50/40 space-y-2.5">
            <input type="hidden" name="action" value="promise" />
            <div class="text-sm font-bold text-slate-900">Schedule a Payment Date</div>
            <div class="grid grid-cols-1 sm:grid-cols-2 gap-2">
              <input name="promised_date" type="date" required value="{default_promise}" min="{min_promise}" max="{max_promise}"
                     class="w-full px-3 py-2 text-xs bg-white border border-slate-300 rounded-lg" />
              <input name="note" maxlength="500" placeholder="Optional note"
                     class="w-full px-3 py-2 text-xs bg-white border border-slate-300 rounded-lg" />
            </div>
            <button class="w-full py-2 text-xs font-semibold bg-blue-600 text-white rounded-lg hover:bg-blue-700">
              Pause Reminders Until This Date
            </button>
          </form>

          <form action="/act/{safe_token}" method="post" class="p-4 rounded-xl border border-amber-200 bg-amber-50/40 space-y-2.5">
            <input type="hidden" name="action" value="dispute" />
            <div class="text-sm font-bold text-slate-900">Report an Issue or Ask a Question</div>
            <textarea name="note" rows="2" maxlength="800" required placeholder="Tell us what needs checking (e.g., wrong amount, billing question)..."
                      class="w-full px-3 py-2 text-xs bg-white border border-slate-300 rounded-lg"></textarea>
            <button class="w-full py-2 text-xs font-semibold bg-amber-600 text-white rounded-lg hover:bg-amber-700">
              Send Note &amp; Pause Reminders
            </button>
          </form>

          <form action="/act/{safe_token}" method="post" class="pt-1 text-center"
                onsubmit="return confirm('Stop all automated reminders for invoice {safe_inv_num}?');">
            <input type="hidden" name="action" value="opt_out" />
            <button class="text-[11px] text-slate-500 underline hover:text-rose-600">
              Stop automated reminders for this invoice (Opt out)
            </button>
          </form>
        </div>
        {tg_html}
        """

    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="robots" content="noindex, nofollow" />
  <title>Invoice {safe_inv_num} — {safe_biz}</title>
  <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-slate-50 text-slate-900 min-h-screen py-8 px-4">
  <div class="max-w-lg mx-auto bg-white border border-slate-200 rounded-2xl shadow-sm overflow-hidden">
    <div class="bg-slate-900 text-white px-6 py-4">
      <div class="text-xs text-slate-300">{safe_biz}</div>
      <div class="text-lg font-bold mt-0.5">Invoice {safe_inv_num}</div>
    </div>
    <div class="p-6 space-y-4">
      {banner_html}
      <div class="flex items-center justify-between border-b border-slate-100 pb-4">
        <div>
          <div class="text-xs text-slate-500">Hi {safe_name}</div>
          <div class="text-xs text-slate-500 mt-0.5">Due Date: <span class="font-medium text-slate-800">{safe_due}</span></div>
        </div>
        <div class="text-right">
          <div class="text-[11px] text-slate-500 uppercase font-semibold">Amount Due</div>
          <div class="text-xl font-bold text-slate-900">{safe_amount}</div>
        </div>
      </div>
      {body_html}
    </div>
  </div>
</body>
</html>"""
    return HTMLResponse(content=page)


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
        "sms_provider": channels.sms_provider_status(),
        "telegram_configured": channels.is_telegram_configured(),
        "whatsapp_api_version": channels.whatsapp_api_version(),
        "dry_run": channels.is_dry_run(),
        "autopilot_interval_minutes": _autopilot_interval_minutes(),
    }


# --- 1-TAP SELF-SERVICE CLIENT ACTION PAGE (FREE FOREVER) ---
@app.get("/act/{token}", response_class=HTMLResponse)
def client_action_page(request: Request, token: str, db: Session = Depends(get_db)):
    ip = auth.get_client_ip(request)
    allowed, _ = auth.check_rate_limit(f"act_get:{ip}", limit=60, window_seconds=300)
    if not allowed:
        raise HTTPException(status_code=429, detail="Too many requests. Please try again shortly.")

    parsed = auth.parse_action_token(token)
    if not parsed:
        raise HTTPException(status_code=404, detail="This invoice link is invalid or has expired.")
    inv_id, ws_id, inv_fp = parsed
    inv = db.query(Invoice).filter(Invoice.id == inv_id, Invoice.workspace_id == ws_id).first()
    if not inv or not auth.verify_invoice_number_fp(inv.invoice_number, inv_fp):
        raise HTTPException(status_code=404, detail="Invoice not found.")
    settings = get_settings_for_workspace(db, ws_id)
    if not settings:
        raise HTTPException(status_code=404, detail="Workspace not found.")

    return _render_action_page(inv, settings, token, tg_link=_tg_client_link_for(inv))


@app.post("/act/{token}", response_class=HTMLResponse)
def client_action_submit(
    request: Request,
    token: str,
    action: str = Form(...),
    note: str = Form(""),
    promised_date: str = Form(""),
    db: Session = Depends(get_db),
):
    ip = auth.get_client_ip(request)
    allowed, _ = auth.check_rate_limit(f"act_post:{ip}", limit=20, window_seconds=600)
    if not allowed:
        raise HTTPException(status_code=429, detail="Too many submissions. Please try again shortly.")

    parsed = auth.parse_action_token(token)
    if not parsed:
        raise HTTPException(status_code=404, detail="This invoice link is invalid or has expired.")
    inv_id, ws_id, inv_fp = parsed
    inv = db.query(Invoice).filter(Invoice.id == inv_id, Invoice.workspace_id == ws_id).first()
    if not inv or not auth.verify_invoice_number_fp(inv.invoice_number, inv_fp):
        raise HTTPException(status_code=404, detail="Invoice not found.")
    settings = get_settings_for_workspace(db, ws_id)
    if not settings:
        raise HTTPException(status_code=404, detail="Workspace not found.")

    ok, msg = agent_engine.handle_client_action(
        db,
        inv,
        action=(action or "").strip(),
        note=note,
        promised_date_str=promised_date,
        channel="WEB_ACTION",
        actor=inv.customer_name,
    )
    db.refresh(inv)
    return _render_action_page(
        inv,
        settings,
        token,
        banner_msg=msg,
        banner_type="success" if ok else "error",
        tg_link=_tg_client_link_for(inv),
    )


# --- TELEGRAM BOT WEBHOOK (FREE FOREVER) ---
@app.post("/webhooks/telegram")
async def telegram_webhook(request: Request, db: Session = Depends(get_db)):
    expected_secret = channels.telegram_webhook_secret()
    if expected_secret:
        provided = (request.headers.get("x-telegram-bot-api-secret-token") or "").strip()
        if not provided or not secrets.compare_digest(provided, expected_secret):
            raise HTTPException(status_code=403, detail="Invalid Telegram webhook secret")
    elif _is_prod:
        raise HTTPException(status_code=403, detail="TELEGRAM_WEBHOOK_SECRET is not configured")

    try:
        update = await request.json()
    except Exception:
        return {"ok": True}

    # 1. Handle inline button taps (callback_query)
    cb = update.get("callback_query")
    if cb:
        cb_id = str(cb.get("id") or "")
        data = str(cb.get("data") or "")
        cb_msg = cb.get("message") or {}
        chat_id = str((cb_msg.get("chat") or {}).get("id") or "")
        message_id = cb_msg.get("message_id")
        from_user = cb.get("from") or {}
        actor_name = " ".join(filter(None, [from_user.get("first_name"), from_user.get("last_name")])).strip()
        if not actor_name:
            actor_name = from_user.get("username") or "Telegram User"

        if ":" not in data:
            channels.answer_telegram_callback(cb_id, "Unknown action.")
            return {"ok": True}
        verb, inv_id_str = data.split(":", 1)
        try:
            inv_id = int(inv_id_str)
        except ValueError:
            channels.answer_telegram_callback(cb_id, "Invalid invoice reference.")
            return {"ok": True}

        inv = db.query(Invoice).filter(Invoice.id == inv_id).first()
        if not inv or str(inv.customer_telegram_chat_id or "") != chat_id:
            channels.answer_telegram_callback(cb_id, "This button is not linked to your chat.", show_alert=True)
            return {"ok": True}

        action_map = {
            "paid": ("already_paid", ""),
            "p3": ("promise", (date.today() + timedelta(days=3)).isoformat()),
            "p7": ("promise", (date.today() + timedelta(days=7)).isoformat()),
            "disp": ("dispute", ""),
            "stop": ("opt_out", ""),
        }
        if verb not in action_map:
            channels.answer_telegram_callback(cb_id, "Unknown button.")
            return {"ok": True}

        action_name, promised_str = action_map[verb]
        _, feedback = agent_engine.handle_client_action(
            db,
            inv,
            action=action_name,
            promised_date_str=promised_str,
            channel="TELEGRAM",
            actor=actor_name,
        )
        channels.answer_telegram_callback(cb_id, feedback)
        if chat_id and message_id:
            channels.edit_telegram_message(
                chat_id,
                message_id,
                f"Invoice {inv.invoice_number} ({inv.currency} {inv.amount_due:,.2f})\n\n{feedback}",
                reply_markup={"inline_keyboard": []},
            )
        return {"ok": True}

    # 2. Handle incoming messages & deep links (/start)
    message = update.get("message") or {}
    text = (message.get("text") or "").strip()
    chat_id = str((message.get("chat") or {}).get("id") or "")
    if not chat_id or not text:
        return {"ok": True}

    from_user = message.get("from") or {}
    sender_name = " ".join(filter(None, [from_user.get("first_name"), from_user.get("last_name")])).strip()
    if not sender_name:
        sender_name = from_user.get("username") or "Telegram User"

    if text.startswith("/start"):
        parts = text.split(maxsplit=1)
        param = parts[1].strip() if len(parts) > 1 else ""

        if param.startswith("own_"):
            raw_tok = param[4:]
            t_hash = auth.hash_token(raw_tok)
            rec = (
                db.query(AuthToken)
                .filter(
                    AuthToken.token_hash == t_hash,
                    AuthToken.purpose == "telegram_owner_link",
                    AuthToken.used_at.is_(None),
                )
                .first()
            )
            if not rec or rec.expires_at < datetime.utcnow():
                channels.send_telegram(
                    chat_id,
                    "This connection link has expired or was already used. Click 'Connect My Telegram' in Settings for a fresh link.",
                    force_live=True,
                )
                return {"ok": True}
            user = db.query(User).filter(User.id == rec.user_id).first()
            ws = get_settings_for_workspace(db, user.workspace_id) if user else None
            if not user or not ws:
                channels.send_telegram(chat_id, "Account not found.", force_live=True)
                return {"ok": True}
            ws.telegram_owner_chat_id = chat_id
            ws.telegram_alerts_enabled = True
            rec.used_at = datetime.utcnow()
            db.commit()
            channels.send_telegram(
                chat_id,
                f"Connected! You will now receive instant owner alerts for {ws.business_name} right here.\nSend /status anytime for a quick snapshot.",
                force_live=True,
            )
            return {"ok": True}

        if param.startswith("c_"):
            parsed = auth.parse_telegram_client_token(param[2:])
            if not parsed:
                channels.send_telegram(chat_id, "That invoice invite link is invalid.", force_live=True)
                return {"ok": True}
            inv_id, ws_id = parsed
            inv = db.query(Invoice).filter(Invoice.id == inv_id, Invoice.workspace_id == ws_id).first()
            ws = get_settings_for_workspace(db, ws_id)
            if not inv or not ws:
                channels.send_telegram(chat_id, "Invoice not found.", force_live=True)
                return {"ok": True}
            inv.customer_telegram_chat_id = chat_id
            inv.telegram_opt_in = True
            if inv.reminders_opted_out:
                inv.reminders_opted_out = False
                inv.opted_out_at = None
            db.add(InteractionLog(
                invoice_id=inv.id,
                direction="INBOUND",
                channel="TELEGRAM",
                summary="Client connected Telegram reminders",
                content=f"Linked Telegram chat for {sender_name}.",
            ))
            db.commit()
            action_url = f"{_base_url(request)}/act/{auth.create_action_token(inv.id, inv.workspace_id, inv.invoice_number)}"
            if inv.status == "PAID":
                channels.send_telegram(chat_id, f"Invoice {inv.invoice_number} from {ws.business_name} is already marked Paid. Thank you!", force_live=True)
            else:
                channels.send_telegram(
                    chat_id,
                    f"Connected to {ws.business_name} updates for Invoice {inv.invoice_number} "
                    f"({inv.currency} {inv.amount_due:,.2f}, due {inv.due_date}).\n"
                    f"Use the buttons below anytime or reply with a message.",
                    reply_markup=agent_engine.build_telegram_reply_markup(inv, action_url=action_url),
                    force_live=True,
                )
            return {"ok": True}

        channels.send_telegram(
            chat_id,
            "Welcome to Invoice Chaser AI! To connect owner alerts, click 'Connect My Telegram' in Settings. "
            "If you are a client, open the Telegram link inside your invoice reminder.",
            force_live=True,
        )
        return {"ok": True}

    # Owner quick /status command
    if text.lower().startswith("/status"):
        owner_ws = db.query(BusinessSettings).filter(BusinessSettings.telegram_owner_chat_id == chat_id).first()
        if owner_ws:
            invs = db.query(Invoice).filter(Invoice.workspace_id == owner_ws.id).all()
            overdue = sum(1 for i in invs if i.status in ("OPEN", "PROMISED", "NEEDS_HUMAN") and i.days_overdue > 0)
            promised = sum(1 for i in invs if i.status == "PROMISED")
            needs_human = sum(1 for i in invs if i.status == "NEEDS_HUMAN")
            drafts = sum(1 for i in invs if i.has_pending_draft)
            channels.send_telegram(
                chat_id,
                f"{owner_ws.business_name} — Live Status\n"
                f"• Overdue: {overdue}\n"
                f"• Promised: {promised}\n"
                f"• Needs your reply: {needs_human}\n"
                f"• Drafts awaiting approval: {drafts}",
                force_live=True,
            )
            return {"ok": True}

    # Client free-text reply or STOP keyword
    linked_inv = (
        db.query(Invoice)
        .filter(Invoice.customer_telegram_chat_id == chat_id, Invoice.status != "PAID")
        .order_by(Invoice.updated_at.desc())
        .first()
    )
    if linked_inv:
        if text.lower() in ("stop", "/stop", "unsubscribe"):
            _, feedback = agent_engine.handle_client_action(
                db, linked_inv, action="opt_out", channel="TELEGRAM", actor=sender_name
            )
            channels.send_telegram(chat_id, feedback, force_live=True)
            return {"ok": True}

        agent_engine.process_incoming_replies(
            db,
            workspace_id=linked_inv.workspace_id,
            simulated_replies=[{
                "invoice_id": linked_inv.id,
                "invoice_number": linked_inv.invoice_number,
                "sender_email": linked_inv.customer_email,
                "subject": f"Telegram reply [{linked_inv.invoice_number}]",
                "body": text,
                "is_bounce": False,
                "channel": "TELEGRAM",
                "reply_telegram_chat_id": chat_id,
            }],
        )
        db.refresh(linked_inv)
        if linked_inv.status == "NEEDS_HUMAN":
            channels.send_telegram(
                chat_id,
                f"Thanks! We've paused automated reminders for Invoice {linked_inv.invoice_number} and notified the billing team.",
                force_live=True,
            )
        elif linked_inv.status == "PROMISED":
            channels.send_telegram(
                chat_id,
                f"Got it — reminders for Invoice {linked_inv.invoice_number} are paused until {linked_inv.snoozed_date}.",
                force_live=True,
            )
        return {"ok": True}

    channels.send_telegram(
        chat_id,
        "No active invoice is linked to this chat yet. Please use the link from your reminder email or Settings.",
        force_live=True,
    )
    return {"ok": True}


# --- AFRICA'S TALKING LIVE SMS DELIVERY REPORT WEBHOOK ---
@app.post("/webhooks/africastalking/dlr")
async def africastalking_dlr(request: Request, token: str = "", db: Session = Depends(get_db)):
    expected = channels.at_webhook_token()
    provided = (token or request.headers.get("x-at-token") or "").strip()
    if expected:
        if not provided or not secrets.compare_digest(provided, expected):
            raise HTTPException(status_code=403, detail="Invalid AT webhook token")
    elif _is_prod:
        raise HTTPException(status_code=403, detail="AT_WEBHOOK_TOKEN is not configured")

    form = await request.form()
    msg_id = str(form.get("id") or "").strip()
    status = str(form.get("status") or "").strip()
    failure_reason = str(form.get("failureReason") or "").strip()

    if not msg_id or not status:
        return {"ok": True}

    log = (
        db.query(InteractionLog)
        .filter(InteractionLog.external_ref == msg_id, InteractionLog.channel == "SMS")
        .first()
    )
    prev_status = (log.delivery_status or "") if log else ""
    if log:
        log.delivery_status = status
        if failure_reason and failure_reason not in (log.content or ""):
            log.content = f"{log.content}\nDelivery detail: {failure_reason}"

    inv = db.query(Invoice).filter(Invoice.last_sms_message_id == msg_id).first()
    if inv:
        inv.last_sms_status = status

    db.commit()

    if status.lower() in ("failed", "rejected") and prev_status.lower() != status.lower():
        target_inv = inv or (db.query(Invoice).filter(Invoice.id == log.invoice_id).first() if log else None)
        if target_inv:
            ws = get_settings_for_workspace(db, target_inv.workspace_id)
            if ws:
                channels.notify_owner(
                    f"SMS Delivery {status}: {target_inv.invoice_number}",
                    f"Real-time SMS to {target_inv.customer_phone} for {target_inv.customer_name} "
                    f"returned status '{status}'."
                    + (f"\nReason: {failure_reason}" if failure_reason else ""),
                    owner_email=ws.owner_email,
                    business_name=ws.business_name,
                    settings=ws,
                    action_url=agent_engine.build_invoice_admin_url(target_inv),
                )
    return {"ok": True}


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
    action_urls = {
        inv.id: _action_url_for_request(request, inv)
        for inv in all_invoices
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
    if channels.is_at_sandbox_username():
        warnings.append("AT_USERNAME is set to 'sandbox'. Switch to your live Africa's Talking production username to send real SMS.")
    if not channels.app_base_url():
        warnings.append("Set APP_BASE_URL in Render Environment so 1-tap action links inside automated emails and SMS always use your public URL.")

    allow_env = settings.id == 1
    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "user": user,
        "settings": settings,
        "invoices": filtered,
        "review_invoices": review_invs,
        "wa_links": wa_links,
        "pending_wa_links": pending_wa_links,
        "action_urls": action_urls,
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
        "wa_api_version": channels.whatsapp_api_version(),
        "sms_configured": channels.is_sms_configured(),
        "sms_provider": channels.sms_provider_status(),
        "tg_configured": channels.is_telegram_configured(),
        "slack_configured": channels.is_slack_configured(settings.slack_webhook_url or "", allow_env_fallback=allow_env),
        "teams_configured": channels.is_teams_configured(settings.teams_webhook_url or "", allow_env_fallback=allow_env),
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


# --- SETTINGS, CHANNELS & PASSWORD MANAGEMENT ---
@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, msg: str = "", msg_type: str = "success", db: Session = Depends(get_db)):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)
    return templates.TemplateResponse(
        "settings.html",
        _build_settings_context(request, user, settings, msg=msg, msg_type=msg_type),
    )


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
    sms_enabled: bool = Form(False),
    sms_min_stage: int = Form(2),
    sms_sender_id: str = Form(""),
    telegram_alerts_enabled: bool = Form(False),
    slack_webhook_url: str = Form(""),
    slack_alerts_enabled: bool = Form(False),
    teams_webhook_url: str = Form(""),
    teams_alerts_enabled: bool = Form(False),
    db: Session = Depends(get_db),
):
    user, s = _get_current_context(request, db)
    if not user or not s:
        return _unauth_redirect(db)

    clean_slack = slack_webhook_url.strip()
    if clean_slack and not channels.is_valid_slack_webhook(clean_slack):
        return _redirect("/settings", "Invalid Slack webhook URL. It must start with https://hooks.slack.com/services/.", "error")

    clean_teams = teams_webhook_url.strip()
    if clean_teams and not channels.is_valid_teams_webhook(clean_teams):
        return _redirect("/settings", "Invalid Microsoft Teams Workflows webhook URL.", "error")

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

    s.sms_enabled = bool(sms_enabled)
    s.sms_min_stage = max(1, min(4, sms_min_stage))
    s.sms_sender_id = sms_sender_id.strip()[:15]

    s.telegram_alerts_enabled = bool(telegram_alerts_enabled)
    s.slack_webhook_url = clean_slack
    s.slack_alerts_enabled = bool(slack_alerts_enabled)
    s.teams_webhook_url = clean_teams
    s.teams_alerts_enabled = bool(teams_alerts_enabled)

    db.commit()
    return _redirect("/settings", "Your business & communication channel settings have been saved.", "success")


@app.post("/settings/telegram/webhook")
def activate_telegram_webhook(request: Request, db: Session = Depends(get_db)):
    user, s = _get_current_context(request, db)
    if not user or not s:
        return _unauth_redirect(db)
    webhook_url = f"{_base_url(request)}/webhooks/telegram"
    ok, message = channels.set_telegram_webhook(webhook_url, channels.telegram_webhook_secret())
    return _redirect("/settings", message, "success" if ok else "error")


@app.post("/settings/telegram/connect", response_class=HTMLResponse)
def connect_owner_telegram(request: Request, db: Session = Depends(get_db)):
    user, s = _get_current_context(request, db)
    if not user or not s:
        return _unauth_redirect(db)
    if not channels.is_telegram_configured():
        return _redirect("/settings", "Set TELEGRAM_BOT_TOKEN in Render Environment first.", "error")

    raw_token, token_hash = auth.generate_one_time_token()
    db.add(AuthToken(
        user_id=user.id,
        token_hash=token_hash,
        purpose="telegram_owner_link",
        expires_at=datetime.utcnow() + timedelta(minutes=30),
    ))
    db.commit()

    link = channels.build_telegram_deeplink(f"own_{raw_token}")
    if not link:
        return _redirect("/settings", "Could not detect your bot username. Set TELEGRAM_BOT_USERNAME in Render Environment.", "error")

    return templates.TemplateResponse(
        "settings.html",
        _build_settings_context(
            request,
            user,
            s,
            msg="Click 'Open Telegram & Tap Start' below (link valid for 30 minutes), then refresh Settings.",
            msg_type="info",
            tg_owner_link=link,
        ),
    )


@app.post("/settings/telegram/disconnect")
def disconnect_owner_telegram(request: Request, db: Session = Depends(get_db)):
    user, s = _get_current_context(request, db)
    if not user or not s:
        return _unauth_redirect(db)
    s.telegram_owner_chat_id = ""
    db.commit()
    return _redirect("/settings", "Owner Telegram alerts disconnected.", "info")


@app.post("/settings/test/telegram")
def test_telegram_alert(request: Request, db: Session = Depends(get_db)):
    user, s = _get_current_context(request, db)
    if not user or not s:
        return _unauth_redirect(db)
    chat_id = (s.telegram_owner_chat_id or "").strip()
    if not chat_id:
        return _redirect("/settings", "Connect your Telegram account first.", "error")
    ok, _, err = channels.send_telegram(
        chat_id,
        f"Test alert from {s.business_name} — Invoice Chaser AI is connected!",
        force_live=True,
    )
    return _redirect("/settings", "Test Telegram alert sent!" if ok else f"Telegram test failed: {err}", "success" if ok else "error")


@app.post("/settings/test/slack")
def test_slack_alert(request: Request, db: Session = Depends(get_db)):
    user, s = _get_current_context(request, db)
    if not user or not s:
        return _unauth_redirect(db)
    ok, err = channels.send_slack_alert(
        f"Test Alert — {s.business_name}",
        "Slack Incoming Webhook is connected to Invoice Chaser AI!",
        webhook_url=s.slack_webhook_url or "",
        action_url=_base_url(request),
        allow_env_fallback=(s.id == 1),
        force_live=True,
    )
    return _redirect("/settings", "Test Slack alert sent!" if ok else f"Slack test failed: {err}", "success" if ok else "error")


@app.post("/settings/test/teams")
def test_teams_alert(request: Request, db: Session = Depends(get_db)):
    user, s = _get_current_context(request, db)
    if not user or not s:
        return _unauth_redirect(db)
    ok, err = channels.send_teams_alert(
        f"Test Alert — {s.business_name}",
        "Microsoft Teams Workflows Webhook is connected to Invoice Chaser AI!",
        webhook_url=s.teams_webhook_url or "",
        action_url=_base_url(request),
        facts=[("Workspace", s.business_name), ("Status", "Connected")],
        allow_env_fallback=(s.id == 1),
        force_live=True,
    )
    return _redirect("/settings", "Test Teams alert sent!" if ok else f"Teams test failed: {err}", "success" if ok else "error")


@app.post("/settings/test/sms")
def test_live_sms(request: Request, test_phone: str = Form(...), db: Session = Depends(get_db)):
    user, s = _get_current_context(request, db)
    if not user or not s:
        return _unauth_redirect(db)
    ok, meta, err = channels.send_sms(
        test_phone,
        f"Test SMS from {s.business_name}: Africa's Talking Live SMS is working.",
        sender_id=s.sms_sender_id or "",
        force_live=True,
    )
    if ok:
        cost_part = f" · Cost: {meta['cost']}" if meta.get("cost") else ""
        return _redirect("/settings", f"Live SMS sent to {meta.get('number') or test_phone} ({meta.get('status')}{cost_part}).", "success")
    return _redirect("/settings", f"SMS test failed: {err}", "error")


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
        "action_url": _action_url_for_request(request, inv),
        "tg_client_link": _tg_client_link_for(inv),
        "sms_configured": channels.is_sms_configured(),
        "sms_provider": channels.sms_provider_status(),
        "tg_configured": channels.is_telegram_configured(),
        "wa_api_enabled": channels.is_whatsapp_api_configured(),
        "wa_api_version": channels.whatsapp_api_version(),
        "default_subject": f"Update regarding Invoice [{inv.invoice_number}] - {settings.business_name}",
        "default_sms": f"Hi {inv.customer_name.split(' ')[0]}, reminder from {settings.business_name}: Inv {inv.invoice_number} ({inv.currency} {inv.amount_due:,.2f}) is due. Update/Pay: {_action_url_for_request(request, inv)}",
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
        and not inv.reminders_opted_out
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


@app.post("/invoices/{invoice_id}/channels")
def update_invoice_channels(
    request: Request,
    invoice_id: int,
    sms_opt_in: bool = Form(False),
    whatsapp_opt_in: bool = Form(False),
    telegram_opt_in: bool = Form(False),
    reminders_opted_out: bool = Form(False),
    db: Session = Depends(get_db),
):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)

    inv = db.query(Invoice).filter(Invoice.id == invoice_id, Invoice.workspace_id == settings.id).first()
    if not inv:
        return _redirect("/", "Invoice not found.", "error")

    inv.sms_opt_in = bool(sms_opt_in)
    inv.whatsapp_opt_in = bool(whatsapp_opt_in)
    inv.telegram_opt_in = bool(telegram_opt_in)
    if reminders_opted_out and not inv.reminders_opted_out:
        inv.reminders_opted_out = True
        inv.opted_out_at = datetime.utcnow()
        if inv.status in ("OPEN", "PROMISED"):
            inv.status = "PAUSED"
    elif not reminders_opted_out and inv.reminders_opted_out:
        inv.reminders_opted_out = False
        inv.opted_out_at = None

    db.add(InteractionLog(
        invoice_id=inv.id,
        direction="SYSTEM",
        channel="INTERNAL",
        summary="Updated channel consent settings",
        content=(
            f"SMS opt-in: {inv.sms_opt_in} | WhatsApp opt-in: {inv.whatsapp_opt_in} | "
            f"Telegram opt-in: {inv.telegram_opt_in} | Global opt-out: {inv.reminders_opted_out}"
        ),
    ))
    db.commit()
    return _redirect(f"/invoices/{invoice_id}", "Channel consent preferences updated.", "success")


@app.post("/invoices/{invoice_id}/send-sms")
def send_manual_sms(
    request: Request,
    invoice_id: int,
    message: str = Form(...),
    db: Session = Depends(get_db),
):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)

    inv = db.query(Invoice).filter(Invoice.id == invoice_id, Invoice.workspace_id == settings.id).first()
    if not inv:
        return _redirect("/", "Invoice not found.", "error")
    if inv.reminders_opted_out:
        return _redirect(f"/invoices/{invoice_id}", "Client opted out of reminders. Re-enable consent first if authorized.", "error")
    if inv.sms_opt_in is False:
        return _redirect(f"/invoices/{invoice_id}", "SMS opt-in is disabled for this client.", "error")

    ok, meta, err = channels.send_sms(
        inv.customer_phone or "",
        message,
        sender_id=settings.sms_sender_id or "",
    )
    inv.last_sms_message_id = meta.get("message_id") or inv.last_sms_message_id
    inv.last_sms_status = meta.get("status") or ("Sent" if ok else "Failed")
    if ok:
        inv.last_contacted_at = datetime.utcnow()
        db.add(InteractionLog(
            invoice_id=inv.id,
            direction="OUTBOUND",
            channel="SMS",
            summary=f"Owner sent manual SMS ({meta.get('status') or 'Sent'})",
            content=f"To: {meta.get('number') or inv.customer_phone}\n{message.strip()}",
            external_ref=meta.get("message_id") or "",
            delivery_status=meta.get("status") or "Sent",
            cost_info=meta.get("cost") or "",
        ))
        db.commit()
        return _redirect(f"/invoices/{invoice_id}", f"SMS sent ({meta.get('status') or 'Sent'}).", "success")

    db.add(InteractionLog(
        invoice_id=inv.id,
        direction="SYSTEM",
        channel="SMS",
        summary="Manual SMS failed",
        content=err or "Unknown SMS error",
        delivery_status=meta.get("status") or "Failed",
    ))
    db.commit()
    return _redirect(f"/invoices/{invoice_id}", f"SMS failed: {err}", "error")


@app.post("/invoices/{invoice_id}/send-telegram")
def send_manual_telegram(
    request: Request,
    invoice_id: int,
    message: str = Form(...),
    db: Session = Depends(get_db),
):
    user, settings = _get_current_context(request, db)
    if not user or not settings:
        return _unauth_redirect(db)

    inv = db.query(Invoice).filter(Invoice.id == invoice_id, Invoice.workspace_id == settings.id).first()
    if not inv:
        return _redirect("/", "Invoice not found.", "error")
    if inv.reminders_opted_out or inv.telegram_opt_in is False:
        return _redirect(f"/invoices/{invoice_id}", "Client opted out of Telegram reminders.", "error")
    if not (inv.customer_telegram_chat_id or "").strip():
        return _redirect(f"/invoices/{invoice_id}", "Client has not linked Telegram yet. Share the invite link first.", "error")

    action_url = _action_url_for_request(request, inv)
    ok, mid, err = channels.send_telegram(
        inv.customer_telegram_chat_id,
        f"{settings.business_name} — Invoice {inv.invoice_number}\n\n{message.strip()}",
        reply_markup=agent_engine.build_telegram_reply_markup(inv, action_url=action_url),
    )
    if ok:
        inv.last_contacted_at = datetime.utcnow()
        db.add(InteractionLog(
            invoice_id=inv.id,
            direction="OUTBOUND",
            channel="TELEGRAM",
            summary="Owner sent manual Telegram message",
            content=message.strip(),
            external_ref=mid or "",
            delivery_status="Sent",
        ))
        db.commit()
        return _redirect(f"/invoices/{invoice_id}", "Telegram reminder sent!", "success")
    return _redirect(f"/invoices/{invoice_id}", f"Telegram failed: {err}", "error")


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