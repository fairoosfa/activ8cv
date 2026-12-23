# Activ8 CV Screener, Vercel version

Setup: see **DEPLOY-VERCEL.md**.

| File | What it does |
|---|---|
| `server.py` | Entry point for Vercel |
| `app/main.py` | Pages, API and login |
| `app/db.py` | Postgres storage, including the CV files |
| `app/jobs.py` | Work queue: scores CVs and reads mailboxes one piece at a time |
| `app/mail.py` | Reads CV emails (IMAP, read-only) |
| `app/screening.py` | Scores CVs with Claude |
| `app/whatsapp.py` | Interview invites |
| `static/` | The Screening and Admin pages |

Run locally: fill in `.env` (copy `.env.example`), then
`pip install -r requirements.txt uvicorn && uvicorn server:app`.
