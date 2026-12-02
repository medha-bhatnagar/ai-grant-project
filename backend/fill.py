"""Document filler routes (/api/fill): fill a fillable PDF uploaded to an application, for one team member,
from the app's own data. The work is done by judge/doc_filler.py; this file gathers the values, checks
permissions, runs the fill as a background job, and saves the result as a DRAFT document.

Values come from (in this order of trust): the administrator data (backend/institution_data.py), the person's
own form answers, the people list (people.json), the application and its announcement. The model never sees
any of these values. Nothing is signed or sent, and an auto-filled draft never ticks a checklist item.
"""
import json
import re
import threading
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException

from . import db, forms, institution_data
from .checklist import dates as checklist_dates
from .collaboration import _activity, _now, _storage_path, _user_can_access, current_user, store_new_document

router = APIRouter(prefix="/api/fill", tags=["fill"])
doc_filler = __import__("doc_filler")   # judge/ is on the path (backend/forms.py puts it there)
judge_engine = forms.judge_engine

SPONSORS = {"NIH": "National Institutes of Health (NIH)", "NSF": "National Science Foundation (NSF)"}
ORG_NAMES = {"uconn_health": "UConn Health", "uconn_storrs": "UConn Storrs"}


# ============================================================================ gathering the values

def _answers(con, user_id, application_id):
    """The person's saved answers: General form first, then this application's forms (which win)."""
    out = {}
    if not user_id:
        return out
    rows = con.execute("""SELECT fa.application_id, ft.kind, ft.opportunity_id, f.field_key, f.value_json
                          FROM form_answers f JOIN form_assignments fa ON fa.id=f.assignment_id
                          JOIN form_templates ft ON ft.id=fa.template_id
                          WHERE fa.user_id=? AND (fa.application_id IS NULL OR fa.application_id=?)
                          ORDER BY fa.application_id IS NOT NULL, fa.id""", (user_id, application_id)).fetchall()
    for r in rows:
        value = forms._json(r["value_json"], None)
        if value not in (None, "", []):
            out[r["field_key"]] = (value, "your General form" if r["kind"] == "general"
                                   else f"your {r['opportunity_id'] or 'application'} form")
    return out


def _announcement(con, application_id):
    """What the Form Builder read: the latest finished run's metadata and requirements."""
    row = con.execute("SELECT result_json FROM agent_runs WHERE application_id=? AND kind='build_form' "
                      "AND result_json IS NOT NULL ORDER BY id DESC LIMIT 1", (application_id,)).fetchone()
    return forms._json(row["result_json"], {}) if row else {}


def _cost_sharing(announcement):
    text = " ".join(str(r.get("requirement", "")) + " " + str(r.get("source_quote", ""))
                    for r in announcement.get("requirements", []))
    if re.search(r"(does not require|not required|no)\s+cost[\s-]sharing|cost[\s-]sharing (is )?not required", text, re.I):
        return "no"
    if re.search(r"cost[\s-]sharing (is )?required|requires cost[\s-]sharing", text, re.I):
        return "yes"
    return None


def _yes_no(value):
    v = str(value or "").strip().lower()
    return v if v in ("yes", "no") else None


