"""Interview invites over the WhatsApp Business Platform (Cloud API).

A business may only start a WhatsApp conversation with a message template Meta has approved.
Recruiters edit the template text in Admin using friendly placeholders:
  {name} candidate name   {job} job title   {date_time} interview date and time   {place} place or link
  {booking_link} booking page where the candidate picks a free slot themselves
  {address} office address
  {location_link} map link to the interview location (e.g. a Google Maps share link)
Place and booking link come from the vacancy, or from the defaults in Admin → WhatsApp when the
vacancy leaves them blank. These are values, not wording, so changing them needs no new Meta approval.
The app turns these into Meta's {{1}}, {{2}}... (numbered by first appearance), submits the text to
Meta for approval, and once approved switches sending over to it. Until then the last approved
template keeps being used, so invites never stop going out while an edit is under review.
"""
import json
import hashlib
import hmac
import os
import re
import secrets
from datetime import datetime

import httpx

import db

API_BASE = os.environ.get("WHATSAPP_API_BASE", "https://graph.facebook.com")

BOOKING_TEXT = (
    "Hi {name}, thank you for applying for the {job} role at Activ8 Asia. "
    "We would like to invite you for an interview. Please choose a time that suits you here: {booking_link} "
    "We look forward to meeting you!"
)
DEFAULT_TEXT = (
    "Hi {name}, thank you for applying for the {job} role at Activ8 Asia. "
    "We would like to invite you for an interview on {date_time} at {place}. "
    "Please reply YES to confirm, or CHANGE if you need another time."
)
VARIABLES = {"name": "candidate name", "job": "job title", "date_time": "interview date and time",
             "place": "interview place or link", "booking_link": "booking link", "address": "office address",
             "location_link": "location (map) link"}
EXAMPLE = {"name": "Nimal Perera", "job": "Customer Support Agent", "date_time": "Mon 5 Jan, 10:00 am",
           "place": "Activ8 Asia, Colombo 03", "booking_link": "https://calendar.app.google/AbCdEf123",
           "location_link": "https://maps.app.goo.gl/AbCdEf123",
           "address": "No. 10, Galle Road, Colombo 03"}

DEFAULTS = {
    "wa_business_number": "",
    "wa_phone_number_id": "",
    "wa_template": "interview_invite",
    "wa_lang": "en",
    "wa_country_code": "94",
    "wa_auto_send": "0",   # off until someone switches it on in Admin
    "wa_graph_version": "v23.0",
    "wa_param_count": "4",   # "0" = a template with no variables (e.g. Meta's hello_world, for testing)
    "wa_waba_id": "",        # WhatsApp Business Account ID, needed to submit templates to Meta
    "wa_template_text": DEFAULT_TEXT,     # what recruiters edit
    "wa_active_text": "",                 # text of the approved template used for sending
    "wa_pending_name": "", "wa_pending_id": "", "wa_pending_text": "",
    "wa_pending_status": "", "wa_pending_reason": "",
    "wa_template_version": "0",
    # Message details: defaults used in every invite (a vacancy can set its own place and link)
    "wa_address": "", "wa_place": "", "wa_booking_link": "", "wa_location_link": "",
}
# Settings only the app itself changes (never from the Admin form).
INTERNAL = {"wa_active_text", "wa_pending_name", "wa_pending_id", "wa_pending_text",
            "wa_pending_status", "wa_pending_reason", "wa_template_version"}


def template_vars(text):
    """Placeholders in order of first appearance, e.g. ['name', 'job', 'date_time', 'place']."""
    seen = []
    for v in re.findall(r"\{(\w+)\}", text or ""):
        if v in VARIABLES and v not in seen:
            seen.append(v)
    return seen


def to_meta(text):
    """'Hi {name} ... {job}' -> 'Hi {{1}} ... {{2}}' plus the variable order."""
    order = template_vars(text)
    out = re.sub(r"\{(\w+)\}", lambda m: "{{%d}}" % (order.index(m.group(1)) + 1) if m.group(1) in order else m.group(0), text)
    return out, order


