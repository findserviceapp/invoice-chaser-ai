import os
from pathlib import Path
from datetime import datetime, date
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
from dotenv import load_dotenv
from sqlalchemy import (
    create_engine, Column, Integer, String, Float, Date, DateTime, Text, ForeignKey
)
from sqlalchemy.orm import declarative_base, sessionmaker, relationship

# Always load the .env file sitting right next to database.py and override stale Windows vars.
# In cloud production (Render), .env is not committed, so Render's env vars are used automatically.
BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
if ENV_PATH.exists():
    load_dotenv(dotenv_path=ENV_PATH, override=True)
else:
    load_dotenv(override=True)

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./invoices.db").strip()

# Fix legacy postgres:// prefix if present
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

# Automatically enforce SSL for external cloud PostgreSQL (Neon / Render)
if DATABASE_URL.startswith("postgresql://"):
    parsed = urlparse(DATABASE_URL)
    if parsed.hostname not in ("localhost", "127.0.0.1"):
        query_params = parse_qs(parsed.query)
        if "sslmode" not in query_params:
            query_params["sslmode"] = ["require"]
            new_query = urlencode(query_params, doseq=True)
            DATABASE_URL = urlunparse(parsed._replace(query=new_query))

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


class Invoice(Base):
    __tablename__ = "invoices"

    id = Column(Integer, primary_key=True, index=True)
    external_id = Column(String, unique=True, index=True, nullable=False)
    source = Column(String, default="MANUAL")  # STRIPE, CSV, MANUAL
    invoice_number = Column(String, index=True, nullable=False)
    customer_name = Column(String, nullable=False)
    customer_email = Column(String, nullable=False)
    customer_phone = Column(String, nullable=True)  # E.164 format e.g. 254712345678
    amount_due = Column(Float, nullable=False)
    currency = Column(String, default="USD")
    due_date = Column(Date, nullable=False)
    payment_link = Column(String, nullable=True)

    # Statuses: OPEN, PROMISED, NEEDS_HUMAN, PAID, PAUSED
    status = Column(String, default="OPEN", index=True)
    escalation_stage = Column(Integer, default=0)  # 0=none sent, 1..4=stages
    last_contacted_at = Column(DateTime, nullable=True)
    snoozed_until = Column(DateTime, nullable=True)
    ai_notes = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.utcnow)
    paid_at = Column(DateTime, nullable=True)

    logs = relationship("InteractionLog", back_populates="invoice", cascade="all, delete-orphan")

    @property
    def days_overdue(self) -> int:
        return (date.today() - self.due_date).days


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


def init_db():
    Base.metadata.create_all(bind=engine)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()