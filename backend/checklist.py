"""Checklists and deadlines: what each person must provide for an application, and by when.

Made when an announcement is read on My forms (backend/forms.py). First comes the standard NIH list (no AI,
straight away), then whatever extra documents the Form Builder found in the announcement, each with its quote.
Items are ticked off automatically when the matching document is uploaded or the person's form is submitted,
or by hand ("Mark done"). There's no SPS sign-off per item: the PI sends the whole application to SPS.

Deadlines: the sponsor's due date from the announcement, SPS's internal deadline (SPS_BUSINESS_DAYS business
days earlier), and a team deadline for everyone else's items (TEAM_DAYS_BEFORE_SPS days before SPS's).
"""
import re
import sys
from datetime import date, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile

from . import db
from .collaboration import (_activity, _notify, _now, _read_upload, _user_can_access, current_user,
                            store_new_document)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "judge"))
import doc_catalog  # noqa: E402

router = APIRouter(prefix="/api/checklist", tags=["checklist"])
SPS_BUSINESS_DAYS = 5      # UConn Health SPS wants the application this many business days before the sponsor's due date
TEAM_DAYS_BEFORE_SPS = 7   # team members' items are due this many days before the SPS deadline


# ============================================================================ dates

def _nth_weekday(year, month, weekday, n):
    """n-th weekday (Mon=0) of a month; n=-1 for the last one."""
    if n > 0:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    last = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _observed(day):
    """A holiday on Saturday is observed on Friday, on Sunday on Monday."""
    return day - timedelta(days=1) if day.weekday() == 5 else day + timedelta(days=1) if day.weekday() == 6 else day


def holidays(year):
    """US federal holidays (as observed). The office is closed, so they don't count as business days."""
    return {_observed(date(year, 1, 1)), _nth_weekday(year, 1, 0, 3), _nth_weekday(year, 2, 0, 3),
            _nth_weekday(year, 5, 0, -1), _observed(date(year, 6, 19)), _observed(date(year, 7, 4)),
            _nth_weekday(year, 9, 0, 1), _nth_weekday(year, 10, 0, 2), _observed(date(year, 11, 11)),
            _nth_weekday(year, 11, 3, 4), _observed(date(year, 12, 25)),
            _observed(date(year + 1, 1, 1))}   # next New Year's Day can be observed on Dec 31


def business_days_before(day, n):
    """n business days before day: weekends and US federal holidays are skipped."""
    while n > 0:
        day -= timedelta(days=1)
        if day.weekday() < 5 and day not in holidays(day.year):
            n -= 1
    return day


def set_dates(con, application_id, opportunity_id, sponsor_due):
    """Store the sponsor's due date and SPS's internal deadline for an application."""
    try:
        due = date.fromisoformat(str(sponsor_due))
    except (TypeError, ValueError):
        return None
    sps = business_days_before(due, SPS_BUSINESS_DAYS)
    for kind, day, title in (("sponsor_due", due, f"{opportunity_id or 'Sponsor'} due date"),
                             ("sps_internal", sps, f"Due to SPS ({SPS_BUSINESS_DAYS} business days before the sponsor)")):
        con.execute("""INSERT INTO application_dates(application_id,kind,date,title,opportunity_id) VALUES(?,?,?,?,?)
                       ON CONFLICT(application_id,kind) DO UPDATE SET date=excluded.date, title=excluded.title,
                       opportunity_id=excluded.opportunity_id""",
                    (application_id, kind, day.isoformat(), title, opportunity_id))
    return sps


def dates(con, application_id):
    return {r["kind"]: r["date"] for r in con.execute(
        "SELECT kind, date FROM application_dates WHERE application_id=?", (application_id,))}


def team_due(con, application_id):
    """When team members' items and forms are due: a week before SPS's deadline (None if unknown)."""
    sps = dates(con, application_id).get("sps_internal")
    return (date.fromisoformat(sps) - timedelta(days=TEAM_DAYS_BEFORE_SPS)).isoformat() if sps else None


# ============================================================================ making the checklist

def _outside(person):
    inst = (person.get("institution") or "").lower()
    return bool(inst) and "uconn" not in inst


