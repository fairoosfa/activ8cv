"""CV Screener API + static front end."""
import base64
import csv
import io
import os
import re
import secrets
import uuid
from datetime import datetime
from pathlib import Path
from typing import List, Optional
from urllib.parse import quote

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile  # noqa: E402
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

import db, jobs, mail, screening, whatsapp  # noqa: E402

HERE = Path(__file__).resolve().parent
# The only files the site hands out. Everything else in this folder is code.
PAGE_FILES = {"index.html": "text/html", "admin.html": "text/html", "inbox.html": "text/html", "common.js": "text/javascript", "style.css": "text/css"}
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
CRON_SECRET = os.environ.get("CRON_SECRET", "")
PUBLIC_PATHS = ("/api/whatsapp/webhook", "/api/cron")   # these check their own signature / secret

app = FastAPI(title="Activ8 CV Screener", docs_url=None, redoc_url=None, openapi_url=None)


# ---- setup check and password protection -------------------------------------

def missing_settings():
    """Settings the app can't safely run without on a public address."""
    out = []
    if not db.database_url():
        out.append("DATABASE_URL (connect a Postgres database in the Storage tab)")
    if len(APP_PASSWORD) < 12:
        out.append("APP_PASSWORD (at least 12 characters)")
    if len(os.environ.get("ENCRYPTION_KEY", "").strip()) < 24:
        out.append("ENCRYPTION_KEY (at least 24 random characters)")
    return out


@app.middleware("http")
async def protect(request: Request, call_next):
    missing = missing_settings()
    if missing:
        items = "".join(f"<li>{m}</li>" for m in missing)
        return HTMLResponse(
            "<title>CV Screener setup</title><div style='font:16px system-ui;max-width:640px;margin:60px auto'>"
            "<h1>Almost there</h1><p>Add these in Vercel under Settings, Environment Variables, then redeploy:</p>"
            f"<ul>{items}</ul></div>", status_code=503)
    if request.url.path not in PUBLIC_PATHS:
        header = request.headers.get("authorization", "")
        ok = False
        if header.lower().startswith("basic "):
            try:
                _, _, pw = base64.b64decode(header[6:]).decode().partition(":")
                ok = secrets.compare_digest(pw.encode(), APP_PASSWORD.encode())
            except Exception:
                ok = False
        if not ok:
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="CV Screener"'})
    return await call_next(request)


# ---- models -----------------------------------------------------------------

class MailboxIn(BaseModel):
    name: str
    email: str
    imap_host: str
    imap_port: int = 993
    username: str
    password: Optional[str] = None   # omitted on update = keep current
    folder: str = "INBOX"
    lookback_days: int = 30
    active: bool = True


class CriterionIn(BaseModel):
    name: str
    weight: int = Field(ge=1, le=100)
    must_have: bool = False
    guidance: str = ""


class VacancyIn(BaseModel):
    code: str
    title: str
    description: str = ""
    threshold: int = Field(70, ge=0, le=100)
    status: str = "open"
    mailbox_id: Optional[int] = None
    interview_when: str = ""
    interview_where: str = ""
    booking_link: str = ""
    location_link: str = ""
    criteria: List[CriterionIn] = []


class ScreenIn(BaseModel):
    vacancy_id: Optional[int] = None
    ids: Optional[List[int]] = None
    include_errors: bool = False
    auto_assign: bool = True


class AppPatch(BaseModel):
    decision: Optional[str] = None
    notes: Optional[str] = None
    vacancy_id: Optional[int] = None
    candidate_phone: Optional[str] = None
    interview_time: Optional[str] = None


class WhatsAppIn(BaseModel):  # noqa: E302
    wa_business_number: Optional[str] = None
    wa_phone_number_id: Optional[str] = None
    wa_token: Optional[str] = None        # blank = keep saved token
    wa_app_secret: Optional[str] = None   # blank = keep saved secret
    wa_template: Optional[str] = None
    wa_lang: Optional[str] = None
    wa_country_code: Optional[str] = None
    wa_auto_send: Optional[bool] = None
    wa_graph_version: Optional[str] = None
    wa_param_count: Optional[str] = None
    wa_waba_id: Optional[str] = None
    wa_template_text: Optional[str] = None
    wa_address: Optional[str] = None
    wa_place: Optional[str] = None
    wa_booking_link: Optional[str] = None
    wa_location_link: Optional[str] = None