def values_for(con, application_id, person):
    """{data key: {"value", "source"}} for one team member on one application."""
    vals = {}

    def put(key, value, source):
        if value not in (None, "", []) and key not in vals:
            vals[key] = {"value": str(value) if not isinstance(value, str) else value, "source": source}

    app = con.execute("SELECT a.*, u.display_name AS owner_name, u.login_id AS owner_login FROM applications a "
                      "JOIN users u ON u.id=a.owner_user_id WHERE a.id=?", (application_id,)).fetchone()
    directory = {p["id"]: p for p in judge_engine.load_people()}
    entry = directory.get(person.get("person_id")) or {}
    owner_entry = next((p for p in directory.values() if p.get("login_id") == app["owner_login"]), {})
    answers = _answers(con, person.get("user_id"), application_id)
    ann = _announcement(con, application_id)
    meta = ann.get("meta") or {}
    from .team import _opportunity
    number = _opportunity(con, application_id) or meta.get("opportunity_id")
    agency = meta.get("agency") or ("NIH" if re.match(r"(RFA|PAR|PAS|PA|NOT|OTA)-", str(number or "")) else None)

    # the person
    def ans(key):
        return answers.get(key, (None, None))
    for key, field in (("full_name", "full_name"), ("email", "email"), ("phone", "phone"), ("orcid", "orcid"),
                       ("era_commons_id", "era_commons_id"), ("title", "title"), ("department", "department"),
                       ("research_security_training_date", "research_security_training_date")):
        value, source = ans(field)
        put(f"person.{key}", value, source)
    put("person.full_name", entry.get("name") or person.get("name"), "the people list")
    put("person.email", entry.get("email") or person.get("email"), "the people list")
    put("person.title", entry.get("title"), "the people list")
    put("person.department", entry.get("department"), "the people list")
    org, source = ans("organization")
    if org == "other":
        org, source = ans("organization_other")
    elif org in ORG_NAMES:
        org = ORG_NAMES[org]
    put("person.organization", org, source)
    institution_name = person.get("institution") or entry.get("institution")
    site, site_source = ans("site")
    if site == "other":
        institution_name = ans("site_other")[0] or institution_name
    put("person.organization", re.sub(r"\s*\(external\)\s*$", "", institution_name or ""), "the people list")
    put("person.role", person.get("role"), "the team list")
    months, source = ans("person_months")
    if isinstance(months, list) and months:
        put("person.person_months_y1", months[0], source)
    for key, field in (("human_subjects", "human_samples"), ("vertebrate_animals", "vertebrate_animals")):
        value, source = ans(field)
        put(f"person.{key}", _yes_no(value), source)

    # the application and its announcement
    put("application.title", app["title"], "the application")
    put("application.number", number, "the application")
    put("application.sponsor", SPONSORS.get(agency, agency), "the announcement")
    put("application.contact_pi", owner_entry.get("name") or app["owner_name"], "the application")
    put("application.sponsor_due", checklist_dates(con, application_id).get("sponsor_due"), "the announcement")
    cost = _cost_sharing(ann)
    put("application.cost_sharing_required", cost, "the announcement")
    if cost == "no":
        put("application.cost_sharing_amount", "0", "the announcement (no cost sharing required)")
    if agency:
        put("application.sponsor_is_nsf", "yes" if agency == "NSF" else "no", "the announcement")

    # administrator data: the applicant (UConn Health) and the person's own institution
    def institution_values(prefix, inst):
        if not inst:
            return
        source = f"{inst['legal_name']} administrator data"
        for col in ("legal_name", "address", "city", "state", "zip", "congressional_district", "uei", "fein",
                    "era_commons_ipf", "fa_base", "fa_agreement_date", "cognizant_agency",
                    "human_subjects_assurance", "animal_welfare_assurance"):
            put(f"{prefix}.{col}", inst.get(col), source)
        for col, key in (("fa_rate_percent", "fa_rate"), ("fringe_rate_percent", "fringe_rate")):
            if inst.get(col) is not None:
                put(f"{prefix}.{key}", f"{inst[col]:g}", source)
        for col in ("fdp_clearinghouse", "coi_policy_compliant"):
            if inst.get(col) is not None:
                put(f"{prefix}.{col}", "yes" if inst[col] else "no", source)
        for role, c in institution_data.contacts(con, inst["id"]).items():
            for part in ("name", "title", "email", "phone"):
                put(f"{prefix}.{role}.{part}", c.get(part), source)

    institution_values("applicant", institution_data.home(con))
    institution_values("institution", institution_data.find_institution(con, institution_name)
                       or (institution_data.home(con) if not institution_name else None))
    # the person's own answers about their institution, when the administrator data doesn't have it
    put("institution.grants_admin.name", ans("outside_admin_name")[0], ans("outside_admin_name")[1])
    put("institution.grants_admin.email", ans("outside_admin_email")[0], ans("outside_admin_email")[1])
    put("institution.fdp_clearinghouse", _yes_no(ans("fdp_clearinghouse")[0]), ans("fdp_clearinghouse")[1])
    return vals