def build(con, user, application_id, opportunity_id, meta, documents=()):
    """Create or refresh the application's checklist. Done items stay done; to-do items that no longer apply
    are removed. Returns the number of items."""
    from .forms import people_on_application
    app = con.execute("SELECT * FROM applications WHERE id=?", (application_id,)).fetchone()
    owner = con.execute("SELECT id, display_name FROM users WHERE id=?", (app["owner_user_id"],)).fetchone()
    people, _ = people_on_application(con, application_id)
    if meta.get("due_date"):
        set_dates(con, application_id, opportunity_id, meta["due_date"])
    found = {d["doc_key"]: d for d in documents}
    is_nih = meta.get("agency") == "NIH" or bool(re.match(r"(RFA|PAR|PAS|PA|NOT|OTA)-", str(opportunity_id or "")))
    pis = [p for p in people if p["role"] == "PI"]
    key_people = [p for p in people if p["role"] in ("PI", "Co-Investigator")]
    cois = [p for p in people if p["role"] == "Co-Investigator"]
    outside = [p for p in people if _outside(p)]
    pi_due = dates(con, application_id).get("sps_internal")
    others_due = team_due(con, application_id)
    wanted = set()
    for key in doc_catalog.ORDER:
        d = doc_catalog.DOCS[key]
        when = d["when"]
        include = ((when == "nih" and (is_nih or key == "team_form")) or (when == "announcement" and key in found)
                   or (when == "multi_pi" and len(pis) > 1) or (when == "outside" and outside)
                   or (when == "coi" and cois))
        if not include:
            continue
        who = {"pi": [None], "each_key": key_people, "each_pi": pis, "outside": outside, "everyone": people,
               "each_coi": cois}[d["who"]]
        source = "announcement" if key in found else "team" if when in ("multi_pi", "outside", "coi") else "nih"
        quote = found.get(key, {}).get("source_quote")
        pages = found.get(key, {}).get("page_limit") or d.get("page_limit")
        if key == "research_strategy" and meta.get("research_strategy_pages"):
            pages = meta["research_strategy_pages"]
        for person in who:
            if person is None:                     # the application as a whole: the contact PI prepares it
                name, user_id, role, due = "", owner["id"], "PI", pi_due
            else:
                name, user_id, role = person["name"] or "", person["user_id"], person["role"]
                due = pi_due if user_id == owner["id"] else others_due
            wanted.add((key, name))
            con.execute(
                """INSERT INTO requirement_items(application_id,opportunity_id,doc_key,title,person_name,user_id,team_role,
                   source,source_quote,page_limit,due_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(application_id,doc_key,person_name) DO UPDATE SET opportunity_id=excluded.opportunity_id,
                   title=excluded.title, user_id=excluded.user_id, team_role=excluded.team_role, source=excluded.source,
                   source_quote=excluded.source_quote, page_limit=excluded.page_limit, due_at=excluded.due_at""",
                (application_id, opportunity_id, key, d["title"], name, user_id, role, source, quote, pages, due, _now()))
    for row in con.execute("SELECT id, doc_key, person_name FROM requirement_items WHERE application_id=? AND status='To do'",
                           (application_id,)).fetchall():
        if (row["doc_key"], row["person_name"]) not in wanted:
            con.execute("DELETE FROM requirement_items WHERE id=?", (row["id"],))
    # Forms already submitted for this application count straight away.
    for r in con.execute("""SELECT fa.user_id FROM form_assignments fa WHERE fa.application_id=? AND fa.status='Submitted'""",
                         (application_id,)).fetchall():
        on_form_submitted(con, r["user_id"], application_id)
    _activity(con, user["id"], application_id, None, "checklist_updated", {"opportunity_id": opportunity_id})
    return con.execute("SELECT COUNT(*) FROM requirement_items WHERE application_id=?", (application_id,)).fetchone()[0]


# ============================================================================ ticking items off

