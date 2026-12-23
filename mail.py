"""Read CV emails from IMAP mailboxes (Gmail, Outlook/Office 365, cPanel, etc.).

The mailbox is opened read-only and messages are fetched with BODY.PEEK, so nothing
is marked as read or moved. Each (Message-ID, attachment) pair is stored once.
"""
import email
import hashlib
import imaplib
import re
import time
from datetime import datetime, timedelta
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime

import db

CV_EXTENSIONS = {".pdf": "pdf", ".docx": "docx", ".txt": "txt", ".doc": "doc", ".rtf": "rtf"}
MAX_ATTACHMENT_BYTES = 15 * 1024 * 1024


def _decode(value):
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _body_text(msg):
    for part in msg.walk():
        if part.get_content_type() == "text/plain" and not part.get_filename():
            try:
                return part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
            except Exception:
                continue
    for part in msg.walk():
        if part.get_content_type() == "text/html" and not part.get_filename():
            try:
                html = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
                return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()
            except Exception:
                continue
    return ""


def cv_attachments(msg):
    """Yield (filename, file_type, bytes) for each CV-like attachment."""
    for part in msg.walk():
        filename = _decode(part.get_filename())
        if not filename:
            continue
        ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in CV_EXTENSIONS:
            continue
        data = part.get_payload(decode=True) or b""
        if 0 < len(data) <= MAX_ATTACHMENT_BYTES:
            yield filename, CV_EXTENSIONS[ext], data


def match_vacancy(subject, body, mailbox_id):
    """Match an email to an open vacancy by job code in the subject (or body).

    Falls back to the mailbox's only open vacancy when exactly one is linked to it.
    Returns a vacancy id or None (unassigned).
    """
    open_vacs = db.rows("SELECT id, code, mailbox_id FROM vacancies WHERE status = 'open'")
    for text in (subject or "", (body or "")[:2000]):
        for v in sorted(open_vacs, key=lambda v: -len(v["code"])):
            if re.search(r"(?<![A-Za-z0-9])" + re.escape(v["code"]) + r"(?![A-Za-z0-9])", text, re.I):
                return v["id"]
    linked = [v for v in open_vacs if v["mailbox_id"] == mailbox_id]
    if mailbox_id and len(linked) == 1:
        return linked[0]["id"]
    return None


def store_message(raw_bytes, mailbox_id=None):
    """Parse one raw email and store each CV attachment as an application. Returns count added."""
    msg = email.message_from_bytes(raw_bytes)
    message_id = (msg.get("Message-ID") or "").strip() or "no-id-" + hashlib.sha256(raw_bytes).hexdigest()
    subject = _decode(msg.get("Subject"))
    from_name, from_email = parseaddr(_decode(msg.get("From")))
    try:
        received = parsedate_to_datetime(msg.get("Date")).isoformat()
    except Exception:
        received = datetime.utcnow().isoformat()
    body = _body_text(msg)[:5000]
    vacancy_id = match_vacancy(subject, body, mailbox_id)

    added = 0
    for filename, ftype, data in cv_attachments(msg):
        status = "new" if vacancy_id else "unassigned"
        if ftype in ("doc", "rtf"):
            status, err = "error", f"{ftype.upper()} files are not supported. Ask the candidate for PDF or DOCX."
        else:
            err = None
        if db.add_application(
            data, vacancy_id=vacancy_id, mailbox_id=mailbox_id, source="email", message_id=message_id,
            attachment_name=filename, from_name=from_name, from_email=from_email, subject=subject,
            body_text=body, received_at=received, file_type=ftype, status=status, error=err,
        ):
            added += 1
    db.execute("INSERT INTO seen_messages (message_id) VALUES (?) ON CONFLICT DO NOTHING", (message_id,))
    return added


def test_connection(host, port, username, password, folder="INBOX"):
    conn = imaplib.IMAP4_SSL(host, int(port), timeout=30)
    try:
        conn.login(username, password)
        typ, data = conn.select(_quote(folder), readonly=True)
        if typ != "OK":
            raise RuntimeError(f"Folder '{folder}' not found")
        return int(data[0])
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def _quote(folder):
    return '"' + folder.replace('"', '\\"') + '"'


def _unseen(conn, ids):
    """Message numbers not stored yet, found from the Message-ID headers in batches."""
    out = []
    for i in range(0, len(ids), 200):
        chunk = ids[i:i + 200]
        found = {}
        typ, data = conn.fetch(b",".join(chunk).decode(), "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
        for part in data or []:
            if isinstance(part, tuple):
                mid = (email.message_from_bytes(part[1]).get("Message-ID") or "").strip()
                found[part[0].split()[0]] = mid
        mids = [m for m in found.values() if m]
        seen = {r["message_id"] for r in
                db.rows("SELECT message_id FROM seen_messages WHERE message_id = ANY(?)", (mids,))} if mids else set()
        out += [n for n in chunk if not found.get(n) or found[n] not in seen]
    return out


def fetch_mailbox(mailbox, budget=180):
    """Fetch new CV emails from one mailbox, stopping after about `budget` seconds.

    Returns (number of new applications, True if everything was read). Emails already stored are
    skipped, so calling it again carries on where it stopped.
    """
    stop_at = time.monotonic() + budget
    password = db.decrypt(mailbox["password_enc"])
    since = (datetime.utcnow() - timedelta(days=int(mailbox["lookback_days"]))).strftime("%d-%b-%Y")
    added, complete, conn = 0, True, None
    try:
        conn = imaplib.IMAP4_SSL(mailbox["imap_host"], int(mailbox["imap_port"]), timeout=30)
        conn.login(mailbox["username"], password)
        typ, _ = conn.select(_quote(mailbox["folder"]), readonly=True)
        if typ != "OK":
            raise RuntimeError(f"Folder '{mailbox['folder']}' not found")
        typ, data = conn.search(None, "SINCE", since)
        ids = data[0].split() if data and data[0] else []
        for num in _unseen(conn, ids):
            if time.monotonic() > stop_at:
                complete = False
                break
            typ, msg_data = conn.fetch(num.decode(), "(BODY.PEEK[])")
            if typ == "OK" and msg_data and isinstance(msg_data[0], tuple):
                added += store_message(msg_data[0][1], mailbox["id"])
        db.execute(
            "UPDATE mailboxes SET last_checked = datetime('now'), last_error = NULL WHERE id = ?",
            (mailbox["id"],),
        )
    except Exception as e:
        db.execute(
            "UPDATE mailboxes SET last_checked = datetime('now'), last_error = ? WHERE id = ?",
            (str(e)[:500], mailbox["id"]),
        )
        raise
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    return added, complete
