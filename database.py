import os
from pathlib import Path
from datetime import datetime, date
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
from dotenv import load_dotenv
from sqlalchemy import (
    create_engine, Column, Integer, String, Float, Date, DateTime, Text,
    Boolean, ForeignKey, inspect, text
)
from sqlalchemy.orm import declarative_base, sessionmaker, relationship, Session

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"


def reload_env():
    if ENV_PATH.exists():
        load_dotenv(dotenv_path=ENV_PATH, override=True)
    else:
        load_dotenv(override=True)


reload_env()

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./invoices.db").strip()

if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

if DATABASE_URL.startswith("postgresql://"):
    parsed = urlparse(DATABASE_URL)
    if parsed.hostname not in ("localhost", "127.0.0.1"):
        query_params = parse_qs(parsed.query)
        if "sslmode" not in query_params:
            query_params["sslmode"] = ["require"]
            DATABASE_URL = urlunparse(
                parsed._replace(query=urlencode(query_params, doseq=True))
            )

if DATABASE_URL.startswith("sqlite"):
    print(f"[DB] Connecting to local SQLite: {DATABASE_URL}")
    engine = create_engine(
        DATABASE_URL,
        connect_args={"check_same_thread": False},
    )
else:
    parsed_info = urlparse(DATABASE_URL)
    print(f"[DB] Connecting to PostgreSQL host: {parsed_info.hostname}")
    engine = create_engine(
        DATABASE_URL,
        pool_pre_ping=True,
        pool_recycle=300,
    )

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