def refresh(con, user, application_id):
    """Rebuild the checklist after the team changed, from what the last build saved (the announcement isn't
    read again). An application with no checklist yet gets the standard NIH one. Returns the number of items."""
    rows = con.execute("SELECT * FROM requirement_items WHERE application_id=?", (application_id,)).fetchall()
    if not rows:   # no announcement read yet: start from the standard NIH list, so new team members get their items
        return build(con, user, application_id, None, {"agency": "NIH"})
    opportunity_id = next((r["opportunity_id"] for r in rows if r["opportunity_id"]), None)
    nih = any(r["source"] == "nih" and r["doc_key"] != "team_form" for r in rows) or \
        bool(re.match(r"(RFA|PAR|PAS|PA|NOT|OTA)-", str(opportunity_id or "")))
    meta = {"agency": "NIH"} if nih else {}
    pages = next((r["page_limit"] for r in rows if r["doc_key"] == "research_strategy" and r["page_limit"]), None)
    if pages:
        meta["research_strategy_pages"] = pages
    documents = {r["doc_key"]: {"doc_key": r["doc_key"], "source_quote": r["source_quote"], "page_limit": r["page_limit"]}
                 for r in rows if r["source"] == "announcement"}
    return build(con, user, application_id, opportunity_id, meta, list(documents.values()))


def _tick(con, item_id, user_id, document_id=None):
    con.execute("UPDATE requirement_items SET status='Done', done_by=?, done_at=?, document_id=COALESCE(?, document_id) "
                "WHERE id=?", (user_id, _now(), document_id, item_id))


def on_document(con, user, application_id, document_id):
    """A file was uploaded: tick the open items it completes. The uploader's own items, items for the whole
    application (if the uploader is the PI or SPS), and other people's items when their name is on the file."""
    doc = con.execute("""SELECT d.name, d.category, v.original_name FROM documents d LEFT JOIN document_versions v
                         ON v.document_id=d.id AND v.version=d.current_version WHERE d.id=?""", (document_id,)).fetchone()
    app = con.execute("SELECT owner_user_id FROM applications WHERE id=?", (application_id,)).fetchone()
    if not doc or not app:
        return
    text = f"{doc['name']} {doc['category']} {doc['original_name'] or ''}".lower()
    manager = user["role"] == "sps" or user["id"] == app["owner_user_id"]
    items = [i for i in con.execute("SELECT * FROM requirement_items WHERE application_id=? AND status='To do'",
                                    (application_id,)).fetchall() if doc_catalog.matches(i["doc_key"], text)]
    named = [i for i in items if i["person_name"] and _last_name(i["person_name"]) in text]
    if named:      # "Biosketch - Rossi": it's Rossi's, whoever uploads it (the PI, SPS, or Rossi)
        chosen = [i for i in named if manager or i["user_id"] == user["id"]]
    else:          # no name on it: the uploader's own item, or the application's item if the PI/SPS uploads it
        chosen = [i for i in items if i["user_id"] == user["id"] or (not i["person_name"] and manager)]
    for item in chosen:
        _tick(con, item["id"], user["id"], document_id)


def _last_name(name):
    parts = [p for p in re.split(r"[\s.,]+", name.lower()) if p and p not in ("dr", "prof", "phd", "md")]
    return parts[-1] if parts and len(parts[-1]) > 2 else "\0"


def on_form_submitted(con, user_id, application_id):
    con.execute("""UPDATE requirement_items SET status='Done', done_by=?, done_at=? WHERE application_id=?
                   AND doc_key='team_form' AND user_id=? AND status='To do'""", (user_id, _now(), application_id, user_id))


# ============================================================================ routes

