# Invoice Chaser Agent

An automated accounts receivable (AR) chasing agent and web dashboard for managing overdue invoices with polite-to-firm follow-ups across Email and WhatsApp.

## Features

- **AR Dashboard** (`templates/dashboard.html`): Tracks four key metrics at a glance:
  - Overdue Cash Outstanding
  - Promised to Pay
  - Needs Human Attention
  - Recovered (Paid)
- **Automated Follow-Up Cycle**: Runs multi-stage chasing sequences (e.g., Stage 1/4) with a **Dry Run Mode** that logs messages to the terminal instead of sending live outreach.
- **Invoice Management & Controls**:
  - Seed sample records with **+ Seed Demo Data**
  - Pull invoice data with **Sync Stripe**
  - Trigger follow-ups manually with **Run Chasing Cycle Now**
  - Manage individual invoices with **Mark Paid**, **Pause/Resume**, and expandable per-invoice activity logs
- **CSV Import**: Upload invoice exports from QuickBooks, Xero, or spreadsheets.
- **AI Reply Parser (Simulator)**: Test how incoming client replies (for example, `"Hey sorry, I'll pay this Friday!"`) are parsed and handled for a specific invoice ID.
- **Multi-Channel Outreach**: Email and WhatsApp sending logic organized in `channels.py`.

## Tech Stack

- **Backend**: FastAPI (`0.115.6`), Uvicorn (`0.34.0`)
- **Database / ORM**: SQLAlchemy (`2.0.36`), PostgreSQL (`psycopg2-binary 2.9.10`)
- **Templating & Uploads**: Jinja2 (`3.1.5`), `python-multipart` (`0.0.20`)
- **AI & Integrations**: Google GenAI SDK (`google-genai 1.5.0`), Stripe (`11.4.1`), `requests` (`2.32.3`)
- **Config**: `python-dotenv` (`1.0.1`)

## Project Structure

```text
invoice-chaser-agent/
|-- agent_engine.py          # Core chasing cycle and follow-up stage logic
|-- ai_brain.py              # AI reply parsing and message logic
|-- channels.py              # Email and WhatsApp delivery handlers
|-- database.py              # SQLAlchemy engine, models, and init_db()
|-- integrations.py          # Stripe and external data sync helpers
|-- main.py                  # FastAPI app, startup hook, and routes
|-- requirements.txt         # Pinned Python dependencies
|-- templates/
|   `-- dashboard.html       # Web dashboard UI
|-- .gitignore               # Excludes venv/, .env, __pycache__/, and *.db
`-- README.md
```

## Local Setup (Windows PowerShell)

1. **Clone the repository**

   ```powershell
   git clone [https://github.com/Morgananyula5/invoice-chaser-agent.git](https://github.com/Morgananyula5/invoice-chaser-agent.git)
   cd invoice-chaser-agent
   ```

2. **Create and activate a virtual environment**

   ```powershell
   python -m venv venv
   .\venv\Scripts\Activate.ps1
   ```

3. **Install dependencies**

   ```powershell
   python -m pip install -r requirements.txt
   ```

4. **Configure environment variables**

   Create a `.env` file in the project root (already excluded by `.gitignore`). Include your database URL and the API keys/settings referenced by `ai_brain.py`, `channels.py`, and `integrations.py`:

   ```env
   DATABASE_URL=postgresql://<user>:<password>@<host>:5432/<dbname>?sslmode=require
   # Add your Google GenAI, Stripe, and Email/WhatsApp variables here
   # (check ai_brain.py, channels.py, and integrations.py for exact key names)
   ```

   - For **Render PostgreSQL**, include `?sslmode=require` on external connections.
   - For quick local testing without Postgres (if your models do not use Postgres-specific types), you can temporarily point `DATABASE_URL` to SQLite (for example, `sqlite:///./local.db`).

5. **Run the server**

   ```powershell
   python -m uvicorn main:app --reload
   ```

6. **Open the dashboard**

   Visit `http://127.0.0.1:8000/` in Chrome or Edge.

## Quick Usage

1. Click **+ Seed Demo Data**, upload a CSV file, or click **Sync Stripe** to load invoices.
2. Click **Run Chasing Cycle Now** to execute a chasing pass (check the terminal output when running in Dry Run Mode).
3. Use **Test AI Reply Parser (Simulator)** with an invoice ID and sample client message to preview status updates.
4. Click **View log(s)**, **Resume**, or **Mark Paid** on any invoice row to inspect activity or override automation.

## Notes

- Keep `.env` and any local `.db` files out of version control.
- Private repository under `Morgananyula5/invoice-chaser-agent`.