class InviteIn(BaseModel):
    interview_time: Optional[str] = None
    phone: Optional[str] = None


class TestIn(BaseModel):
    to: str


# ---- status -------------------------------------------------------------------

@app.get("/api/status")
def status():
    return {
        "model": screening.MODEL,
        "claude_configured": bool(os.environ.get("ANTHROPIC_API_KEY")),
        "job": jobs.state(),
    }


# ---- mailboxes (admin) -----------------------------------------------------

def _mailbox_out(m):
    m.pop("password_enc", None)
    m["active"] = bool(m["active"])
    return m


@app.get("/api/mailboxes")
def list_mailboxes():
    return [_mailbox_out(m) for m in db.rows("SELECT * FROM mailboxes ORDER BY name")]


@app.post("/api/mailboxes")
def create_mailbox(m: MailboxIn):
    if not m.password:
        raise HTTPException(400, "Password / app password is required.")
    mid = db.execute(
        """INSERT INTO mailboxes (name, email, imap_host, imap_port, username, password_enc, folder, lookback_days, active)
           VALUES (?,?,?,?,?,?,?,?,?) RETURNING id""",
        (m.name, m.email, m.imap_host, m.imap_port, m.username, db.encrypt(m.password), m.folder,
         m.lookback_days, int(m.active)),
    )
    return _mailbox_out(db.row("SELECT * FROM mailboxes WHERE id=?", (mid,)))


@app.put("/api/mailboxes/{mid}")
def update_mailbox(mid: int, m: MailboxIn):
    cur = db.row("SELECT * FROM mailboxes WHERE id=?", (mid,))
    if not cur:
        raise HTTPException(404)
    pw = db.encrypt(m.password) if m.password else cur["password_enc"]
    db.execute(
        """UPDATE mailboxes SET name=?, email=?, imap_host=?, imap_port=?, username=?, password_enc=?,
               folder=?, lookback_days=?, active=? WHERE id=?""",
        (m.name, m.email, m.imap_host, m.imap_port, m.username, pw, m.folder, m.lookback_days,
         int(m.active), mid),
    )
    return _mailbox_out(db.row("SELECT * FROM mailboxes WHERE id=?", (mid,)))


@app.delete("/api/mailboxes/{mid}")
def delete_mailbox(mid: int):
    db.execute("DELETE FROM mailboxes WHERE id=?", (mid,))
    return {"ok": True}


@app.post("/api/mailboxes/{mid}/test")
def test_mailbox(mid: int):
    m = db.row("SELECT * FROM mailboxes WHERE id=?", (mid,))
    if not m:
        raise HTTPException(404)
    try:
        n = mail.test_connection(m["imap_host"], m["imap_port"], m["username"], db.decrypt(m["password_enc"]), m["folder"])
        return {"ok": True, "message": f"Connected. {n} message(s) in {m['folder']}."}
    except Exception as e:
        return {"ok": False, "message": str(e)}


# ---- inbox viewer (every email, read live, nothing stored) -------------------

def _inbox(mid, fn, *args):
    m = db.row("SELECT * FROM mailboxes WHERE id=?", (mid,))
    if not m:
        raise HTTPException(404, "Mailbox not found.")
    try:
        out = fn(m, *args)
    except Exception as e:
        raise HTTPException(502, f"Could not read the mailbox: {str(e)[:300]}")
    if out is None:
        raise HTTPException(404, "This email or file is no longer in the mailbox.")
    return out


@app.get("/api/mailboxes/{mid}/messages")
def inbox_list(mid: int, page: int = 1, q: str = ""):
    return _inbox(mid, mail.list_messages, max(1, page), q)


@app.get("/api/mailboxes/{mid}/messages/{uid}")
def inbox_message(mid: int, uid: int):
    return _inbox(mid, mail.read_message, uid)


