"""Read CV emails from IMAP mailboxes (Gmail, Outlook/Office 365, cPanel, etc.).

The mailbox is opened read-only and messages are fetched with BODY.PEEK, so nothing
is marked as read or moved. Each (Message-ID, attachment) pair is stored once.
"""
import email
import hashlib
import html
import imaplib
import re
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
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
                markup = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
                return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", markup)).strip()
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


# ---- inbox viewer ----------------------------------------------------------
# Shows every email live from the mailbox. Nothing is stored, and the mailbox is opened read-only.

PAGE_SIZE = 50
MAX_MESSAGE_BYTES = 30 * 1024 * 1024


@contextmanager
def _open(mailbox):
    conn = imaplib.IMAP4_SSL(mailbox["imap_host"], int(mailbox["imap_port"]), timeout=30)
    try:
        conn.login(mailbox["username"], db.decrypt(mailbox["password_enc"]))
        typ, data = conn.select(_quote(mailbox["folder"]), readonly=True)
        if typ != "OK":
            raise RuntimeError(f"Folder '{mailbox['folder']}' not found")
        yield conn, int(data[0] or 0)
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def _search(conn, q):
    """Message numbers whose sender or subject contains q, oldest first."""
    q = re.sub(r"[\x00-\x1f\x7f]+", " ", q).strip()[:200]
    if q.isascii():
        term = '"' + q.replace("\\", "\\\\").replace('"', '\\"') + '"'
        typ, data = conn.search(None, "OR", "FROM", term, "SUBJECT", term)
    else:   # non-English text has to be sent separately, one field at a time
        conn.literal = q.encode("utf-8")
        typ, data = conn.search("UTF-8", "SUBJECT")
    if typ != "OK":
        raise RuntimeError("The mail server could not run this search.")
    return [int(n) for n in data[0].split()] if data and data[0] else []


def _sent_at(msg):
    try:
        d = parsedate_to_datetime(msg.get("Date"))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).isoformat()
    except Exception:
        return ""


def list_messages(mailbox, page=1, q=""):
    """One page of emails, newest first."""
    with _open(mailbox) as (conn, count):
        if q.strip():
            nums = _search(conn, q)
            total = len(nums)
            wanted = nums[::-1][(page - 1) * PAGE_SIZE:page * PAGE_SIZE]
        else:
            total = count
            top = count - (page - 1) * PAGE_SIZE
            wanted = list(range(top, max(0, top - PAGE_SIZE), -1))
        found = {}
        if wanted:
            typ, data = conn.fetch(",".join(map(str, wanted)),
                                   "(UID FLAGS BODYSTRUCTURE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            if typ != "OK":
                raise RuntimeError("The mail server did not return the emails.")
            num = None
            for part in data or []:
                text, literal = part if isinstance(part, tuple) else (part or b"", b"")
                start = re.match(rb"(\d+) \(", text)
                if start:
                    num = int(start.group(1))
                    found[num] = {"info": b"", "head": b""}
                if num is None:
                    continue
                if b"HEADER.FIELDS" in text[-90:].upper() and literal:
                    found[num]["head"] = literal
                    literal = b""
                found[num]["info"] += text + literal
    out = []
    for n in wanted:
        m = found.get(n)
        uid = re.search(rb"\bUID (\d+)", m["info"]) if m else None
        if not uid:
            continue
        head = email.message_from_bytes(m["head"])
        name, addr = parseaddr(_decode(head.get("From")))
        info = m["info"].lower()
        flags = re.search(rb"flags \(([^)]*)\)", info)
        out.append({
            "uid": int(uid.group(1)), "from_name": name, "from_email": addr,
            "subject": _decode(head.get("Subject")), "date": _sent_at(head),
            "unread": b"\\seen" not in (flags.group(1) if flags else b""),
            "attachment": b'"attachment"' in info or b'"filename' in info,
            "cv": bool(re.search(rb'\.(pdf|docx?|rtf|txt)(\?=)?"', info)),
        })
    return {"total": total, "page": page, "pages": max(1, -(-total // PAGE_SIZE)), "messages": out}


def _fetch_message(mailbox, uid):
    with _open(mailbox) as (conn, _):
        typ, data = conn.uid("FETCH", str(int(uid)), "(RFC822.SIZE)")
        first = next((d for d in data or [] if d), None)
        size = re.search(rb"RFC822\.SIZE (\d+)", first if isinstance(first, bytes) else b"")
        if typ != "OK" or not size:
            return None
        if int(size.group(1)) > MAX_MESSAGE_BYTES:
            raise RuntimeError("This email is too large to open here. Open it in webmail.")
        typ, data = conn.uid("FETCH", str(int(uid)), "(BODY.PEEK[])")
        raw = next((d[1] for d in data or [] if isinstance(d, tuple)), None)
        return email.message_from_bytes(raw) if typ == "OK" and raw else None


def _files(msg):
    """(filename, part) for every attached file, in a fixed order."""
    out = []
    for part in msg.walk():
        name = _decode(part.get_filename())
        if name and not part.is_multipart():
            out.append((re.sub(r"[\x00-\x1f/\\]+", "_", name), part))
    return out


def _part_text(part):
    data = part.get_payload(decode=True) or b""
    try:
        return data.decode(part.get_content_charset() or "utf-8", "replace")
    except LookupError:
        return data.decode("utf-8", "replace")


def _readable(msg):
    """The email as plain text. HTML is never passed to the browser, so it can't run or track."""
    parts = [p for p in msg.walk() if not p.get_filename()]
    plain = "\n".join(_part_text(p) for p in parts if p.get_content_type() == "text/plain").strip()
    if plain:
        return plain
    text = "\n".join(_part_text(p) for p in parts if p.get_content_type() == "text/html")
    text = re.sub(r"(?is)<(style|script|head|title)\b.*?</\1>|<!--.*?-->", " ", text)
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h[1-6]|table)>", "\n", text)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text)).replace("\xa0", " ")
    text = "\n".join(re.sub(r" +", " ", line).strip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def read_message(mailbox, uid):
    msg = _fetch_message(mailbox, uid)
    if msg is None:
        return None
    name, addr = parseaddr(_decode(msg.get("From")))
    return {
        "uid": uid, "from_name": name, "from_email": addr, "to": _decode(msg.get("To")),
        "cc": _decode(msg.get("Cc")), "subject": _decode(msg.get("Subject")), "date": _sent_at(msg),
        "body": _readable(msg)[:200000],
        "files": [{"index": i, "name": n, "size": len(p.get_payload(decode=True) or b"")}
                  for i, (n, p) in enumerate(_files(msg))],
    }


def read_file(mailbox, uid, index):
    msg = _fetch_message(mailbox, uid)
    files = _files(msg) if msg is not None else []
    if not 0 <= index < len(files):
        return None
    name, part = files[index]
    return name, part.get_payload(decode=True) or b""