# ============================================================================ who may fill what

def _team(con, application_id):
    team, _note = forms.people_on_application(con, application_id)
    return team


def _find_person(con, user, application_id, person_id=None, user_id=None, name=None):
    team = _team(con, application_id)
    if not (person_id or user_id or name):
        user_id = user["id"]
    for p in team:
        if (person_id and p.get("person_id") == person_id) or (user_id and p.get("user_id") == int(user_id)):
            return p
    if name:
        want = name.lower().replace("dr.", "").strip()
        hits = [p for p in team if want and want in str(p.get("name", "")).lower()]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise HTTPException(422, f"More than one team member matches '{name}'. Use their full name.")
    raise HTTPException(404, "That person isn't on this application's team.")


def _see(con, user, application_id):
    """Who may use the filler on an application: anyone with access to it, plus its team members
    (who may not have access to the whole application on the Collaboration page)."""
    try:
        return _user_can_access(con, user, application_id)
    except HTTPException:
        if user["role"] != "guest" and any(p.get("user_id") == user["id"] for p in _team(con, application_id)):
            return con.execute("SELECT * FROM applications WHERE id=?", (application_id,)).fetchone()
        raise


def _check_may_fill(con, user, application_id, person):
    app = _see(con, user, application_id)
    if person.get("user_id") == user["id"]:
        return app
    if user["role"] == "sps" or app["owner_user_id"] == user["id"]:
        return app
    raise HTTPException(403, "You can fill forms for yourself; the application's PI or SPS can fill them for anyone.")


def _source_file(con, application_id, document_id):
    doc = con.execute("SELECT * FROM documents WHERE id=? AND application_id=?", (document_id, application_id)).fetchone()
    if not doc or not doc["current_version"]:
        raise HTTPException(404, "Document not found")
    v = con.execute("SELECT * FROM document_versions WHERE document_id=? AND version=?",
                    (document_id, doc["current_version"])).fetchone()
    if not str(v["original_name"]).lower().endswith(".pdf"):
        raise HTTPException(415, "Only fillable PDF forms can be filled for now.")
    return doc, v, _storage_path(v["storage_key"]).read_bytes()


# ============================================================================ the job

def _start(con, user, application_id):
    cur = con.execute("INSERT INTO agent_runs(kind,application_id,started_by,model,status,started_at) "
                      "VALUES('fill_document',?,?,?,'running',?)", (application_id, user["id"], doc_filler.model(), _now()))
    return cur.lastrowid


