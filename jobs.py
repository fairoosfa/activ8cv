"""Background work without background threads.

Vercel may stop a function as soon as it has answered, so work is kept as a list in the database
and done one item at a time by step(): one mailbox, or one CV. The open Screening page calls step()
until the list is empty, and the scheduled check does the same. If a step is cut off, its item is
picked up again after STALE_SECONDS, so nothing is lost when a page is closed or a function stops.
"""
import os
import time
from concurrent.futures import ThreadPoolExecutor

import db, mail, screening

WORKERS = max(1, int(os.environ.get("SCREEN_WORKERS") or 3))   # CVs scored at the same time
STALE_SECONDS = 330     # a little over Vercel's 300-second limit
MAX_ATTEMPTS = 3


class Busy(Exception):
    pass


def state():
    s = db.row("SELECT running, kind, total, done, failed, message, finished_at FROM job_state WHERE id=1")
    s["running"] = bool(s["running"])
    return s


def _fill(c, kind, item_kind, ids, message, auto_assign=False, then_screen=False):
    c.execute("DELETE FROM job_items")
    for i in dict.fromkeys(ids):
        c.execute("INSERT INTO job_items (kind, ref_id, auto_assign) VALUES (?,?,?)", (item_kind, i, int(auto_assign)))
    c.execute("UPDATE job_state SET running=1, kind=?, total=?, done=0, failed=0, added=0, errors='', message=?,"
              " then_screen=?, finished_at=NULL WHERE id=1",
              (kind, len(set(ids)), message, int(then_screen)))


def _lock(c):
    return c.execute("SELECT * FROM job_state WHERE id=1 FOR UPDATE").fetchone()


def _start(*args, **kw):
    with db.connect() as c:
        if _lock(c)["running"]:
            raise Busy("Another job is already running. Wait for it to finish.")
        _fill(c, *args, **kw)


def start_screening(ids, auto_assign):
    _start("screen", "cv", ids, f"Screening {len(set(ids))} CV(s)…", auto_assign=auto_assign)


def start_fetch(then_screen=False):
    ids = [r["id"] for r in db.rows("SELECT id FROM mailboxes WHERE active=1 ORDER BY id")]
    if ids:
        _start("fetch", "mailbox", ids, "Checking mailboxes…", then_screen=then_screen)


def _finish_if_empty(c):
    """Close the job, or move on from checking mailboxes to scoring what they contained."""
    if c.execute("SELECT 1 FROM job_items LIMIT 1").fetchone():
        return
    s = c.execute("SELECT * FROM job_state WHERE id=1").fetchone()
    if s["kind"] == "fetch":
        msg = f"Found {s['added']} new CV(s)" + (" · " + s["errors"] if s["errors"] else "")
        if s["then_screen"]:
            # CVs the AI already couldn't place are left for a person, not paid for again every time.
            ids = [r["id"] for r in c.execute(
                "SELECT id FROM applications WHERE status='new' OR (status='unassigned' AND classify_tried=0)"
                " ORDER BY id").fetchall()]
            if ids:
                _fill(c, "screen", "cv", ids, f"{msg}. Screening {len(ids)} CV(s)…", auto_assign=True)
                return
    else:
        msg = f"Screened {s['done'] - s['failed']} CV(s)" + (f", {s['failed']} failed" if s["failed"] else "")
    c.execute("UPDATE job_state SET running=0, message=?, finished_at=? WHERE id=1", (msg, time.time()))