def clean_link(link):
    """Booking pages (Google Calendar appointment schedule, Microsoft Bookings, Calendly...) must be https."""
    from urllib.parse import urlparse
    link = (link or "").strip()
    if not link:
        return ""
    if "://" not in link:
        link = "https://" + link
    u = urlparse(link)
    if u.scheme != "https" or "." not in u.netloc or " " in link or len(link) > 300:
        raise ValueError("Links must be a full https:// web address, e.g. https://maps.app.goo.gl/...")
    return link


def validate_text(text):
    text = (text or "").strip()
    if not text:
        raise ValueError("The message can't be empty.")
    if len(text) > 1024:
        raise ValueError(f"The message is {len(text)} characters. WhatsApp allows at most 1024.")
    unknown = sorted({v for v in re.findall(r"\{(\w*)\}", text) if v not in VARIABLES})
    if unknown:
        raise ValueError("Unknown placeholder: " + ", ".join("{" + u + "}" for u in unknown)
                         + ". Use {name}, {job}, {date_time}, {place}, {booking_link}, {address} or {location_link}.")
    if re.match(r"^\{\w+\}", text) or re.search(r"\{\w+\}[\s.!?]*$", text):
        raise ValueError("WhatsApp doesn't allow the message to start or end with a placeholder. Add some words before or after it.")
    if "{{" in text or "}}" in text:
        raise ValueError("Use {name}, {job}, {date_time} and {place}, not {{1}}-style numbers.")
    return text


def active_text(cfg=None):
    cfg = cfg or db.get_settings(DEFAULTS)
    # Until a template is approved through the app, assume the one set up by hand in Meta
    # uses the default wording (as the README describes), not whatever is being edited.
    return cfg["wa_active_text"] or DEFAULT_TEXT


def config():
    cfg = db.get_settings(DEFAULTS)
    cfg["wa_auto_send"] = cfg["wa_auto_send"] == "1"
    cfg["has_token"] = bool(db.get_setting("wa_token_enc"))
    cfg["has_app_secret"] = bool(db.get_setting("wa_app_secret_enc"))
    cfg["configured"] = bool(cfg["wa_phone_number_id"] and cfg["has_token"] and cfg["wa_template"])
    verify = db.get_setting("wa_verify_token")
    if not verify:
        verify = secrets.token_urlsafe(18)
        db.set_setting("wa_verify_token", verify)
    cfg["wa_verify_token"] = verify
    cfg["active_text"] = active_text(cfg)
    cfg["text_changed"] = cfg["wa_template_text"].strip() != cfg["active_text"].strip()
    cfg["variables"] = VARIABLES
    cfg["default_text"] = DEFAULT_TEXT
    cfg["booking_text"] = BOOKING_TEXT
    cfg["sample_template"] = to_meta(cfg["wa_template_text"])[0]   # Meta-style text, for manual setup
    cfg["can_submit"] = bool(cfg["wa_waba_id"] and cfg["has_token"])
    return cfg


def save_config(values):
    for k in ("wa_booking_link", "wa_location_link"):
        if values.get(k) is not None:
            values[k] = clean_link(values[k])
    if values.get("wa_template_text") is not None:
        values["wa_template_text"] = validate_text(values["wa_template_text"])
    for k in DEFAULTS:
        if k in INTERNAL:
            continue
        if k in values and values[k] is not None:
            v = values[k]
            db.set_setting(k, ("1" if v else "0") if isinstance(v, bool) else str(v).strip())
    if values.get("wa_token"):
        db.set_setting("wa_token_enc", db.encrypt(values["wa_token"].strip()))
    if values.get("wa_app_secret"):
        db.set_setting("wa_app_secret_enc", db.encrypt(values["wa_app_secret"].strip()))
    return config()


def normalize_phone(raw, country_code="94"):
    """'077 123 4567' -> '94771234567'. Returns None if it can't be a valid number."""
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if raw.strip().startswith("00"):
        digits = digits[2:]
    elif digits.startswith("0"):
        digits = country_code + digits[1:]
    elif not raw.strip().startswith("+") and len(digits) <= 9:
        digits = country_code + digits
    return digits if 10 <= len(digits) <= 15 else None


def _token():
    enc = db.get_setting("wa_token_enc")
    if not enc:
        raise RuntimeError("WhatsApp is not set up. Add the access token in Admin → WhatsApp.")
    return db.decrypt(enc)


