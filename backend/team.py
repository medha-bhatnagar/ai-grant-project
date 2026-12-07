"""Applications page: start an application from its funding announcement, and manage its team.

The team list is the one in the grants database (Mongo `grants.team`), the same list the chat assistant and the
Collaboration page use: adding goes through the Judge's own `add_team_member` (same checks), removing through
`remove_team_member`. People are chosen from `people.json`, like in the chat. Routes are under /api/forms.
"""
import re

from fastapi import APIRouter, BackgroundTasks, Body, Depends, File, Form, HTTPException, UploadFile

from . import db
from . import forms
from .checklist import dates as checklist_dates, refresh as refresh_checklist, team_due
from .collaboration import _activity, _now, current_user

router = APIRouter(prefix="/api/forms", tags=["applications"])
judge_engine = forms.judge_engine
form_builder = forms.form_builder
FIRST_NEW_ID = 101          # new applications are SAMPLE-101, SAMPLE-102, … (Charlie's demo data uses SAMPLE-001..005)
UNREADABLE = "The grant team list can't be read"


def _investigator(user):
    if user["role"] == "guest":
        raise HTTPException(403, "Guests can't manage applications")


def _clean_title(title, opportunity_id):
    title = re.sub(r"^\s*(RFA|PAR|PAS|PA|NOT)-[A-Z0-9-]+\s*[:\-–]\s*", "", title or "", flags=re.I)
    title = re.sub(r"\s*\((?:[^()]*clinical trials?[^()]*)\)\s*$", "", title, flags=re.I).strip()
    return title[:200] or opportunity_id or "New application"


def _next_id(con):
    nums = [int(m.group(1)) for (i,) in con.execute("SELECT id FROM applications").fetchall()
            if (m := re.fullmatch(r"SAMPLE-(\d+)", i))]
    return f"SAMPLE-{max([FIRST_NEW_ID - 1, *nums]) + 1:03d}"


def _directory_entry(login_id):
    return next((p for p in judge_engine.load_people() if login_id and p.get("login_id") == login_id), None)


def _team_call(fn, *args):
    """Run one of the Judge's team functions; its 'ERROR: …' strings become plain HTTP errors."""
    try:
        out = fn(*args)
    except Exception as e:   # mongosh missing or not reachable (e.g. on a laptop without the grants database)
        print(f"team: {fn.__name__} failed: {e}", flush=True)
        raise HTTPException(503, "The grant team list can't be changed right now. It works on the university server.")
    if out.startswith("ERROR:"):
        msg = out[6:].strip()
        if msg.startswith("couldn't save") or msg.startswith("Refusing"):
            print(f"team: {fn.__name__}: {msg}", flush=True)
            raise HTTPException(503, "The grant team list can't be changed right now. It works on the university server.")
        raise HTTPException(422, msg)
    return out


# ============================================================================ people to choose from

@router.get("/people")
def people(q: str = "", user=Depends(current_user)):
    """People in the people file (people.json), for the Add a person search."""
    _investigator(user)
    words = [w for w in re.split(r"\s+", q.lower().replace("dr.", "")) if w]
    out = []
    for p in judge_engine.load_people():
        text = " ".join(str(p.get(f, "")) for f in ("name", "email", "department", "institution", "title")).lower()
        if all(w in text for w in words):
            out.append({k: p.get(k) for k in ("id", "name", "title", "department", "institution", "can_be_pi")})
    return out[:25]


# ============================================================================ the Applications list

def _opportunity(con, application_id):
    row = con.execute("SELECT opportunity_id FROM application_dates WHERE application_id=? AND opportunity_id IS NOT NULL "
                      "LIMIT 1", (application_id,)).fetchone() or \
        con.execute("SELECT opportunity_id FROM requirement_items WHERE application_id=? AND opportunity_id IS NOT NULL "
                    "LIMIT 1", (application_id,)).fetchone() or \
        con.execute("SELECT opportunity_id FROM form_templates WHERE application_id=? AND status<>'retired' "
                    "ORDER BY id DESC LIMIT 1", (application_id,)).fetchone()
    return row["opportunity_id"] if row else None


def _questions(con, application_id, opportunity_id):
    """The form the team answers: the one made from this application's announcement, else a ready-made one
    for the same announcement."""
    return con.execute("""SELECT * FROM form_templates WHERE kind='announcement' AND status<>'retired'
                          AND (application_id=? OR (source='manual' AND status='approved' AND opportunity_id=?))
                          ORDER BY application_id IS NULL, status='approved' DESC, id DESC LIMIT 1""",
                       (application_id, opportunity_id or "")).fetchone()


