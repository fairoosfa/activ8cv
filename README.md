# Activ8 CV Screener, Vercel version

Setup: see **DEPLOY-VERCEL.md**.

| File | What it does |
|---|---|
| `server.py` | Entry point for Vercel |
| `main.py` | Pages, API and login |
| `db.py` | Postgres storage, including the CV files |
| `jobs.py` | Work queue: scores CVs and reads mailboxes one piece at a time |
| `mail.py` | Reads CV emails (IMAP, read-only) |
| `screening.py` | Scores CVs with Claude |
| `whatsapp.py` | Interview invites |
| `index.html`, `inbox.html`, `admin.html`, `common.js`, `style.css` | The Screening, Inbox and Admin pages |

Run locally: put the settings from DEPLOY-VERCEL.md in a `.env` file, then
`pip install -r requirements.txt uvicorn && uvicorn server:app`.