@app.get("/api/mailboxes/{mid}/messages/{uid}/files/{index}")
def inbox_file(mid: int, uid: int, index: int):
    name, data = _inbox(mid, mail.read_file, uid, index)
    return StreamingResponse(
        (data[i:i + 262144] for i in range(0, len(data), 262144)), media_type="application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}",
                 "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})


# ---- vacancies + scoring matrix (admin) -------------------------------------

def _save_criteria(vid, criteria):
    with db.connect() as c:
        c.execute("DELETE FROM criteria WHERE vacancy_id=?", (vid,))
        for i, cr in enumerate(criteria):
            c.execute(
                "INSERT INTO criteria (vacancy_id, name, weight, must_have, guidance, position) VALUES (?,?,?,?,?,?)",
                (vid, cr.name.strip(), cr.weight, int(cr.must_have), cr.guidance.strip(), i),
            )


def _clean_code(code):
    code = code.strip().upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{1,19}", code):
        raise HTTPException(400, "Job code must be 2-20 letters, numbers, '-' or '_' (e.g. CSA-01).")
    return code


@app.get("/api/vacancies")
def list_vacancies():
    vacs = db.rows("""
        SELECT v.*, m.name AS mailbox_name,
          (SELECT COUNT(*) FROM applications a WHERE a.vacancy_id=v.id) AS total,
          (SELECT COUNT(*) FROM applications a WHERE a.vacancy_id=v.id AND a.status IN ('new','screening')) AS pending,
          (SELECT COUNT(*) FROM applications a WHERE a.vacancy_id=v.id AND a.recommendation='shortlist') AS shortlist,
          (SELECT COUNT(*) FROM applications a WHERE a.vacancy_id=v.id AND a.decision='shortlisted') AS approved
        FROM vacancies v LEFT JOIN mailboxes m ON m.id=v.mailbox_id
        ORDER BY v.status DESC, v.code""")
    for v in vacs:
        v["criteria"] = db.rows("SELECT * FROM criteria WHERE vacancy_id=? ORDER BY position, id", (v["id"],))
    return vacs


@app.get("/api/vacancies/{vid}")
def get_vacancy(vid: int):
    v = db.vacancy_with_criteria(vid)
    if not v:
        raise HTTPException(404)
    return v


def _clean_link(link):
    try:
        return whatsapp.clean_link(link)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/vacancies")
def create_vacancy(v: VacancyIn):
    code = _clean_code(v.code)
    if db.row("SELECT 1 FROM vacancies WHERE code=?", (code,)):
        raise HTTPException(400, f"Job code {code} already exists.")
    vid = db.execute(
        "INSERT INTO vacancies (code, title, description, threshold, status, mailbox_id, interview_when, interview_where,"
        " booking_link, location_link) VALUES (?,?,?,?,?,?,?,?,?,?) RETURNING id",
        (code, v.title.strip(), v.description, v.threshold, v.status, v.mailbox_id,
         v.interview_when.strip(), v.interview_where.strip(), _clean_link(v.booking_link),
         _clean_link(v.location_link)),
    )
    _save_criteria(vid, v.criteria)
    return db.vacancy_with_criteria(vid)


@app.put("/api/vacancies/{vid}")
def update_vacancy(vid: int, v: VacancyIn):
    if not db.row("SELECT 1 FROM vacancies WHERE id=?", (vid,)):
        raise HTTPException(404)
    code = _clean_code(v.code)
    if db.row("SELECT 1 FROM vacancies WHERE code=? AND id<>?", (code, vid)):
        raise HTTPException(400, f"Job code {code} already exists.")
    db.execute(
        "UPDATE vacancies SET code=?, title=?, description=?, threshold=?, status=?, mailbox_id=?,"
        " interview_when=?, interview_where=?, booking_link=?, location_link=? WHERE id=?",
        (code, v.title.strip(), v.description, v.threshold, v.status, v.mailbox_id,
         v.interview_when.strip(), v.interview_where.strip(), _clean_link(v.booking_link),
         _clean_link(v.location_link), vid),
    )
    _save_criteria(vid, v.criteria)
    return db.vacancy_with_criteria(vid)


@app.delete("/api/vacancies/{vid}")
def delete_vacancy(vid: int):
    db.execute("DELETE FROM vacancies WHERE id=?", (vid,))
    return {"ok": True}


# ---- applications (front end) ----------------------------------------------

@app.get("/api/applications")
def list_applications(vacancy_id: Optional[int] = None, unassigned: bool = False,
                      recommendation: Optional[str] = None, status: Optional[str] = None,
                      decision: Optional[str] = None, q: Optional[str] = None):
    sql = """SELECT a.*, v.code AS vacancy_code, v.title AS vacancy_title FROM applications a
             LEFT JOIN vacancies v ON v.id=a.vacancy_id WHERE 1=1"""
    p = []
    if unassigned:
        sql += " AND a.vacancy_id IS NULL"
    elif vacancy_id:
        sql += " AND a.vacancy_id=?"
        p.append(vacancy_id)
    for col, val in (("recommendation", recommendation), ("status", status), ("decision", decision)):
        if val:
            sql += f" AND a.{col}=?"
            p.append(val)
    if q:
        sql += " AND (a.candidate_name ILIKE ? OR a.from_name ILIKE ? OR a.from_email ILIKE ? OR a.subject ILIKE ?)"
        p += [f"%{q}%"] * 4
    sql += " ORDER BY (a.score IS NULL), a.score DESC, a.received_at DESC"
    return [db.application_out(a) for a in db.rows(sql, p)]


@app.get("/api/applications/{aid}")
def get_application(aid: int):
    a = db.row("""SELECT a.*, v.code AS vacancy_code, v.title AS vacancy_title, v.threshold,
                         v.interview_when, v.interview_where, v.booking_link, v.location_link
                  FROM applications a LEFT JOIN vacancies v ON v.id=a.vacancy_id WHERE a.id=?""", (aid,))
    if not a:
        raise HTTPException(404)
    body = a.get("body_text")
    out = db.application_out(a)
    out["body_text"] = body
    return out


@app.patch("/api/applications/{aid}")
def patch_application(aid: int, p: AppPatch):
    a = db.row("SELECT * FROM applications WHERE id=?", (aid,))
    if not a:
        raise HTTPException(404)
    if p.decision is not None:
        if p.decision not in DECISIONS:
            raise HTTPException(400, "Invalid decision")
        db.execute("UPDATE applications SET decision=? WHERE id=?", (p.decision, aid))
    if p.notes is not None:
        db.execute("UPDATE applications SET notes=? WHERE id=?", (p.notes, aid))
    if p.candidate_phone is not None:
        db.execute("UPDATE applications SET candidate_phone=? WHERE id=?", (p.candidate_phone.strip(), aid))
    if p.interview_time is not None:
        db.execute("UPDATE applications SET interview_time=? WHERE id=?", (p.interview_time.strip(), aid))
    if p.vacancy_id is not None and p.vacancy_id != a["vacancy_id"]:
        # Moving to another vacancy means the old score no longer applies.
        db.execute("""UPDATE applications SET vacancy_id=?, status='new', score=NULL, recommendation=NULL,
                      must_haves_met=NULL, breakdown=NULL, summary=NULL, strengths=NULL, gaps=NULL
                      WHERE id=?""", (p.vacancy_id, aid))
    result = _auto_invite(a, p.decision)
    out = get_application(aid)
    if result:
        out["whatsapp_result"] = result
    return out


DECISIONS = ("pending", "shortlisted", "rejected")


def _auto_invite(before, decision):
    """Send the WhatsApp invite when a recruiter newly shortlists a candidate and auto-send is on.

    Returns None (nothing to do), "sent", or "not sent: <reason>".
    """
    if decision != "shortlisted" or before["decision"] == "shortlisted" or before.get("wa_message_id"):
        return None
    cfg = whatsapp.config()
    if not (cfg["configured"] and cfg["wa_auto_send"]):
        return None
    try:
        whatsapp.send_invite(before["id"])
        return "sent"
    except Exception as e:
        return f"not sent: {e}"


class BulkIn(BaseModel):
    ids: List[int]
    decision: str


@app.post("/api/applications/bulk")
def bulk_decision(b: BulkIn):
    """Shortlist, reject or reset several scored CVs at once."""
    if b.decision not in DECISIONS:
        raise HTTPException(400, "Invalid decision")
    if not b.ids or len(b.ids) > 500:
        raise HTTPException(400, "Select between 1 and 500 CVs.")
    changed, skipped, sent, failed = 0, 0, 0, []
    for aid in dict.fromkeys(b.ids):
        a = db.row("SELECT * FROM applications WHERE id=?", (aid,))
        if not a or a["status"] != "scored":
            skipped += 1
            continue
        db.execute("UPDATE applications SET decision=? WHERE id=?", (b.decision, aid))
        changed += 1
        res = _auto_invite(a, b.decision)
        if res == "sent":
            sent += 1
        elif res:
            failed.append({"id": aid, "name": a["candidate_name"] or a["from_name"] or a["attachment_name"],
                           "reason": res[len("not sent: "):]})
    return {"changed": changed, "skipped": skipped, "whatsapp_sent": sent, "whatsapp_failed": failed}


@app.delete("/api/applications/{aid}")
def delete_application(aid: int):
    # The CV file is deleted with it.
    db.execute("DELETE FROM applications WHERE id=?", (aid,))
    return {"ok": True}


@app.get("/api/applications/{aid}/file")
def application_file(aid: int):
    a = db.row("SELECT attachment_name, file_type FROM applications WHERE id=?", (aid,))
    data = db.cv_file(aid) if a else None
    if data is None:
        raise HTTPException(404)
    media = {"pdf": "application/pdf", "txt": "text/plain; charset=utf-8"}.get(a["file_type"], "application/octet-stream")
    disp = "inline" if a["file_type"] in ("pdf", "txt") else "attachment"
    # Sent in pieces, because Vercel limits ordinary responses to 4.5 MB.
    chunks = (data[i:i + 262144] for i in range(0, len(data), 262144))
    return StreamingResponse(chunks, media_type=media, headers={
        "Content-Disposition": f"{disp}; filename*=UTF-8''{quote(a['attachment_name'] or 'cv', safe='')}",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})


@app.post("/api/upload")
def upload(vacancy_id: Optional[int] = Form(None), files: List[UploadFile] = File(...)):
    added = 0
    for f in files:
        name = f.filename or "cv"
        ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
        ftype = mail.CV_EXTENSIONS.get(ext)
        if ftype not in ("pdf", "docx", "txt"):
            continue
        db.add_application(
            f.file.read(), vacancy_id=vacancy_id, source="upload", message_id="upload-" + uuid.uuid4().hex,
            attachment_name=name, received_at=datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"), file_type=ftype,
            status="new" if vacancy_id else "unassigned")
        added += 1
    return {"added": added}


def _start(fn):
    try:
        fn()
    except jobs.Busy as e:
        raise HTTPException(409, str(e))


@app.post("/api/fetch")
def fetch(screen_after: bool = False):
    if not db.row("SELECT 1 FROM mailboxes WHERE active=1"):
        raise HTTPException(400, "No active mailbox. Add one in Admin → Mailboxes.")
    _start(lambda: jobs.start_fetch(screen_after))
    return {"started": True}


@app.post("/api/screen")
def screen(s: ScreenIn):
    if s.ids:
        ids = s.ids
    else:
        states = ["new"] + (["error"] if s.include_errors else [])
        sql = f"SELECT id FROM applications WHERE status IN ({','.join('?' * len(states))})"
        p = list(states)
        if s.vacancy_id:
            sql += " AND vacancy_id=?"
            p.append(s.vacancy_id)
        ids = [r["id"] for r in db.rows(sql, p)]
        if s.auto_assign and not s.vacancy_id:
            ids += [r["id"] for r in db.rows("SELECT id FROM applications WHERE status='unassigned'")]
    if not ids:
        return {"started": False, "message": "No CVs waiting to be screened."}
    _start(lambda: jobs.start_screening(ids, s.auto_assign))
    return {"started": True, "count": len(ids)}


# ---- WhatsApp ----------------------------------------------------------------

@app.get("/api/whatsapp")
def get_whatsapp():
    return whatsapp.config()


@app.put("/api/whatsapp")
def put_whatsapp(w: WhatsAppIn):
    try:
        return whatsapp.save_config(w.dict())
    except ValueError as e:
        raise HTTPException(400, str(e))


def _wa_call(fn):
    try:
        return fn()
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, str(e))