def _graph(method, path, **kw):
    cfg = db.get_settings(DEFAULTS)
    url = f"{API_BASE}/{cfg['wa_graph_version']}/{path}"
    fn = httpx.post if method == "POST" else httpx.get
    r = fn(url, headers={"Authorization": f"Bearer {_token()}"}, timeout=30, **kw)
    data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code >= 400:
        err = data.get("error", {})
        detail = (err.get("error_user_msg") or err.get("error_data", {}).get("details")
                  or err.get("message") or r.text[:200])
        raise RuntimeError(detail)
    return data


def check_connection():
    """Read the phone number's details from Meta (sends no message)."""
    cfg = config()
    if not (cfg["wa_phone_number_id"] and cfg["has_token"]):
        raise ValueError("Enter the Phone number ID and access token first.")
    d = _graph("GET", cfg["wa_phone_number_id"],
               params={"fields": "display_phone_number,verified_name,quality_rating,code_verification_status"})
    out = {"number": d.get("display_phone_number"), "name": d.get("verified_name"),
           "quality": d.get("quality_rating"), "verification": d.get("code_verification_status")}
    if cfg["wa_waba_id"]:
        t = _graph("GET", f"{cfg['wa_waba_id']}/message_templates", params={"fields": "name,status,language", "limit": 100})
        out["templates"] = [{"name": x.get("name"), "status": x.get("status"), "language": x.get("language")}
                            for x in t.get("data", [])]
    return out


def submit_template():
    """Send the edited text to Meta for approval as a new Utility template."""
    cfg = config()
    if not cfg["wa_waba_id"]:
        raise ValueError("Enter the WhatsApp Business Account ID first (Meta → WhatsApp → API setup).")
    text = validate_text(cfg["wa_template_text"])
    _seed_library()
    meta_text, order = to_meta(text)
    base = re.sub(r"_v\d+$", "", cfg["wa_template"]) if cfg["wa_template"] != "hello_world" else "interview_invite"
    base = re.sub(r"[^a-z0-9_]", "_", base.lower()) or "interview_invite"
    version = int(cfg["wa_template_version"] or 0)
    body = {"type": "BODY", "text": meta_text}
    if order:
        body["example"] = {"body_text": [[EXAMPLE[v] for v in order]]}
    last = None
    for _ in range(5):   # names can't be reused on Meta, so step to the next free version
        version += 1
        name = base if version == 1 else f"{base}_v{version}"
        try:
            d = _graph("POST", f"{cfg['wa_waba_id']}/message_templates", json={
                "name": name, "language": cfg["wa_lang"], "category": "UTILITY", "components": [body]})
            break
        except RuntimeError as e:
            last = e
            if "already" not in str(e).lower() and "exist" not in str(e).lower():
                raise RuntimeError(f"Meta didn't accept the template: {e}")
    else:
        raise RuntimeError(f"Meta didn't accept the template: {last}")
    db.execute("INSERT INTO wa_templates (name, meta_id, lang, text, status) VALUES (?,?,?,?,?)",
               (name, d.get("id", ""), cfg["wa_lang"], text, (d.get("status") or "PENDING").upper()))
    for k, v in (("wa_template_version", str(version)), ("wa_pending_name", name), ("wa_pending_id", d.get("id", "")),
                 ("wa_pending_text", text), ("wa_pending_status", (d.get("status") or "PENDING").upper()),
                 ("wa_pending_reason", "")):
        db.set_setting(k, v)
    if (d.get("status") or "").upper() == "APPROVED":
        _promote()
    return config()


def _promote():
    db.set_setting("wa_template", db.get_setting("wa_pending_name"))
    db.set_setting("wa_active_text", db.get_setting("wa_pending_text"))
    db.set_setting("wa_param_count", str(len(template_vars(db.get_setting("wa_pending_text")))))


def refresh_template_status():
    """Ask Meta whether the submitted template was approved; switch over to it if so."""
    _refresh_library()
    pid = db.get_setting("wa_pending_id")
    if not pid or db.get_setting("wa_pending_status") in ("APPROVED", "REJECTED"):
        return config()
    d = _graph("GET", pid, params={"fields": "name,status,rejected_reason"})
    status = (d.get("status") or "").upper()
    db.set_setting("wa_pending_status", status)
    reason = d.get("rejected_reason")
    db.set_setting("wa_pending_reason", "" if not reason or reason == "NONE" else str(reason))
    if status == "APPROVED":
        _promote()
    return config()