def _item(con, item_id):
    row = con.execute("""SELECT ri.*, a.owner_user_id, a.title AS application_title FROM requirement_items ri
                         JOIN applications a ON a.id=ri.application_id WHERE ri.id=?""", (item_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Checklist item not found")
    return row


def _may_change(user, row):
    if user["role"] == "guest" and row["application_id"] != user.get("session_application_id"):
        raise HTTPException(403, "This guest session is limited to another application")
    if row["user_id"] == user["id"] or user["role"] == "sps" or (user["role"] != "guest" and row["owner_user_id"] == user["id"]):
        return
    raise HTTPException(403, "This item belongs to someone else")


def _out(row):
    d = doc_catalog.DOCS.get(row["doc_key"], {})
    keys = row.keys()
    return {"id": row["id"], "application_id": row["application_id"],
            "application_title": row["application_title"] if "application_title" in keys else None,
            "opportunity_id": row["opportunity_id"], "doc_key": row["doc_key"], "title": row["title"],
            "person_name": row["person_name"] or None, "user_id": row["user_id"], "team_role": row["team_role"],
            "for_whole_application": not row["person_name"], "source": row["source"],
            "source_quote": row["source_quote"], "page_limit": row["page_limit"], "due_at": row["due_at"],
            "status": row["status"], "done_at": row["done_at"], "is_form": row["doc_key"] == "team_form",
            "provided_by": d.get("who"),
            "document": ({"id": row["document_id"], "name": row["doc_name"], "version": row["doc_version"],
                          "is_pdf": str(row["doc_file"] or "").lower().endswith(".pdf")}
                         if "doc_name" in keys and row["document_id"] else None)}


ITEM_SQL = """SELECT ri.*, a.title AS application_title, d.name AS doc_name, d.current_version AS doc_version,
                     v.original_name AS doc_file
              FROM requirement_items ri JOIN applications a ON a.id=ri.application_id
              LEFT JOIN documents d ON d.id=ri.document_id
              LEFT JOIN document_versions v ON v.document_id=d.id AND v.version=d.current_version"""
ORDER = " ORDER BY ri.application_id, ri.status='Done', ri.due_at IS NULL, ri.due_at, ri.id"


@router.get("/mine")
def mine(user=Depends(current_user)):
    """My own checklist items, in every application I'm on (guests: only their application)."""
    sql, params = ITEM_SQL + " WHERE ri.user_id=? AND ri.application_id NOT IN (SELECT application_id FROM application_archive)", [user["id"]]
    if user["role"] == "guest":
        sql += " AND ri.application_id=?"
        params.append(user.get("session_application_id"))
    with db.db() as con:
        return [_out(r) for r in con.execute(sql + ORDER, params)]


@router.get("/applications/{application_id}")
def application_items(application_id: str, user=Depends(current_user)):
    """The whole team's checklist for one application (PI owner and SPS)."""
    with db.db() as con:
        app = _user_can_access(con, user, application_id)
        if not (user["role"] == "sps" or (user["role"] != "guest" and app["owner_user_id"] == user["id"])):
            raise HTTPException(403, "Only the application's PI or SPS can see the whole checklist")
        items = [_out(r) for r in con.execute(ITEM_SQL + " WHERE ri.application_id=?" + ORDER, (application_id,))]
        return {"application": {"id": app["id"], "title": app["title"], "status": app["status"]},
                "dates": dates(con, application_id), "items": items}


@router.post("/items/{item_id}/done")
def mark_done(item_id: int, user=Depends(current_user)):
    with db.db() as con:
        row = _item(con, item_id)
        _may_change(user, row)
        _tick(con, item_id, user["id"])
        _activity(con, user["id"], row["application_id"], row["document_id"], "checklist_item_done", {"item": row["title"]})
    return {"ok": True, "status": "Done"}


@router.post("/items/{item_id}/undo")
def mark_not_done(item_id: int, user=Depends(current_user)):
    with db.db() as con:
        row = _item(con, item_id)
        _may_change(user, row)
        con.execute("UPDATE requirement_items SET status='To do', done_by=NULL, done_at=NULL WHERE id=?", (item_id,))
    return {"ok": True, "status": "To do"}


@router.post("/items/{item_id}/upload")
async def upload_for_item(item_id: int, file: UploadFile = File(...), user=Depends(current_user)):
    """Upload the file for one item. Its owner may do this even as a guest: it's their own part."""
    suffix, content, content_type = await _read_upload(file)
    with db.db() as con:
        row = _item(con, item_id)
        _may_change(user, row)
        name = row["title"] + (f" - {row['person_name']}" if row["person_name"] else "")
        document_id = store_new_document(con, user, row["application_id"], name[:200], row["title"][:80],
                                         file.filename, suffix, content, content_type)
        _tick(con, item_id, user["id"], document_id)
    return {"ok": True, "document_id": document_id, "status": "Done"}


@router.get("/deadlines")
def deadlines(user=Depends(current_user)):
    """Everything with a date for the calendar. kind: sub (sponsor), rev (SPS), frm (my items and forms),
    col (my team's items, for the PI). Document assignments with a due date aren't repeated here: the page lists
    them under "My contribution deadlines"."""
    out = []
    with db.db() as con:
        if user["role"] == "sps":
            apps = [r["id"] for r in con.execute("SELECT id FROM applications")]
        elif user["role"] == "guest":
            apps = []
        else:
            apps = [r["id"] for r in con.execute("SELECT id FROM applications WHERE owner_user_id=?", (user["id"],))]
        for app_id in apps:
            for r in con.execute("SELECT * FROM application_dates WHERE application_id=?", (app_id,)):
                out.append({"date": r["date"], "kind": "sub" if r["kind"] == "sponsor_due" else "rev",
                            "application_id": app_id, "title": r["title"]})
            for r in con.execute("""SELECT due_at, COUNT(*) AS n FROM requirement_items WHERE application_id=?
                                    AND status='To do' AND due_at IS NOT NULL AND (user_id IS NULL OR user_id<>?)
                                    GROUP BY due_at""", (app_id, user["id"])):
                out.append({"date": r["due_at"], "kind": "col", "application_id": app_id,
                            "title": f"Team items due ({r['n']} still open)"})
        guest_app = user.get("session_application_id") if user["role"] == "guest" else None
        rows = con.execute("SELECT application_id, due_at, COUNT(*) AS n, MIN(title) AS one FROM requirement_items "
                           "WHERE user_id=? AND status='To do' AND due_at IS NOT NULL"
                           + (" AND application_id=?" if guest_app else "") + " GROUP BY application_id, due_at",
                           (user["id"], guest_app) if guest_app else (user["id"],)).fetchall()
        out += [{"date": r["due_at"], "kind": "frm", "application_id": r["application_id"],
                 "title": r["one"] if r["n"] == 1 else f"Your checklist: {r['n']} items due"} for r in rows]
        rows = con.execute("""SELECT fa.application_id, ft.title, fa.due_at FROM form_assignments fa JOIN form_templates ft
                              ON ft.id=fa.template_id WHERE fa.user_id=? AND fa.status<>'Submitted' AND fa.due_at IS NOT NULL"""
                           + (" AND fa.application_id=?" if guest_app else ""),
                           (user["id"], guest_app) if guest_app else (user["id"],)).fetchall()
        out += [{"date": r["due_at"], "kind": "frm", "application_id": r["application_id"], "title": f"Form: {r['title']}"}
                for r in rows]
        archived = {r[0] for r in con.execute("SELECT application_id FROM application_archive")}
    return sorted((o for o in out if o["application_id"] not in archived), key=lambda x: x["date"])


@router.post("/applications/{application_id}/send-to-sps")
def send_to_sps(application_id: str, user=Depends(current_user)):
    """The PI sends the whole application to SPS for review (no per-item SPS sign-off)."""
    with db.db() as con:
        app = _user_can_access(con, user, application_id)
        if user["role"] == "guest" or app["owner_user_id"] != user["id"]:
            raise HTTPException(403, "Only the application's PI can send it to SPS")
        if app["status"] in ("In review by SPS", "Approved"):
            raise HTTPException(409, f"This application is already {app['status'].lower()}.")
        open_items = con.execute("SELECT COUNT(*) FROM requirement_items WHERE application_id=? AND status='To do'",
                                 (application_id,)).fetchone()[0]
        con.execute("UPDATE applications SET status='In review by SPS', updated_at=? WHERE id=?", (_now(), application_id))
        _activity(con, user["id"], application_id, None, "application_sent_to_sps", {"open_items": open_items})
        for staff in con.execute("SELECT id FROM users WHERE role='sps' AND active=1"):
            _notify(con, staff["id"], "application_sent_to_sps",
                    f"{user['display_name']} sent {application_id} for SPS review"
                    + (f" ({open_items} checklist items still open)." if open_items else "."))
    return {"ok": True, "status": "In review by SPS", "open_items": open_items}