@app.post("/api/whatsapp/check")
def check_whatsapp():
    """Confirm the number and token work by reading the number's details from Meta."""
    return _wa_call(whatsapp.check_connection)


@app.post("/api/whatsapp/template/submit")
def submit_whatsapp_template():
    """Send the edited message to Meta for approval."""
    return _wa_call(whatsapp.submit_template)


@app.post("/api/whatsapp/template/refresh")
def refresh_whatsapp_template():
    return _wa_call(whatsapp.refresh_template_status)


@app.get("/api/whatsapp/templates")
def list_whatsapp_templates():
    return whatsapp.library()


@app.post("/api/whatsapp/templates/{tid}/use")
def use_whatsapp_template(tid: int):
    return _wa_call(lambda: whatsapp.use_template(tid))


@app.delete("/api/whatsapp/templates/{tid}")
def delete_whatsapp_template(tid: int):
    _wa_call(lambda: whatsapp.delete_template(tid))
    return {"ok": True}


@app.post("/api/whatsapp/test")
def test_whatsapp(t: TestIn):
    to = whatsapp.normalize_phone(t.to, whatsapp.config()["wa_country_code"])
    if not to:
        raise HTTPException(400, "That doesn't look like a valid phone number.")
    try:
        mid = whatsapp.send_template(to, {"name": "Test Candidate", "job": "Test Role", "date_time": "Monday 10:00 am", "place": "Activ8 Asia office"})
        return {"ok": True, "message": f"Test invite sent to +{to}.", "id": mid}
    except Exception as e:
        return {"ok": False, "message": str(e)}