class BusinessSettings(Base):
    """Represents one isolated business workspace and its preferences."""
    __tablename__ = "business_settings"

    id = Column(Integer, primary_key=True, index=True)
    business_name = Column(String, default="My Business")
    owner_email = Column(String, default="")
    default_currency = Column(String, default="USD")
    default_payment_instructions = Column(Text, default="")
    email_signature_name = Column(String, default="Billing Team")
    email_signature_phone = Column(String, default="")

    # Tone: gentle | balanced | firm
    tone_style = Column(String, default="balanced")
    # Send mode: review_first | auto_send
    send_mode = Column(String, default="review_first")

    stage1_days = Column(Integer, default=1)
    stage2_days = Column(Integer, default=7)
    stage3_days = Column(Integer, default=14)
    stage4_days = Column(Integer, default=21)
    min_gap_days = Column(Integer, default=4)

    skip_weekends = Column(Boolean, default=True)
    show_demo_tools = Column(Boolean, default=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    workspace_id = Column(Integer, ForeignKey("business_settings.id"), nullable=False, index=True)
    full_name = Column(String, nullable=False)
    email = Column(String, unique=True, index=True, nullable=False)
    password_hash = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    workspace = relationship("BusinessSettings")


class AuthToken(Base):
    """Single-use expiring tokens for 1-click Magic Links and Password Resets."""
    __tablename__ = "auth_tokens"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    token_hash = Column(String, unique=True, index=True, nullable=False)
    purpose = Column(String, nullable=False)  # magic_login | password_reset
    expires_at = Column(DateTime, nullable=False)
    used_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    user = relationship("User")


class Invoice(Base):
    __tablename__ = "invoices"

    id = Column(Integer, primary_key=True, index=True)
    workspace_id = Column(Integer, ForeignKey("business_settings.id"), default=1, index=True, nullable=False)
    external_id = Column(String, unique=True, index=True, nullable=False)
    source = Column(String, default="MANUAL")  # STRIPE, CSV, MANUAL, DEMO
    invoice_number = Column(String, index=True, nullable=False)
    customer_name = Column(String, nullable=False)
    customer_email = Column(String, nullable=False)
    customer_phone = Column(String, nullable=True, default="")
    amount_due = Column(Float, nullable=False)
    currency = Column(String, default="USD")
    due_date = Column(Date, nullable=False)
    payment_link = Column(String, nullable=True, default="")
    payment_instructions = Column(Text, nullable=True, default="")
    client_notes = Column(Text, nullable=True, default="")

    # Statuses: OPEN, PROMISED, NEEDS_HUMAN, PAID, PAUSED
    status = Column(String, default="OPEN", index=True)
    escalation_stage = Column(Integer, default=0)  # 0=none sent, 1..4=stages
    last_contacted_at = Column(DateTime, nullable=True)
    snoozed_until = Column(DateTime, nullable=True)
    promised_count = Column(Integer, default=0)
    last_message_id = Column(String, nullable=True, default="")

    # Pending approval draft (used when send_mode == review_first)
    pending_subject = Column(String, nullable=True)
    pending_email_body = Column(Text, nullable=True)
    pending_whatsapp_body = Column(Text, nullable=True)
    pending_stage = Column(Integer, nullable=True)
    pending_is_broken_promise = Column(Boolean, default=False)

    last_whatsapp_draft = Column(Text, nullable=True, default="")

    ai_notes = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    paid_at = Column(DateTime, nullable=True)

    logs = relationship("InteractionLog", back_populates="invoice", cascade="all, delete-orphan")

    @property
    def days_overdue(self) -> int:
        return (date.today() - self.due_date).days

    @property
    def snoozed_date(self) -> date | None:
        if not self.snoozed_until:
            return None
        return self.snoozed_until.date() if isinstance(self.snoozed_until, datetime) else self.snoozed_until

    @property
    def has_pending_draft(self) -> bool:
        return bool(self.pending_email_body and self.pending_stage)


class InteractionLog(Base):
    __tablename__ = "interaction_logs"

    id = Column(Integer, primary_key=True, index=True)
    invoice_id = Column(Integer, ForeignKey("invoices.id"), nullable=False)
    direction = Column(String, nullable=False)  # OUTBOUND, INBOUND, SYSTEM
    channel = Column(String, nullable=False)    # EMAIL, WHATSAPP, INTERNAL
    summary = Column(String, nullable=False)
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    invoice = relationship("Invoice", back_populates="logs")


def _migrate_db():
    """Safely adds new columns to existing SQLite or PostgreSQL databases."""
    inspector = inspect(engine)
    if not inspector.has_table("invoices"):
        return

    existing_cols = {c["name"] for c in inspector.get_columns("invoices")}
    is_sqlite = engine.dialect.name == "sqlite"
    bool_col = "INTEGER DEFAULT 0" if is_sqlite else "BOOLEAN DEFAULT FALSE"

    additions = {
        "workspace_id": "INTEGER DEFAULT 1",
        "payment_instructions": "TEXT DEFAULT ''",
        "client_notes": "TEXT DEFAULT ''",
        "promised_count": "INTEGER DEFAULT 0",
        "last_message_id": "TEXT DEFAULT ''",
        "pending_subject": "TEXT",
        "pending_email_body": "TEXT",
        "pending_whatsapp_body": "TEXT",
        "pending_stage": "INTEGER",
        "pending_is_broken_promise": bool_col,
        "last_whatsapp_draft": "TEXT DEFAULT ''",
        "updated_at": "TIMESTAMP" if not is_sqlite else "DATETIME",
    }

    with engine.begin() as conn:
        for col_name, col_type in additions.items():
            if col_name not in existing_cols:
                try:
                    conn.execute(text(f"ALTER TABLE invoices ADD COLUMN {col_name} {col_type}"))
                    print(f"[DB MIGRATE] Added column invoices.{col_name}")
                except Exception as exc:
                    print(f"[DB MIGRATE WARN] Could not add {col_name}: {exc}")
        try:
            conn.execute(text("UPDATE invoices SET workspace_id = 1 WHERE workspace_id IS NULL"))
        except Exception:
            pass


def get_settings_for_workspace(db: Session, workspace_id: int) -> BusinessSettings | None:
    return db.query(BusinessSettings).filter(BusinessSettings.id == workspace_id).first()


def init_db():
    Base.metadata.create_all(bind=engine)
    _migrate_db()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()