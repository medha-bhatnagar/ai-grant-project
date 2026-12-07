"""My Forms: the General information form, announcement forms, and the Form Builder agent's drafts.

Routes are under /api/forms and every one needs a signed-in user. The rules:
  - People edit only their own forms. SPS and the application's owner (PI) can read them.
  - Guests only ever see forms for the one application they were invited to.
  - A form the agent drafts is never sent until SPS or the owner approves it.
  - Answers are checked in code (judge/form_catalog.py) and never go to any AI model or into logs.

Data: form_templates, form_assignments, form_answers and agent_runs in the app's SQLite database. The grant
team comes from the Judge's MongoDB (grants.team), linked to users by people.json login_id (or email).
"""
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
from fastapi import APIRouter, BackgroundTasks, Body, Depends, File, Form, HTTPException, UploadFile

from . import db
from .collaboration import _activity, _notify, _now, _storage_path, _user_can_access, current_user

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "judge"))
import form_builder  # noqa: E402  (the agent: reads announcements with the local model)
import form_catalog as catalog  # noqa: E402  (fields, seed forms, answer checks)
import judge as judge_engine  # noqa: E402

router = APIRouter(prefix="/api/forms", tags=["forms"])
MAX_ANNOUNCEMENT_BYTES = 25 * 1024 * 1024
ANNOUNCEMENT_TYPES = (".pdf", ".html", ".htm", ".docx", ".txt")
ANNOUNCEMENT_WORDS = re.compile(r"announcement|nofo|\bfoa\b|\brfa\b|funding opportunity|RFA-|PAR?-", re.I)
DEFAULT_DAYS_BEFORE_DUE = 14   # forms are due this many days before the sponsor's due date


# ============================================================================ seed forms

def init():
    """Add the two ready-made forms if they aren't there yet (General, and RFA-HG-27-007 as a fallback)."""
    with db.db() as con:
        now = _now()
        if not con.execute("SELECT 1 FROM form_templates WHERE kind='general' AND status='approved'").fetchone():
            con.execute("""INSERT INTO form_templates(kind,title,fields_json,source,status,created_at,approved_at)
                           VALUES('general','General information',?,'manual','approved',?,?)""",
                        (json.dumps(catalog.GENERAL_FIELDS), now, now))
        if not con.execute("SELECT 1 FROM form_templates WHERE opportunity_id='RFA-HG-27-007' AND source='manual'").fetchone():
            con.execute("""INSERT INTO form_templates(kind,opportunity_id,title,fields_json,source,status,created_at,approved_at)
                           VALUES('announcement','RFA-HG-27-007',?,?,'manual','approved',?,?)""",
                        ("RFA-HG-27-007 team information (ready-made)",
                         json.dumps(catalog.build_fields(catalog.rfa_hg_27_007_rules())), now, now))


# ============================================================================ helpers

def _json(text, default):
    try:
        return json.loads(text) if text else default
    except ValueError:
        return default


def _owner_or_sps(user, app):
    return user["role"] == "sps" or (user["role"] != "guest" and user["id"] == app["owner_user_id"])


def _app_for_manager(con, user, application_id):
    """The application, if the user is SPS or its owner. Others get 403."""
    app = _user_can_access(con, user, application_id)
    if not _owner_or_sps(user, app):
        raise HTTPException(403, "Only the application's PI or SPS can manage its forms")
    return app