def run_fill(run_id, user, application_id, document_id, person, force_ai=False):
    """Background job: fill, save the draft as a new document, record the report."""
    try:
        with db.db() as con:
            doc, version, data = _source_file(con, application_id, document_id)
            values = values_for(con, application_id, person)
        result = doc_filler.fill(data, values, doc_filler.model(), force_tier2=force_ai,
                                 on_event=lambda m: print(m, flush=True))
        title = result["title"] or doc["name"]
        with db.db() as con:
            draft_id = store_new_document(
                con, user, application_id, f"{title} – {person.get('name') or 'team member'} (draft, auto-filled)",
                "Draft (auto-filled)", f"{Path(version['original_name']).stem} - {person.get('name') or 'draft'}.pdf",
                ".pdf", result["pdf"], "application/pdf", tick_checklist=False)
            cur = con.execute(
                """INSERT INTO filled_documents(application_id,source_document_id,source_version,draft_document_id,
                   for_user_id,for_person,form_id,tier,report_json,filled,needs_you,total,agent_run_id,created_by,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (application_id, document_id, version["version"], draft_id, person.get("user_id"), person.get("name"),
                 result["form_id"], result["tier"], json.dumps(result["report"]), result["filled"],
                 result["needs_you"], result["total"], run_id, user["id"], _now()))
            _activity(con, user["id"], application_id, draft_id, "document_auto_filled",
                      {"source_document_id": document_id, "filled": result["filled"], "total": result["total"]})
        summary = (f"Filled {result['filled']} of {result['total']} fields; {result['needs_you']} need a person"
                   + (", signature left blank" if result["signature"] else "") + f" ({result['tier']}).")
        forms._finish_run(run_id, "done", summary=summary,
                          result={"filled_document_id": cur.lastrowid, "draft_document_id": draft_id})
    except (doc_filler.FillError, HTTPException) as e:
        forms._finish_run(run_id, "failed", error=getattr(e, "detail", None) or str(e))
    except Exception as e:   # the model's messages are plain already; anything else goes to the log
        print(f"fill run {run_id} failed: {e!r}", flush=True)
        message = str(e) if e.__class__.__name__ == "LLMError" else "Filling the document failed. Details are in the server log."
        forms._finish_run(run_id, "failed", error=message)


def _filled_out(row):
    d = dict(row)
    d["report"] = json.loads(d.pop("report_json"))
    return d


# ============================================================================ routes

@router.get("/applications/{application_id}/documents")
def fillable(application_id: str, user=Depends(current_user)):
    """The application's PDFs with fillable fields (and whether the app knows the form), the team, and past fills."""
    with db.db() as con:
        app = _see(con, user, application_id)
        mine_only = not (user["role"] == "sps" or app["owner_user_id"] == user["id"])
        docs = []
        for d in con.execute("""SELECT d.id, d.name, d.category, v.original_name, v.storage_key FROM documents d
                                JOIN document_versions v ON v.document_id=d.id AND v.version=d.current_version
                                WHERE d.application_id=? AND d.category<>'Draft (auto-filled)'
                                ORDER BY d.updated_at DESC""", (application_id,)):
            if not str(d["original_name"]).lower().endswith(".pdf"):
                continue
            try:
                fields = doc_filler.read_fields(_storage_path(d["storage_key"]).read_bytes())
            except Exception:
                continue
            m = doc_filler.known_map(fields)
            docs.append({"id": d["id"], "name": d["name"], "file": d["original_name"], "fields": len(fields),
                         "known_form": m["title"] if m else None})
        team = [{"person_id": p.get("person_id"), "user_id": p.get("user_id"), "name": p.get("name"),
                 "role": p.get("role"), "institution": p.get("institution")} for p in _team(con, application_id)]
        fills = [_filled_out(r) for r in con.execute(
            "SELECT * FROM filled_documents WHERE application_id=?" + (" AND (for_user_id=? OR created_by=?)" if mine_only else "")
            + " ORDER BY id DESC LIMIT 20", (application_id, user["id"], user["id"]) if mine_only else (application_id,))]
        if mine_only:   # a team member chooses only themself
            team = [p for p in team if p["user_id"] == user["id"]]
        return {"documents": docs, "team": team, "fills": fills}


@router.post("/applications/{application_id}/documents/{document_id}")
def start_fill(application_id: str, document_id: int, background: BackgroundTasks, body: dict = Body(default={}),
               user=Depends(current_user)):
    """Fill one document for one team member (default: yourself). Returns a job to poll at /api/fill/runs/{id}.
    {"ai": true} uses model matching even for a known form (used to measure the model)."""
    with db.db() as con:
        person = _find_person(con, user, application_id, body.get("person_id"), body.get("user_id"))
        _check_may_fill(con, user, application_id, person)
        _source_file(con, application_id, document_id)
        run_id = _start(con, user, application_id)
    background.add_task(run_fill, run_id, dict(user), application_id, document_id, person, bool(body.get("ai")))
    return {"run_id": run_id, "status": "running", "for": person.get("name")}


@router.get("/runs/{run_id}")
def run_status(run_id: int, user=Depends(current_user)):
    with db.db() as con:
        run = con.execute("SELECT * FROM agent_runs WHERE id=? AND kind='fill_document'", (run_id,)).fetchone()
        if not run or (run["started_by"] != user["id"] and user["role"] != "sps"):
            raise HTTPException(404, "Not found")
        out = {k: run[k] for k in ("id", "status", "summary", "error", "model", "application_id")}
        result = forms._json(run["result_json"], {})
        if result.get("filled_document_id"):
            row = con.execute("SELECT * FROM filled_documents WHERE id=?", (result["filled_document_id"],)).fetchone()
            out["filled"] = _filled_out(row) if row else None
        return out


@router.get("/filled/{filled_id}/file")
def filled_file(filled_id: int, user=Depends(current_user)):
    """The draft PDF, for the person it's for, whoever made it, the application's PI and SPS."""
    from fastapi.responses import Response
    with db.db() as con:
        row = con.execute("SELECT f.*, a.owner_user_id FROM filled_documents f JOIN applications a ON a.id=f.application_id "
                          "WHERE f.id=?", (filled_id,)).fetchone()
        if not row or user["id"] not in (row["for_user_id"], row["created_by"], row["owner_user_id"]) and user["role"] != "sps":
            raise HTTPException(404, "Not found")
        doc = con.execute("SELECT * FROM documents WHERE id=?", (row["draft_document_id"],)).fetchone()
        v = con.execute("SELECT * FROM document_versions WHERE document_id=? AND version=?",
                        (doc["id"], doc["current_version"])).fetchone()
        data = _storage_path(v["storage_key"]).read_bytes()
    return Response(data, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{v["original_name"]}"',
                             "X-Content-Type-Options": "nosniff"})