# ---- saved templates: every message sent to Meta is kept, so an approved one can be reused later ----

def _seed_library():
    """Fill the library once from what was submitted before it existed."""
    if db.row("SELECT 1 FROM wa_templates LIMIT 1"):
        return
    cfg = db.get_settings(DEFAULTS)
    if cfg["wa_active_text"] and cfg["wa_template"] not in ("", "hello_world"):
        db.execute("INSERT INTO wa_templates (name, lang, text, status) VALUES (?,?,?, 'APPROVED')",
                   (cfg["wa_template"], cfg["wa_lang"], cfg["wa_active_text"]))
    if cfg["wa_pending_name"] and cfg["wa_pending_text"] and cfg["wa_pending_name"] != cfg["wa_template"]:
        db.execute("INSERT INTO wa_templates (name, meta_id, lang, text, status, reason) VALUES (?,?,?,?,?,?)",
                   (cfg["wa_pending_name"], cfg["wa_pending_id"], cfg["wa_lang"], cfg["wa_pending_text"],
                    cfg["wa_pending_status"] or "PENDING", cfg["wa_pending_reason"]))


def _refresh_library():
    _seed_library()
    for t in db.rows("SELECT id, meta_id FROM wa_templates WHERE status NOT IN ('APPROVED','REJECTED') AND meta_id != ''"):
        try:
            d = _graph("GET", t["meta_id"], params={"fields": "name,status,rejected_reason"})
        except Exception:
            continue
        reason = d.get("rejected_reason")
        db.execute("UPDATE wa_templates SET status=?, reason=? WHERE id=?",
                   ((d.get("status") or "PENDING").upper(), "" if not reason or reason == "NONE" else str(reason), t["id"]))


def library():
    _seed_library()
    cur = db.get_setting("wa_template", DEFAULTS["wa_template"])
    out = []
    for t in db.rows("SELECT * FROM wa_templates ORDER BY created_at DESC, id DESC"):
        t = dict(t)
        t["in_use"] = t["name"] == cur
        t["fields"] = template_vars(t["text"])
        out.append(t)
    return out


def use_template(tid):
    """Switch invites to an already-approved template from the library (no new approval needed)."""
    t = db.row("SELECT * FROM wa_templates WHERE id=?", (tid,))
    if not t:
        raise ValueError("That template no longer exists.")
    if t["status"] != "APPROVED":
        raise ValueError(f"'{t['name']}' isn't approved by Meta yet ({t['status'].lower()}). Only approved templates can be used.")
    db.set_setting("wa_template", t["name"])
    db.set_setting("wa_lang", t["lang"])
    db.set_setting("wa_active_text", t["text"])
    db.set_setting("wa_param_count", str(len(template_vars(t["text"]))))
    db.set_setting("wa_template_text", t["text"])
    return config()


def delete_template(tid):
    """Remove from this app's list only; the template stays on Meta."""
    t = db.row("SELECT name FROM wa_templates WHERE id=?", (tid,))
    if t and t["name"] == db.get_setting("wa_template"):
        raise ValueError("This template is in use. Switch to another one first.")
    db.execute("DELETE FROM wa_templates WHERE id=?", (tid,))


def send_template(to, params):
    cfg = config()
    if not cfg["configured"]:
        raise RuntimeError("WhatsApp is not set up yet. Complete Admin → WhatsApp first.")
    template = {"name": cfg["wa_template"], "language": {"code": cfg["wa_lang"]}}
    if cfg["wa_param_count"] != "0":
        # params is {variable: value}; send them in the order the approved template numbers them
        order = template_vars(cfg["active_text"])
        values = [params[v] for v in order] if isinstance(params, dict) else list(params)
        if values:
            template["components"] = [{
                "type": "body",
                "parameters": [{"type": "text", "text": str(p)} for p in values],
            }]
    payload = {"messaging_product": "whatsapp", "to": to, "type": "template", "template": template}
    try:
        data = _graph("POST", f"{cfg['wa_phone_number_id']}/messages", json=payload)
    except RuntimeError as e:
        raise RuntimeError(f"WhatsApp refused the message: {e}")
    return data.get("messages", [{}])[0].get("id", "")