@app.post("/api/applications/{aid}/whatsapp")
def send_whatsapp(aid: int, inv: InviteIn):
    if not db.row("SELECT 1 FROM applications WHERE id=?", (aid,)):
        raise HTTPException(404)
    try:
        whatsapp.send_invite(aid, inv.interview_time, inv.phone)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, str(e))
    return get_application(aid)


@app.get("/api/whatsapp/webhook")
def wa_verify(request: Request):
    q = request.query_params
    if q.get("hub.mode") == "subscribe" and secrets.compare_digest(q.get("hub.verify_token", ""), whatsapp.config()["wa_verify_token"]):
        return Response(q.get("hub.challenge", ""), media_type="text/plain")
    raise HTTPException(403)


@app.post("/api/whatsapp/webhook")
async def wa_webhook(request: Request):
    body = await request.body()
    if not whatsapp.verify_signature(body, request.headers.get("x-hub-signature-256", "")):
        raise HTTPException(403)
    try:
        import json as _json
        whatsapp.handle_webhook(_json.loads(body or b"{}"))
    except Exception:
        pass  # always 200 so Meta doesn't keep retrying
    return {"ok": True}


@app.get("/api/job")
def get_job():
    return jobs.state()


@app.post("/api/job/step")
def job_step():
    """Do one piece of the running job (one CV or one mailbox). The open page calls this repeatedly."""
    worked = jobs.step()
    return {"worked": worked, "job": jobs.state()}