def _claim():
    """Take the next item, or None if there is nothing to take right now."""
    now = time.time()
    with db.connect() as c:
        if not _lock(c)["running"]:
            return None
        dead = c.execute("DELETE FROM job_items WHERE claimed_at < ? AND attempts >= ? RETURNING kind, ref_id",
                         (now - STALE_SECONDS, MAX_ATTEMPTS)).fetchall()
        for d in dead:
            if d["kind"] == "cv":
                c.execute("UPDATE applications SET status='error', error='Screening kept timing out. Try again.'"
                          " WHERE id=?", (d["ref_id"],))
            c.execute("UPDATE job_state SET done=done+1, failed=failed+1 WHERE id=1")
        if dead:
            _finish_if_empty(c)
        active = c.execute("SELECT COUNT(*) AS n FROM job_items WHERE claimed_at >= ?", (now - STALE_SECONDS,)).fetchone()
        if active["n"] >= WORKERS:
            return None
        return c.execute(
            "UPDATE job_items SET claimed_at=?, attempts=attempts+1 WHERE id ="
            " (SELECT id FROM job_items WHERE claimed_at IS NULL OR claimed_at < ? ORDER BY id LIMIT 1)"
            " RETURNING *", (now, now - STALE_SECONDS)).fetchone()


def _done(item, failed=False, added=0, error=""):
    with db.connect() as c:
        _lock(c)
        # Only the current holder may close an item, so a late finisher can't count it twice.
        gone = c.execute("DELETE FROM job_items WHERE id=? AND attempts=? RETURNING id",
                         (item["id"], item["attempts"])).fetchone()
        if not gone:
            return
        c.execute("UPDATE job_state SET done=done+1, failed=failed+?, added=added+?,"
                  " errors=CASE WHEN ?='' THEN errors WHEN errors='' THEN ? ELSE errors || '; ' || ? END WHERE id=1",
                  (int(failed), added, error, error, error))
        _finish_if_empty(c)


def _screen_cv(app_id, auto_assign):
    a = db.row("SELECT vacancy_id FROM applications WHERE id=?", (app_id,))
    if not a:
        return   # deleted while waiting
    if not a["vacancy_id"]:
        if not auto_assign:
            return
        vid = screening.classify(app_id)
        if not vid:
            db.execute("UPDATE applications SET status='unassigned', error=NULL, classify_tried=1 WHERE id=?", (app_id,))
            return
        db.execute("UPDATE applications SET vacancy_id=? WHERE id=?", (vid, app_id))
    db.execute("UPDATE applications SET status='screening', error=NULL WHERE id=?", (app_id,))
    screening.screen(app_id)


def step():
    """Do one item of the current job. Returns False when there was nothing to pick up."""
    item = _claim()
    if not item:
        return False
    if item["kind"] == "mailbox":
        box = db.row("SELECT * FROM mailboxes WHERE id=?", (item["ref_id"],))
        if not box:
            _done(item)
            return True
        try:
            added, complete = mail.fetch_mailbox(box)
        except Exception as e:
            _done(item, failed=True, error=f"{box['name']}: {e}"[:300])
            return True
        if complete:
            _done(item, added=added)
        else:   # big mailbox: put it back and carry on in the next step
            with db.connect() as c:
                c.execute("UPDATE job_state SET added=added+? WHERE id=1", (added,))
                c.execute("UPDATE job_items SET claimed_at=NULL, attempts=0 WHERE id=? AND attempts=?",
                          (item["id"], item["attempts"]))
        return True
    try:
        _screen_cv(item["ref_id"], item["auto_assign"])
        _done(item)
    except Exception as e:  # keep going with the other CVs
        db.execute("UPDATE applications SET status='error', error=? WHERE id=?", (str(e)[:500], item["ref_id"]))
        _done(item, failed=True)
    return True


def run_scheduled(start_until=150):
    """Finish any unfinished job, then check the mailboxes and score new CVs.

    New items are only started in the first `start_until` seconds. Whatever is left stays on the list
    for the next scheduled check or the next time someone opens the Screening page.
    """
    stop_at = time.monotonic() + start_until

    def work():
        while time.monotonic() < stop_at and state()["running"]:
            if not step():
                time.sleep(2)

    def drain():
        with ThreadPoolExecutor(WORKERS) as pool:
            for f in [pool.submit(work) for _ in range(WORKERS)]:
                f.result()

    drain()
    if time.monotonic() < stop_at:
        try:
            start_fetch(then_screen=True)
        except Busy:
            pass
        drain()