@router.get("/institutions")
def institutions(user=Depends(current_user)):
    """The administrator data (read-only here). SPS and investigators; not guests."""
    if user["role"] == "guest":
        raise HTTPException(403, "Not available to guests")
    with db.db() as con:
        return institution_data.listing(con)


# ============================================================================ chat tool

def chat_fill(user, application_id, document_name, person_name):
    """The chat's fill_document tool: start a fill and wait briefly for the result."""
    import time
    with db.db() as con:
        _see(con, user, application_id)
        docs = fillable(application_id, user)["documents"]
        want = document_name.strip().lower()
        hits = [d for d in docs if want and (want in d["name"].lower() or want in d["file"].lower())] if want else docs
        if not hits:
            return f"ERROR: no fillable PDF matching '{document_name}' is uploaded to {application_id}."
        if len(hits) > 1:
            return "ERROR: more than one document matches; which one? " + "; ".join(d["name"] for d in hits[:6])
        person = _find_person(con, user, application_id, name=person_name or None)
        _check_may_fill(con, user, application_id, person)
        run_id = _start(con, user, application_id)
    threading.Thread(target=run_fill, args=(run_id, dict(user), application_id, hits[0]["id"], person), daemon=True).start()
    for _ in range(25):
        time.sleep(1)
        status = run_status(run_id, user)
        if status["status"] != "running":
            if status["status"] == "failed":
                return f"ERROR: {status['error']}"
            return (f"Made a DRAFT of '{hits[0]['name']}' for {person.get('name')}: {status['summary']} "
                    f"It's saved on the application as a new document for a person to check; nothing was signed or sent.")
    return (f"Started filling '{hits[0]['name']}' for {person.get('name')} (job {run_id}). Matching an unfamiliar "
            f"form takes about a minute per 25 fields; the draft will appear in the application's documents.")


doc_filler.SERVICE["fill"] = chat_fill