STATUS = {"Submitted": "answered", "In progress": "started", "Not started": "not_started"}


def _page(con, user, app):
    application_id = app["id"]
    opp = _opportunity(con, application_id)
    team, note = forms.people_on_application(con, application_id)
    tpl = _questions(con, application_id, opp)
    assigned = {}
    if tpl:
        for r in con.execute("SELECT id, user_id, status FROM form_assignments WHERE template_id=? AND application_id=?",
                             (tpl["id"], application_id)):
            assigned[r["user_id"]] = r
    out = []
    for p in team:
        a = assigned.get(p["user_id"]) if p["user_id"] else None
        status = (STATUS.get(a["status"], "not_started") if a else "not_sent" if p["user_id"] else "needs_account")
        out.append({**p, "status": status, "assignment_id": a["id"] if a else None,
                    "is_owner": p["user_id"] == app["owner_user_id"]})
    run = con.execute("SELECT id, status, error FROM agent_runs WHERE application_id=? ORDER BY id DESC LIMIT 1",
                      (application_id,)).fetchone()
    d = checklist_dates(con, application_id)
    return {"application": {"id": application_id, "title": app["title"], "status": app["status"], "opportunity_id": opp},
            "dates": {"team_due": team_due(con, application_id), "sps_internal": d.get("sps_internal"),
                      "sponsor_due": d.get("sponsor_due")},
            "team": out,
            "team_editable": not (note or "").startswith(UNREADABLE),
            "questions": ({"template_id": tpl["id"], "status": tpl["status"],
                           "count": sum(1 for f in forms._json(tpl["fields_json"], []) if f.get("type") != "info")}
                          if tpl else None),
            "run": dict(run) if run else None}


@router.get("/my-applications")
def my_applications(user=Depends(current_user)):
    """The Applications tab: each application with its SPS date and how many of the team have answered."""
    _investigator(user)
    with db.db() as con:
        rows = con.execute("SELECT * FROM applications WHERE owner_user_id=? AND id NOT IN "
                           "(SELECT application_id FROM application_archive) ORDER BY updated_at DESC",
                           (user["id"],)).fetchall()
        out = []
        for app in rows:
            page = _page(con, user, app)
            team = page["team"]
            out.append({**page["application"], "dates": page["dates"], "mine": True,
                        "team_size": len(team), "answered": sum(1 for p in team if p["status"] == "answered"),
                        "reading": bool(page["run"] and page["run"]["status"] == "running")})
        # applications someone else owns where I have something to do (checklist items or forms)
        others = con.execute("""SELECT a.*, u.display_name AS owner_name FROM applications a JOIN users u ON u.id=a.owner_user_id
                                WHERE a.owner_user_id<>? AND a.id NOT IN (SELECT application_id FROM application_archive)
                                AND a.id IN (
                                  SELECT application_id FROM requirement_items WHERE user_id=?
                                  UNION SELECT application_id FROM form_assignments WHERE user_id=? AND application_id IS NOT NULL)
                                ORDER BY a.updated_at DESC""", (user["id"],) * 3).fetchall()
        for app in others:
            items = con.execute("SELECT status FROM requirement_items WHERE application_id=? AND user_id=?",
                                (app["id"], user["id"])).fetchall()
            role = con.execute("SELECT team_role FROM requirement_items WHERE application_id=? AND user_id=? "
                               "AND team_role IS NOT NULL LIMIT 1", (app["id"], user["id"])).fetchone()
            d = checklist_dates(con, app["id"])
            out.append({"id": app["id"], "title": app["title"], "status": app["status"], "mine": False,
                        "opportunity_id": _opportunity(con, app["id"]), "owner_name": app["owner_name"],
                        "my_role": role["team_role"] if role else None,
                        "dates": {"team_due": team_due(con, app["id"]), "sps_internal": d.get("sps_internal"),
                                  "sponsor_due": d.get("sponsor_due")},
                        "my_items": len(items), "my_done": sum(1 for i in items if i["status"] == "Done")})
        return out


@router.get("/applications/{application_id}/page")
def application_page(application_id: str, user=Depends(current_user)):
    with db.db() as con:
        app = forms._app_for_manager(con, user, application_id)
        return _page(con, user, app)


# ============================================================================ archive, restore, delete for good

def _own(con, user, application_id):
    """Only the application's owner may archive, restore or delete it (not SPS, not team members)."""
    app = con.execute("SELECT * FROM applications WHERE id=?", (application_id,)).fetchone()
    if not app:
        raise HTTPException(404, "Application not found")
    if app["owner_user_id"] != user["id"]:
        raise HTTPException(403, "Only the person who owns this application can do that")
    return app