def _template(con, template_id):
    row = con.execute("SELECT * FROM form_templates WHERE id=?", (template_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Form not found")
    return row


def _template_access(con, user, row, manage=False):
    """SPS: every template. A PI: templates made for their own applications. Guests: none."""
    if user["role"] == "sps":
        return row
    if user["role"] != "guest" and row["application_id"]:
        app = con.execute("SELECT owner_user_id FROM applications WHERE id=?", (row["application_id"],)).fetchone()
        if app and app["owner_user_id"] == user["id"]:
            return row
    if not manage and user["role"] != "guest" and row["status"] == "approved" and not row["application_id"]:
        return row   # ready-made forms can be viewed by any investigator
    raise HTTPException(403, "You do not have access to this form")


def _assignment(con, assignment_id):
    row = con.execute(
        """SELECT fa.*, ft.title, ft.kind, ft.opportunity_id, ft.version, ft.fields_json, ft.source AS template_source,
                  u.display_name AS user_name, a.title AS application_title, a.owner_user_id
           FROM form_assignments fa JOIN form_templates ft ON ft.id=fa.template_id
           JOIN users u ON u.id=fa.user_id LEFT JOIN applications a ON a.id=fa.application_id
           WHERE fa.id=?""", (assignment_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Form not found")
    return row


def _assignment_access(user, row, edit=False):
    """The person it belongs to may edit it. SPS and the application's owner may read it."""
    if user["role"] == "guest" and row["application_id"] != user.get("session_application_id"):
        raise HTTPException(403, "This guest session is limited to another application")
    if row["user_id"] == user["id"]:
        return "edit"
    if edit:
        raise HTTPException(403, "Only the person this form belongs to can change it")
    if user["role"] == "sps" or (row["application_id"] and row["owner_user_id"] == user["id"] and user["role"] != "guest"):
        return "read"
    raise HTTPException(403, "You do not have access to this form")


def _answers(con, assignment_id):
    return {r["field_key"]: _json(r["value_json"], None) for r in con.execute(
        "SELECT field_key,value_json FROM form_answers WHERE assignment_id=?", (assignment_id,))}


def _general_template_id(con):
    row = con.execute("SELECT id FROM form_templates WHERE kind='general' AND status='approved' "
                      "ORDER BY version DESC, id DESC LIMIT 1").fetchone()
    return row["id"] if row else None


def _ensure_general(con, user):
    """Every investigator (not guests) has one General information form."""
    if user["role"] != "pi":
        return
    template_id = _general_template_id(con)
    if not template_id or con.execute(
            "SELECT 1 FROM form_assignments fa JOIN form_templates ft ON ft.id=fa.template_id "
            "WHERE fa.user_id=? AND ft.kind='general'", (user["id"],)).fetchone():
        return
    now = _now()
    con.execute("""INSERT INTO form_assignments(template_id,user_id,application_id,status,created_at,updated_at)
                   VALUES(?,?,NULL,'Not started',?,?)""", (template_id, user["id"], now, now))


def known_values(con, row, fields):
    """Answers the database already has for this person: {key: {value, source, date}}. Shown to the person
    to confirm; never saved for them. Checks this application's earlier forms, then the General form."""
    out = {}
    if row["kind"] == "general":
        return out
    earlier = con.execute(
        """SELECT fan.field_key, fan.value_json, fan.updated_at, ft.title FROM form_answers fan
           JOIN form_assignments fa ON fa.id=fan.assignment_id JOIN form_templates ft ON ft.id=fa.template_id
           WHERE fa.user_id=? AND fa.application_id IS ? AND fa.id<>? ORDER BY fan.updated_at""",
        (row["user_id"], row["application_id"], row["id"])).fetchall()
    for r in earlier:
        out[r["field_key"]] = {"value": _json(r["value_json"], None), "source": f"your earlier form ({r['title']})",
                               "date": r["updated_at"]}
    general = con.execute(
        """SELECT fan.field_key, fan.value_json, fan.updated_at FROM form_answers fan
           JOIN form_assignments fa ON fa.id=fan.assignment_id JOIN form_templates ft ON ft.id=fa.template_id
           WHERE fa.user_id=? AND ft.kind='general'""", (row["user_id"],)).fetchall()
    general = {r["field_key"]: r for r in general}
    for f in fields:
        key = f.get("key")
        source_key = catalog.GENERAL_PREFILL.get(key)
        if key and key not in out and source_key in general:
            r = general[source_key]
            out[key] = {"value": _json(r["value_json"], None), "source": "your General information form",
                        "date": r["updated_at"]}
    keys = {f.get("key") for f in fields if f.get("key")}
    return {k: v for k, v in out.items() if k in keys}


def _summary(row):
    return {"id": row["id"], "template_id": row["template_id"], "title": row["title"], "kind": row["kind"],
            "opportunity_id": row["opportunity_id"], "application_id": row["application_id"],
            "application_title": row["application_title"], "team_role": row["team_role"],
            "status": row["status"], "due_at": row["due_at"], "updated_at": row["updated_at"],
            "submitted_at": row["submitted_at"], "user_name": row["user_name"]}


# ============================================================================ my forms

@router.get("/mine")
def my_forms(user=Depends(current_user)):
    with db.db() as con:
        _ensure_general(con, user)
        sql = """SELECT fa.*, ft.title, ft.kind, ft.opportunity_id, u.display_name AS user_name,
                        a.title AS application_title
                 FROM form_assignments fa JOIN form_templates ft ON ft.id=fa.template_id
                 JOIN users u ON u.id=fa.user_id LEFT JOIN applications a ON a.id=fa.application_id
                 WHERE fa.user_id=? AND (fa.application_id IS NULL OR fa.application_id NOT IN (SELECT application_id FROM application_archive))"""
        params = [user["id"]]
        if user["role"] == "guest":
            sql += " AND fa.application_id=?"
            params.append(user.get("session_application_id"))
        rows = con.execute(sql + " ORDER BY ft.kind='general' DESC, fa.due_at IS NULL, fa.due_at, fa.id", params).fetchall()
    return [_summary(r) for r in rows]


@router.get("/assignments/{assignment_id}")
def get_assignment(assignment_id: int, user=Depends(current_user)):
    with db.db() as con:
        row = _assignment(con, assignment_id)
        mode = _assignment_access(user, row)
        fields = _json(row["fields_json"], [])
        answers = _answers(con, assignment_id)
        prefill = known_values(con, row, fields) if mode == "edit" and row["status"] != "Submitted" else {}
    return {"assignment": _summary(row), "fields": fields, "answers": answers,
            "prefill": {k: v for k, v in prefill.items() if k not in answers},
            "can_edit": mode == "edit" and row["status"] != "Submitted"}


def _save(con, row, answers, prefilled, user):
    fields = _json(row["fields_json"], [])
    errors = catalog.validate(fields, answers, row["team_role"] or "", partial=True)
    if errors:
        raise HTTPException(422, {"message": "Some answers need attention.", "errors": errors})
    now = _now()
    for key, value in answers.items():
        if catalog._empty(value):
            con.execute("DELETE FROM form_answers WHERE assignment_id=? AND field_key=?", (row["id"], key))
        else:
            con.execute("""INSERT INTO form_answers(assignment_id,field_key,value_json,source,updated_at)
                           VALUES(?,?,?,?,?) ON CONFLICT(assignment_id,field_key) DO UPDATE SET
                           value_json=excluded.value_json, source=excluded.source, updated_at=excluded.updated_at""",
                        (row["id"], key, json.dumps(value), "prefill-confirmed" if key in prefilled else "user", now))
    con.execute("UPDATE form_assignments SET status='In progress', updated_at=? WHERE id=?", (now, row["id"]))
    if row["kind"] == "general":   # the General form is the investigator's profile: keep MariaDB in step
        from .profiles import update_from_general_form
        update_from_general_form(user, answers)


def _body_answers(body):
    answers = (body or {}).get("answers", {})
    prefilled = set((body or {}).get("prefilled") or [])
    if not isinstance(answers, dict):
        raise HTTPException(422, "answers must be a set of fields")
    return answers, prefilled


@router.put("/assignments/{assignment_id}/answers")
def save_answers(assignment_id: int, body: dict = Body(...), user=Depends(current_user)):
    answers, prefilled = _body_answers(body)
    with db.db() as con:
        row = _assignment(con, assignment_id)
        _assignment_access(user, row, edit=True)
        if row["status"] == "Submitted":
            raise HTTPException(409, "This form was submitted. Reopen it to make changes.")
        _save(con, row, answers, prefilled, user)
    return {"ok": True, "status": "In progress"}


@router.post("/assignments/{assignment_id}/submit")
def submit(assignment_id: int, body: dict = Body(default={}), user=Depends(current_user)):
    answers, prefilled = _body_answers(body)
    with db.db() as con:
        row = _assignment(con, assignment_id)
        _assignment_access(user, row, edit=True)
        if row["status"] == "Submitted":
            raise HTTPException(409, "This form was already submitted.")
        if answers:
            _save(con, row, answers, prefilled, user)
        errors = catalog.validate(_json(row["fields_json"], []), _answers(con, assignment_id), row["team_role"] or "")
        if errors:
            raise HTTPException(422, {"message": "Please complete the highlighted answers before submitting.",
                                      "errors": errors})
        now = _now()
        con.execute("UPDATE form_assignments SET status='Submitted', submitted_at=?, updated_at=? WHERE id=?",
                    (now, now, assignment_id))
        _activity(con, user["id"], row["application_id"], None, "form_submitted",
                  {"assignment_id": assignment_id, "form": row["title"]})
        if row["application_id"]:
            from .checklist import on_form_submitted
            on_form_submitted(con, user["id"], row["application_id"])
        if row["application_id"] and row["owner_user_id"] and row["owner_user_id"] != user["id"]:
            _notify(con, row["owner_user_id"], "form_submitted",
                    f"{user['display_name']} submitted '{row['title']}' for {row['application_id']}.")
    return {"ok": True, "status": "Submitted"}


@router.post("/assignments/{assignment_id}/reopen")
def reopen(assignment_id: int, user=Depends(current_user)):
    with db.db() as con:
        row = _assignment(con, assignment_id)
        _assignment_access(user, row)
        if row["user_id"] != user["id"] and not (user["role"] == "sps" or row["owner_user_id"] == user["id"]):
            raise HTTPException(403, "You can't reopen this form")
        con.execute("UPDATE form_assignments SET status='In progress', submitted_at=NULL, updated_at=? WHERE id=?",
                    (_now(), assignment_id))
        _activity(con, user["id"], row["application_id"], None, "form_reopened", {"assignment_id": assignment_id})
    return {"ok": True, "status": "In progress"}


# ============================================================================ team and staff views

def people_on_application(con, application_id):
    """The grant team (Mongo grants.team) linked to app users. Falls back to the people who already work
    on the application in the app (owner, document collaborators, verified guests) if there's no team list.
    Returns (people, note)."""
    note = None
    try:
        team = form_builder.team_members(application_id)
    except form_builder.FormBuilderError as e:
        print(f"forms: grant team list unavailable for {application_id}: {e}", flush=True)
        team, note = [], "The grant team list can't be read right now."
    directory = {p["id"]: p for p in judge_engine.load_people()}
    people = []
    for m in team:
        login = (directory.get(m.get("person_id")) or {}).get("login_id")
        row = con.execute("SELECT id, display_name, role FROM users WHERE active=1 AND login_id=?", (login,)).fetchone() \
            if login else None
        if not row and m.get("email"):
            row = con.execute("SELECT id, display_name, role FROM users WHERE active=1 AND lower(email)=lower(?) "
                              "ORDER BY role='guest', id DESC LIMIT 1", (m["email"],)).fetchone()
        people.append({"name": m.get("name"), "role": m.get("role") if m.get("role") in catalog.ROLES else "Collaborator",
                       "email": m.get("email"), "institution": m.get("institution"), "person_id": m.get("person_id"),
                       "user_id": row["id"] if row else None, "user_name": row["display_name"] if row else None})
    if team:
        app = con.execute("SELECT owner_user_id FROM applications WHERE id=?", (application_id,)).fetchone()
        if app and not any(p["user_id"] == app["owner_user_id"] for p in people):
            # The application's owner is always its contact PI, even if the team list doesn't name them.
            owner = con.execute("SELECT id, display_name, email, login_id FROM users WHERE id=?",
                                (app["owner_user_id"],)).fetchone()
            entry = next((d for d in directory.values() if d.get("login_id") == owner["login_id"]), {})
            people.insert(0, {"name": owner["display_name"], "role": "PI", "email": owner["email"],
                              "institution": entry.get("institution"), "person_id": entry.get("id"),
                              "user_id": owner["id"], "user_name": owner["display_name"]})
        return people, note
    app = con.execute("SELECT owner_user_id FROM applications WHERE id=?", (application_id,)).fetchone()
    rows = con.execute(
        """SELECT u.id, u.display_name, u.email, u.role, 0 AS rank FROM users u WHERE u.id=?
           UNION SELECT u.id, u.display_name, u.email, u.role, 1 FROM document_collaborators dc
             JOIN documents d ON d.id=dc.document_id JOIN users u ON u.id=dc.user_id WHERE d.application_id=?
           UNION SELECT u.id, u.display_name, u.email, u.role, 2 FROM guest_invitations gi
             JOIN users u ON lower(u.email)=lower(gi.email) AND u.role='guest'
             WHERE gi.application_id=? AND gi.verified_at IS NOT NULL AND gi.revoked_at IS NULL
           ORDER BY rank""", (app["owner_user_id"] if app else None, application_id, application_id)).fetchall()
    seen = set()
    for r in rows:
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        role = "PI" if r["rank"] == 0 else "Collaborator" if r["role"] == "guest" else "Co-Investigator"
        people.append({"name": r["display_name"], "role": role, "email": r["email"], "institution": None,
                       "person_id": None, "user_id": r["id"], "user_name": r["display_name"]})
    note = (note + " " if note else "") + ("There's no grant team list for this application yet, so the people "
                                           "working on it in the app are used.")
    return people, note.strip()


@router.get("/applications/{application_id}/assignments")
def application_assignments(application_id: str, user=Depends(current_user)):
    with db.db() as con:
        _app_for_manager(con, user, application_id)
        rows = con.execute(
            """SELECT fa.*, ft.title, ft.kind, ft.opportunity_id, u.display_name AS user_name, a.title AS application_title
               FROM form_assignments fa JOIN form_templates ft ON ft.id=fa.template_id JOIN users u ON u.id=fa.user_id
               JOIN applications a ON a.id=fa.application_id WHERE fa.application_id=? ORDER BY fa.template_id, u.display_name""",
            (application_id,)).fetchall()
    return [_summary(r) for r in rows]


@router.get("/applications/{application_id}/assignments/{assignment_id}/answers")
def application_answers(application_id: str, assignment_id: int, user=Depends(current_user)):
    with db.db() as con:
        _app_for_manager(con, user, application_id)
        row = _assignment(con, assignment_id)
        if row["application_id"] != application_id:
            raise HTTPException(404, "Form not found")
        return {"assignment": _summary(row), "fields": _json(row["fields_json"], []), "answers": _answers(con, assignment_id)}


def _template_out(con, row, with_details=False):
    out = {"id": row["id"], "kind": row["kind"], "title": row["title"], "opportunity_id": row["opportunity_id"],
           "application_id": row["application_id"], "version": row["version"], "source": row["source"],
           "status": row["status"], "created_at": row["created_at"], "approved_at": row["approved_at"],
           "sent_to": con.execute("SELECT COUNT(*) FROM form_assignments WHERE template_id=?", (row["id"],)).fetchone()[0]}
    if with_details:
        out["fields"] = _json(row["fields_json"], [])
        run = con.execute("SELECT * FROM agent_runs WHERE id=?", (row["agent_run_id"],)).fetchone() if row["agent_run_id"] else None
        result = _json(run["result_json"], {}) if run else {}
        out["requirements"] = result.get("requirements", [])
        out["rules"] = result.get("rules", [])
        out["model"] = run["model"] if run else None
    return out


@router.get("/applications/{application_id}/overview")
def application_overview(application_id: str, user=Depends(current_user)):
    """Everything the PI's Team forms section and SPS's Forms tab show for one application."""
    with db.db() as con:
        app = _app_for_manager(con, user, application_id)
        templates = con.execute(
            """SELECT * FROM form_templates WHERE kind='announcement' AND status<>'retired'
               AND (application_id=? OR (source='manual' AND status='approved')) ORDER BY id DESC""",
            (application_id,)).fetchall()
        runs = con.execute("SELECT id,status,summary,error,started_at,finished_at,model FROM agent_runs "
                           "WHERE application_id=? ORDER BY id DESC LIMIT 3", (application_id,)).fetchall()
        team, note = people_on_application(con, application_id)
        rows = con.execute(
            """SELECT fa.*, ft.title, ft.kind, ft.opportunity_id, u.display_name AS user_name, a.title AS application_title
               FROM form_assignments fa JOIN form_templates ft ON ft.id=fa.template_id JOIN users u ON u.id=fa.user_id
               JOIN applications a ON a.id=fa.application_id WHERE fa.application_id=? ORDER BY fa.template_id, u.display_name""",
            (application_id,)).fetchall()
        return {"application": {"id": app["id"], "title": app["title"]},
                "templates": [_template_out(con, t) for t in templates],
                "assignments": [_summary(r) for r in rows],
                "team": team, "team_note": note,
                "runs": [dict(r) for r in runs]}


# ============================================================================ templates (review and approval)

@router.get("/templates")
def templates(status: str = "draft", user=Depends(current_user)):
    if user["role"] == "guest":
        raise HTTPException(403, "Guests can't review forms")
    with db.db() as con:
        rows = con.execute("SELECT * FROM form_templates WHERE kind='announcement' AND status=? ORDER BY id DESC",
                           (status,)).fetchall()
        out = []
        for r in rows:
            try:
                _template_access(con, user, r, manage=True)
            except HTTPException:
                continue
            out.append(_template_out(con, r))
        return out


@router.get("/templates/{template_id}")
def template(template_id: int, user=Depends(current_user)):
    with db.db() as con:
        row = _template_access(con, user, _template(con, template_id))
        return _template_out(con, row, with_details=True)


@router.put("/templates/{template_id}")
def edit_template(template_id: int, body: dict = Body(...), user=Depends(current_user)):
    with db.db() as con:
        row = _template_access(con, user, _template(con, template_id), manage=True)
        if row["status"] != "draft":
            raise HTTPException(409, "Only a draft can be changed. Approved forms stay as they were sent.")
        fields = body.get("fields")
        problem = catalog.check_template_fields(fields)
        if problem:
            raise HTTPException(422, problem)
        title = str(body.get("title") or row["title"]).strip()[:200]
        con.execute("UPDATE form_templates SET fields_json=?, title=? WHERE id=?", (json.dumps(fields), title, template_id))
    return {"ok": True}


def approve_template(con, user, row):
    if row["status"] == "approved":
        return
    if row["status"] != "draft":
        raise HTTPException(409, "This form was retired.")
    now = _now()
    con.execute("UPDATE form_templates SET status='approved', approved_by=?, approved_at=? WHERE id=?",
                (user["id"], now, row["id"]))
    _activity(con, user["id"], row["application_id"], None, "form_approved", {"template_id": row["id"]})
    if row["opportunity_id"] and row["source"] == "agent":
        try:   # keep the Judge's copy of the rules in step (best effort: the form itself is in SQLite)
            form_builder.save_opportunity(row["opportunity_id"], {"rules_status": "approved",
                                                                   "rules_reviewed_by": user["login_id"],
                                                                   "rules_reviewed_at": now})
        except Exception:
            pass


@router.post("/templates/{template_id}/approve")
def approve(template_id: int, user=Depends(current_user)):
    with db.db() as con:
        row = _template_access(con, user, _template(con, template_id), manage=True)
        approve_template(con, user, row)
    return {"ok": True, "status": "approved"}


@router.post("/templates/{template_id}/retire")
def retire(template_id: int, user=Depends(current_user)):
    with db.db() as con:
        row = _template_access(con, user, _template(con, template_id), manage=True)
        if row["kind"] == "general":
            raise HTTPException(409, "The General information form can't be retired.")
        con.execute("UPDATE form_templates SET status='retired' WHERE id=?", (template_id,))
    return {"ok": True, "status": "retired"}


# ============================================================================ sending to the team

def send_template(user, application_id, template_id, approve_draft=False, due_at=None):
    """One form per team member who has an app account. Returns a sentence-ready summary dict."""
    with db.db() as con:
        app = _app_for_manager(con, user, application_id)
        row = _template_access(con, user, _template(con, int(template_id)))
        if row["kind"] != "announcement" or (row["application_id"] not in (None, application_id)):
            raise HTTPException(409, "This form isn't for this application.")
        if row["status"] == "draft" and approve_draft and _owner_or_sps(user, app):
            approve_template(con, user, row)
        elif row["status"] != "approved":
            raise HTTPException(409, "This form is still a draft. Approve it first.")
        people, note = people_on_application(con, application_id)
        if not due_at:
            from .checklist import team_due
            due_at = team_due(con, application_id) or (_default_due(row["opportunity_id"]) if row["opportunity_id"] else None)
        created, already, missing, now = [], [], [], _now()
        for p in people:
            if not p["user_id"]:
                missing.append(p["name"])
                continue
            exists = con.execute("SELECT 1 FROM form_assignments WHERE template_id=? AND user_id=? AND application_id=?",
                                 (row["id"], p["user_id"], application_id)).fetchone()
            if exists:
                already.append(p["name"])
                continue
            con.execute("""INSERT INTO form_assignments(template_id,user_id,application_id,team_role,status,due_at,
                           assigned_by,created_at,updated_at) VALUES(?,?,?,?,'Not started',?,?,?,?)""",
                        (row["id"], p["user_id"], application_id, p["role"], due_at, user["id"], now, now))
            _notify(con, p["user_id"], "form_assigned",
                    f"Please fill out '{row['title']}' for {application_id} on your My forms page.")
            created.append(p["name"])
        _activity(con, user["id"], application_id, None, "forms_sent",
                  {"template_id": row["id"], "sent": len(created)})
    return {"form": row["title"], "sent_to": created, "already_had_it": already,
            "needs_an_invitation": missing, "note": note, "due_at": due_at}


def _default_due(opportunity_id):
    try:
        found = json.loads(judge_engine.run_query({"op": "find", "collection": "opportunities",
                                                   "filter": {"opportunity_id": opportunity_id},
                                                   "projection": {"_id": 0, "due_date": 1}}))
        due = date.fromisoformat(found[0]["due_date"])
    except Exception:
        return None
    return (due - timedelta(days=DEFAULT_DAYS_BEFORE_DUE)).isoformat()


@router.post("/applications/{application_id}/send")
def send(application_id: str, body: dict = Body(...), user=Depends(current_user)):
    try:
        template_id = int(body.get("template_id"))
    except (TypeError, ValueError):
        raise HTTPException(422, "Choose which form to send")
    due_at = body.get("due_at") or None
    if due_at and not catalog.DATE.match(str(due_at)):
        raise HTTPException(422, "The due date must be a date")
    # approve_draft: the Applications page's "Send questions" both approves the draft and sends it (the PI's press is the approval).
    return send_template(user, application_id, template_id, approve_draft=bool(body.get("approve_draft")), due_at=due_at)


# ============================================================================ the Form Builder agent

def _finish_run(run_id, status, summary=None, error=None, result=None):
    with db.db() as con:
        con.execute("UPDATE agent_runs SET status=?, summary=?, error=?, result_json=?, finished_at=? WHERE id=?",
                    (status, summary, error, json.dumps(result) if result is not None else None, _now(), run_id))


def run_form_builder(run_id, user, application_id, filename, data, opportunity_id=None):
    """Steps 0-C, then a DRAFT template. Runs in the background (the model takes a while).
    The standard checklist and the deadlines are made first, from the text alone (no model), so they appear
    even if the model is slow or unavailable; the announcement's extra documents are added after."""
    from .checklist import build as build_checklist
    try:
        read = form_builder.read_announcement(filename, data)
    except form_builder.FormBuilderError as e:
        _finish_run(run_id, "failed", error=str(e))
        return None
    # no number found in the text: the file's own name (e.g. "PAR-25-123.pdf") rather than a placeholder
    opportunity_id = (opportunity_id or read[2].get("opportunity_id")
                      or re.sub(r"[^A-Za-z0-9-]+", "-", Path(filename).stem).strip("-")[:60] or "Announcement")
    with db.db() as con:
        build_checklist(con, user, application_id, opportunity_id, read[2])
    try:
        result = form_builder.build_from_file(filename, data, on_event=lambda text: None, read=read)
    except (form_builder.FormBuilderError, judge_engine.LLMError) as e:
        _finish_run(run_id, "failed", error=f"{e} The standard checklist and deadlines were still made.")
        return None
    except Exception as e:   # never leave a run stuck at "running"
        _finish_run(run_id, "failed", error=f"Unexpected problem: {e}")
        return None
    meta = result["meta"]
    with db.db() as con:
        build_checklist(con, user, application_id, opportunity_id, meta, result["documents"])
    kept = [r for r in result["rules"] if r["quote_found"]]
    flagged = [r for r in result["rules"] if r["flag"]]
    title = f"{opportunity_id} team information"
    with db.db() as con:
        cur = con.execute("""INSERT INTO form_templates(kind,opportunity_id,application_id,title,fields_json,source,
                             status,agent_run_id,created_by,created_at) VALUES('announcement',?,?,?,?,'agent','draft',?,?,?)""",
                          (opportunity_id, application_id, title, json.dumps(result["fields"]), run_id, user["id"], _now()))
        template_id = cur.lastrowid
        _activity(con, user["id"], application_id, None, "form_drafted_by_ai",
                  {"template_id": template_id, "questions": len(result["fields"])})
    saved_note = ""
    try:
        form_builder.save_opportunity(opportunity_id, {
            **{k: v for k, v in meta.items() if v and k != "opportunity_id"},
            "source": {"application_id": application_id, "file": filename}, "sections": result["sections"],
            "requirements": result["requirements"], "rules": result["rules"], "rules_status": "pending",
            "agent_run_id": run_id})
    except Exception as e:
        print(f"forms: couldn't copy {opportunity_id} rules to the grants database: {e}", flush=True)
        saved_note = " (The assistant's copy of the rules couldn't be saved; the form itself is saved.)"
    questions = sum(1 for f in result["fields"] if f.get("type") != "info")
    summary = (f"Draft form for {opportunity_id}: {questions} questions from {len(kept)} rules "
               f"({len(result['requirements'])} requirements read); {len(flagged)} flagged for review.{saved_note}")
    _finish_run(run_id, "done", summary=summary,
                result={"template_id": template_id, "meta": meta, "requirements": result["requirements"],
                        "rules": result["rules"], "documents": result["documents"]})
    return template_id


def _start_run(con, user, application_id):
    running = con.execute("SELECT id FROM agent_runs WHERE application_id=? AND status='running' "
                          "AND started_at>?", (application_id, (datetime.now(timezone.utc) - timedelta(minutes=30))
                                                .isoformat(timespec="seconds"))).fetchone()
    if running:
        raise HTTPException(409, "The Form Builder is already reading an announcement for this application.")
    cur = con.execute("INSERT INTO agent_runs(kind,application_id,started_by,model,status,started_at) "
                      "VALUES('build_form',?,?,?,'running',?)", (application_id, user["id"], form_builder.model(), _now()))
    return cur.lastrowid


def _announcement_from_documents(con, application_id):
    """The newest uploaded file in the application that looks like the funding announcement."""
    for d in con.execute("""SELECT d.id, d.name, d.category, v.original_name, v.storage_key FROM documents d
                            JOIN document_versions v ON v.document_id=d.id AND v.version=d.current_version
                            WHERE d.application_id=? ORDER BY d.updated_at DESC""", (application_id,)):
        if ANNOUNCEMENT_WORDS.search(f"{d['name']} {d['category']} {d['original_name']}") and \
                d["original_name"].lower().endswith(ANNOUNCEMENT_TYPES):
            return d["original_name"], _storage_path(d["storage_key"]).read_bytes()
    return None


@router.post("/applications/{application_id}/generate")
async def generate(application_id: str, background: BackgroundTasks, file: UploadFile | None = File(None),
                   opportunity_id: str = Form(""), user=Depends(current_user)):
    """Read an announcement with the Form Builder and make a draft form. Upload the file here, or leave it
    out to use the announcement already uploaded to the application."""
    opportunity_id = opportunity_id.strip().upper()
    if opportunity_id and not re.fullmatch(r"[A-Z0-9_.-]{3,60}", opportunity_id):
        raise HTTPException(422, "The announcement number doesn't look right (for example RFA-HG-27-007).")
    if file is not None and file.filename:
        if not file.filename.lower().endswith(ANNOUNCEMENT_TYPES):
            raise HTTPException(415, "Please use the announcement as a PDF, web page (.html), Word (.docx) or text file.")
        data = await file.read(MAX_ANNOUNCEMENT_BYTES + 1)
        if len(data) > MAX_ANNOUNCEMENT_BYTES:
            raise HTTPException(413, "The file is too large.")
        found = (file.filename, data)
    else:
        found = None
    with db.db() as con:
        _app_for_manager(con, user, application_id)
        found = found or _announcement_from_documents(con, application_id)
        if not found:
            raise HTTPException(422, "Upload the funding announcement here, or add it to the application's "
                                     "documents with 'announcement' in its name or category.")
        run_id = _start_run(con, user, application_id)
    background.add_task(run_form_builder, run_id, dict(user), application_id, found[0], found[1], opportunity_id or None)
    return {"agent_run_id": run_id, "status": "running", "model": form_builder.model()}


@router.get("/agent/runs/{run_id}")
def agent_run(run_id: int, user=Depends(current_user)):
    with db.db() as con:
        run = con.execute("SELECT * FROM agent_runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            raise HTTPException(404, "Run not found")
        if user["role"] != "sps" and run["started_by"] != user["id"]:
            raise HTTPException(403, "You do not have access to this run")
        result = _json(run["result_json"], {})
    return {"id": run["id"], "status": run["status"], "summary": run["summary"], "error": run["error"],
            "model": run["model"], "template_id": result.get("template_id"),
            "started_at": run["started_at"], "finished_at": run["finished_at"]}


@router.get("/agent/health")
def agent_health(user=Depends(current_user)):
    name = form_builder.model()
    if name.startswith("claude"):
        return {"ok": True, "model": name, "where": "Claude"}
    try:
        tags = httpx.get(f"{judge_engine.setting('ollama_url')}/api/tags", timeout=3).json()
    except Exception:
        return {"ok": False, "model": name, "where": "Ollama", "detail": "The local model isn't reachable."}
    installed = [m.get("name") for m in tags.get("models", [])]
    return {"ok": name in installed or f"{name}:latest" in installed, "model": name, "where": "Ollama",
            "detail": None if name in installed else f"{name} isn't installed. Run: ollama pull {name}"}


# ============================================================================ the chat (Judge) uses the same rules

def _chat_draft(user, application_id):
    with db.db() as con:
        _app_for_manager(con, user, application_id)
        found = _announcement_from_documents(con, application_id)
        if not found:
            return ("ERROR: there's no announcement file in this application's documents. Upload it (with "
                    "'announcement' in its name or category), or use Create forms on the My forms page.")
        run_id = _start_run(con, user, application_id)
    template_id = run_form_builder(run_id, user, application_id, found[0], found[1])
    with db.db() as con:
        run = con.execute("SELECT summary, error FROM agent_runs WHERE id=?", (run_id,)).fetchone()
    if not template_id:
        return f"ERROR: {run['error']}"
    return f"{run['summary']} It's a DRAFT (form #{template_id}): nothing has been sent."


def _chat_status(user, application_id):
    with db.db() as con:
        _app_for_manager(con, user, application_id)
        rows = con.execute("""SELECT u.display_name, fa.status, ft.title FROM form_assignments fa
                              JOIN users u ON u.id=fa.user_id JOIN form_templates ft ON ft.id=fa.template_id
                              WHERE fa.application_id=?""", (application_id,)).fetchall()
    if not rows:
        return f"No forms have been sent for {application_id} yet."
    done = [r["display_name"] for r in rows if r["status"] == "Submitted"]
    waiting = [f"{r['display_name']} ({r['status'].lower()})" for r in rows if r["status"] != "Submitted"]
    return (f"{len(done)} of {len(rows)} forms submitted for {application_id}. Submitted: {', '.join(done) or 'nobody yet'}. "
            f"Still to do: {', '.join(waiting) or 'nobody'}.")


def _chat_preview(user, application_id):
    with db.db() as con:
        _app_for_manager(con, user, application_id)
        row = con.execute("""SELECT * FROM form_templates WHERE kind='announcement' AND application_id=?
                             AND status IN ('approved','draft') ORDER BY status='approved' DESC, id DESC LIMIT 1""",
                          (application_id,)).fetchone()
        if not row:
            return (f"There's no form for {application_id} yet. Ask me to make one from its announcement, "
                    "or use Create forms on the My forms page.")
        people, note = people_on_application(con, application_id)
    return {"template_id": row["id"], "form": row["title"],
            "status": "draft (sending will approve it)" if row["status"] == "draft" else "approved",
            "will_get_it": [p["name"] for p in people if p["user_id"]],
            "needs_an_invitation_first": [p["name"] for p in people if not p["user_id"]], "note": note}


def _chat_send(user, application_id, template_id):
    out = send_template(user, application_id, template_id, approve_draft=True)
    return (f"SENT '{out['form']}' to {len(out['sent_to'])} people: {', '.join(out['sent_to']) or 'nobody new'}. "
            + (f"Already had it: {', '.join(out['already_had_it'])}. " if out["already_had_it"] else "")
            + (f"Needs an invitation first: {', '.join(out['needs_an_invitation'])}." if out["needs_an_invitation"] else ""))


form_builder.SERVICE.update({"draft": _chat_draft, "status": _chat_status, "preview": _chat_preview, "send": _chat_send})