@app.get("/api/cron")
def cron(request: Request):
    """Scheduled inbox check, called by Vercel (see vercel.json)."""
    sent = request.headers.get("authorization", "")
    if not CRON_SECRET or not secrets.compare_digest(sent.encode(), f"Bearer {CRON_SECRET}".encode()):
        raise HTTPException(401)
    jobs.run_scheduled()
    return {"ok": True, "message": jobs.state()["message"]}


@app.get("/api/export.csv")
def export_csv(vacancy_id: int, only: Optional[str] = None):
    v = db.row("SELECT * FROM vacancies WHERE id=?", (vacancy_id,))
    if not v:
        raise HTTPException(404)
    sql = "SELECT * FROM applications WHERE vacancy_id=? AND status='scored'"
    p = [vacancy_id]
    if only == "shortlisted":
        sql += " AND decision='shortlisted'"
    sql += " ORDER BY score DESC"
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Rank", "Name", "Email", "Phone", "Score", "Must-haves met", "AI recommendation",
                "Decision", "Summary", "Strengths", "Gaps", "Notes", "Received", "CV file"])
    for i, a in enumerate(db.rows(sql, p), 1):
        a = db.application_out(a)
        w.writerow([i, a["candidate_name"], a["candidate_email"], a["candidate_phone"], a["score"],
                    "Yes" if a["must_haves_met"] else "No", a["recommendation"], a["decision"], a["summary"],
                    "; ".join(a["strengths"]), "; ".join(a["gaps"]), a["notes"], a["received_at"],
                    a["attachment_name"]])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{v["code"]}-shortlist.csv"'})


# ---- static front end ------------------------------------------------------

@app.get("/")
def root():
    return RedirectResponse("/static/index.html")


@app.get("/admin")
def admin():
    return RedirectResponse("/static/admin.html")


@app.get("/static/{name}")
def page_file(name: str):
    if name not in PAGE_FILES:
        raise HTTPException(404)
    return Response((HERE / name).read_bytes(), media_type=PAGE_FILES[name], headers={"Cache-Control": "no-cache"})


@app.exception_handler(Exception)
async def unhandled(request, exc):
    return JSONResponse(status_code=500, content={"detail": str(exc)})