def _archived(con, application_id):
    return con.execute("SELECT 1 FROM application_archive WHERE application_id=?", (application_id,)).fetchone()


@router.get("/archived-applications")
def archived_applications(user=Depends(current_user)):
    _investigator(user)
    with db.db() as con:
        return [dict(r) for r in con.execute(
            """SELECT a.id, a.title, x.archived_at FROM application_archive x JOIN applications a ON a.id=x.application_id
               WHERE a.owner_user_id=? ORDER BY x.archived_at DESC""", (user["id"],))]


@router.post("/applications/{application_id}/archive")
def archive(application_id: str, user=Depends(current_user)):
    """Hide the application from every list, checklist, form list and calendar. Everything is kept."""
    with db.db() as con:
        _own(con, user, application_id)
        con.execute("INSERT OR IGNORE INTO application_archive(application_id,archived_by,archived_at) VALUES(?,?,?)",
                    (application_id, user["id"], _now()))
        _activity(con, user["id"], application_id, None, "application_archived", {})
    return {"ok": True}


@router.post("/applications/{application_id}/restore")
def restore(application_id: str, user=Depends(current_user)):
    with db.db() as con:
        _own(con, user, application_id)
        con.execute("DELETE FROM application_archive WHERE application_id=?", (application_id,))
        _activity(con, user["id"], application_id, None, "application_restored", {})
    return {"ok": True}


@router.post("/applications/{application_id}/delete")
def delete_for_good(application_id: str, body: dict = Body(...), user=Depends(current_user)):
    """Delete an archived application and everything in it. The owner types its name to confirm."""
    from .delete_application import delete_everything
    with db.db() as con:
        app = _own(con, user, application_id)
        if not _archived(con, application_id):
            raise HTTPException(409, "Archive the application first. Only archived applications can be deleted.")
        if str(body.get("confirm_title", "")).strip() != app["title"].strip():
            raise HTTPException(422, "Type the application's name exactly as shown to delete it.")
    note = delete_everything(application_id)
    print(f"deleted {application_id} for {user['login_id']}: {note}", flush=True)
    return {"ok": True}


# ============================================================================ starting a new application

@router.post("/applications")
async def start_application(background: BackgroundTasks, file: UploadFile = File(...), title: str = Form(""),
                            user=Depends(current_user)):
    """A new application from a funding announcement: the application is created, its owner goes on the team
    as PI, and the announcement is read in the background (checklist and deadlines first, then the questions)."""
    if user["role"] != "pi":
        raise HTTPException(403, "Only investigators can start an application")
    if not (file.filename or "").lower().endswith(forms.ANNOUNCEMENT_TYPES):
        raise HTTPException(415, "Please use the announcement as a PDF, web page (.html), Word (.docx) or text file.")
    data = await file.read(forms.MAX_ANNOUNCEMENT_BYTES + 1)
    if len(data) > forms.MAX_ANNOUNCEMENT_BYTES:
        raise HTTPException(413, "The file is too large.")
    try:
        meta = form_builder.read_announcement(file.filename, data)[2]
    except form_builder.FormBuilderError as e:
        raise HTTPException(422, str(e))
    opportunity_id = meta.get("opportunity_id")
    name = (title or "").strip()[:200] or _clean_title(meta.get("title"), opportunity_id or
                                                       re.sub(r"[_\s]+", " ", (file.filename or "").rsplit(".", 1)[0]).strip())
    with db.db() as con:
        application_id = _next_id(con)
        now = _now()
        con.execute("INSERT INTO applications VALUES(?,?,?,?,?,?)", (application_id, user["id"], name, "Incomplete", now, now))
        _activity(con, user["id"], application_id, None, "application_started", {"opportunity_id": opportunity_id})
        run_id = forms._start_run(con, user, application_id)
    me = _directory_entry(user["login_id"])
    team_note = None
    if me:   # best effort: the owner shows up in the chat's and Collaboration's team list too
        try:
            _team_call(judge_engine.add_team_member, application_id, me["id"], "PI", user["login_id"])
        except HTTPException as e:
            team_note = e.detail
    background.add_task(forms.run_form_builder, run_id, dict(user), application_id, file.filename, data, opportunity_id)
    return {"application_id": application_id, "title": name, "opportunity_id": opportunity_id,
            "agent_run_id": run_id, "team_note": team_note}


# ============================================================================ adding and removing people