def fill(text, values):
    return re.sub(r"\{(\w+)\}", lambda m: str(values.get(m.group(1), m.group(0))), text or "")


def invite_params(app, vacancy, interview_time=None):
    values = {
        "name": (app.get("candidate_name") or app.get("from_name") or "").strip(),
        "job": vacancy["title"],
        "date_time": (interview_time or app.get("interview_time") or vacancy.get("interview_when") or "").strip(),
    }
    cfg = config()
    values["place"] = (vacancy.get("interview_where") or "").strip() or cfg["wa_place"]
    values["booking_link"] = (vacancy.get("booking_link") or "").strip() or cfg["wa_booking_link"]
    values["address"] = cfg["wa_address"]
    values["location_link"] = (vacancy.get("location_link") or "").strip() or cfg["wa_location_link"]
    used = template_vars(cfg["active_text"]) if cfg["wa_param_count"] != "0" else []
    missing = [VARIABLES[v] for v in used if not values[v]]
    if missing:
        raise ValueError("Add the " + " and ".join(missing) + " before sending the invite"
                         + (" (Admin → WhatsApp invites → Message details, or on the vacancy)."
                            if any(v in used and not values[v] for v in ("booking_link", "place", "address", "location_link")) else "."))
    return values


def send_invite(app_id, interview_time=None, phone=None):
    app = db.row("SELECT * FROM applications WHERE id = ?", (app_id,))
    vacancy = db.row("SELECT * FROM vacancies WHERE id = ?", (app["vacancy_id"],)) if app else None
    if not vacancy:
        raise ValueError("This CV is not linked to a vacancy.")
    to = normalize_phone(phone or app.get("candidate_phone"), config()["wa_country_code"])
    if not to:
        raise ValueError("No valid phone number for this candidate. Add one before sending.")
    params = invite_params(app, vacancy, interview_time)
    try:
        mid = send_template(to, params)
    except Exception as e:
        db.execute("UPDATE applications SET wa_status='failed', wa_error=?, wa_to=? WHERE id=?",
                   (str(e)[:500], to, app_id))
        raise
    db.execute(
        """UPDATE applications SET wa_status='sent', wa_message_id=?, wa_sent_at=?, wa_error=NULL,
               wa_to=?, interview_time=?, wa_reply=NULL WHERE id=?""",
        (mid, datetime.utcnow().isoformat(), to, params["date_time"] or None, app_id),
    )
    return mid


def verify_signature(body: bytes, header: str) -> bool:
    enc = db.get_setting("wa_app_secret_enc")
    if not enc:
        return False  # this address is public, so nothing is accepted until the App secret is saved
    expected = "sha256=" + hmac.new(db.decrypt(enc).encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header or "")


ORDER = {"sent": 1, "delivered": 2, "read": 3, "failed": 4}


def handle_webhook(payload):
    """Update delivery status and capture the candidate's reply."""
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            for st in value.get("statuses", []):
                a = db.row("SELECT id, wa_status FROM applications WHERE wa_message_id=?", (st.get("id"),))
                new = st.get("status")
                if a and new in ORDER and ORDER[new] > ORDER.get(a["wa_status"] or "", 0):
                    err = "; ".join(e.get("title", "") for e in st.get("errors", [])) or None
                    db.execute("UPDATE applications SET wa_status=?, wa_error=COALESCE(?, wa_error) WHERE id=?",
                               (new, err, a["id"]))
            for msg in value.get("messages", []):
                text = (msg.get("text") or {}).get("body") or (msg.get("button") or {}).get("text") or f"[{msg.get('type')}]"
                a = db.row("SELECT id FROM applications WHERE wa_to=? AND wa_message_id IS NOT NULL "
                           "ORDER BY wa_sent_at DESC LIMIT 1", (msg.get("from"),))
                if a:
                    db.execute("UPDATE applications SET wa_reply=? WHERE id=?", (text[:500], a["id"]))