@router.post("/applications/{application_id}/team")
def add_person(application_id: str, body: dict = Body(...), user=Depends(current_user)):
    person_id, role = str(body.get("person_id") or ""), str(body.get("role") or "")
    with db.db() as con:
        forms._app_for_manager(con, user, application_id)
    message = _team_call(judge_engine.add_team_member, application_id, person_id, role, user["login_id"])
    with db.db() as con:
        refresh_checklist(con, user, application_id)
        _activity(con, user["id"], application_id, None, "team_member_added", {"person_id": person_id, "role": role})
    return {"ok": True, "message": message.split(" They now appear")[0]}


@router.delete("/applications/{application_id}/team/{person_id}")
def remove_person(application_id: str, person_id: str, user=Depends(current_user)):
    with db.db() as con:
        app = forms._app_for_manager(con, user, application_id)
        owner = con.execute("SELECT login_id FROM users WHERE id=?", (app["owner_user_id"],)).fetchone()
        entry = _directory_entry(owner["login_id"])
        if entry and entry["id"] == person_id:
            raise HTTPException(409, "The application's owner stays on the team.")
    message = _team_call(judge_engine.remove_team_member, application_id, person_id)
    person = next((p for p in judge_engine.load_people() if p["id"] == person_id), {})
    with db.db() as con:
        user_row = con.execute("SELECT id FROM users WHERE active=1 AND login_id=?", (person.get("login_id"),)).fetchone() \
            if person.get("login_id") else None
        if user_row:   # their unanswered questions for this application go too; submitted answers are kept
            con.execute("DELETE FROM form_answers WHERE assignment_id IN (SELECT id FROM form_assignments WHERE "
                        "application_id=? AND user_id=? AND status<>'Submitted')", (application_id, user_row["id"]))
            con.execute("DELETE FROM form_assignments WHERE application_id=? AND user_id=? AND status<>'Submitted'",
                        (application_id, user_row["id"]))
        refresh_checklist(con, user, application_id)
        _activity(con, user["id"], application_id, None, "team_member_removed", {"person_id": person_id})
    return {"ok": True, "message": message}



# ============================================================================ the chat's view of applications
# The Judge reads applications from here (they live in this app's SQLite, not in MongoDB), with the same
# permission checks as the Applications tab: your own applications in full; ones you help with, only your part.

def _chat_applications(user):
    """The signed-in person's applications, as the Applications tab lists them (owned + helping with)."""
    if user.get("role") == "guest":
        return "ERROR: guests can only see the application they were invited to, on its page."
    rows = my_applications(user=user)
    if not rows:
        return "You have no applications yet. Start one on the Applications page, or ask me to create one."
    keep = ("id", "title", "status", "opportunity_id", "mine", "owner_name", "my_role", "team_size", "answered",
            "my_items", "my_done", "dates")
    return [{k: r.get(k) for k in keep if r.get(k) is not None} for r in rows]


def _chat_application(user, application_id):
    """One application: in full for its owner or SPS; for a team member, the dates and their own items."""
    application_id = str(application_id or "").strip().upper()
    with db.db() as con:
        app = con.execute("SELECT * FROM applications WHERE id=?", (application_id,)).fetchone()
        if not app:
            return f"ERROR: there is no application {application_id!r}. Use my_applications to see the ids."
        items = lambda where, args: [dict(r) for r in con.execute(
            "SELECT title, person_name, team_role, status, due_at FROM requirement_items WHERE application_id=? "
            + where + " ORDER BY status DESC, person_name, title", (application_id, *args))]
        if user["role"] == "sps" or app["owner_user_id"] == user["id"]:
            page = _page(con, user, app)
            docs = con.execute("SELECT name, category, status FROM documents WHERE application_id=? ORDER BY updated_at DESC",
                               (application_id,)).fetchall()
            return {**page["application"], "dates": page["dates"],
                    "team": [{"name": p["name"], "role": p["role"], "form": p["status"]} for p in page["team"]],
                    "questions": page["questions"],
                    "checklist_open": items("AND status<>'Done'", ()),
                    "checklist_done": len(items("AND status='Done'", ())),
                    "documents": [dict(d) for d in docs][:30]}
        mine = items("AND user_id=?", (user["id"],))
        if not mine and not con.execute("SELECT 1 FROM form_assignments WHERE application_id=? AND user_id=?",
                                        (application_id, user["id"])).fetchone():
            return "ERROR: you're not on this application's team, so you can't see it."
        d = checklist_dates(con, application_id)
        return {"id": application_id, "title": app["title"], "status": app["status"],
                "opportunity_id": _opportunity(con, application_id),
                "dates": {"team_due": team_due(con, application_id), "sps_internal": d.get("sps_internal"),
                          "sponsor_due": d.get("sponsor_due")},
                "my_checklist": mine, "note": "You help with this application; only your own items are shown."}


form_builder.SERVICE.update({"applications": _chat_applications, "application": _chat_application})
