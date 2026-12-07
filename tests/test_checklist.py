"""Checklists, deadlines and sending to SPS. The grant team and the model are faked (see test_forms.py)."""
from datetime import date

import pytest

from backend import checklist
from tests.conftest import PDF_BYTES, invite_guest, upload_document, verify_guest
from tests.test_forms import ANNOUNCEMENT, TEAM, fake_model, mine as my_forms, send_ready_made

import form_builder

RICH_TEAM = TEAM + [{"request_id": "SAMPLE-001", "person_id": "P009", "name": "Dr. Tomas Herrera", "role": "PI",
                     "email": "therrera@example.org", "institution": "UConn Health"}]


@pytest.fixture(autouse=True)
def fake_mongo(monkeypatch):
    monkeypatch.setattr(form_builder, "team_members", lambda request_id: [m for m in RICH_TEAM if m["request_id"] == request_id])
    monkeypatch.setattr(form_builder, "save_opportunity", lambda *a, **k: None)
    monkeypatch.setattr(form_builder, "ask_json", fake_model([]))


def read_announcement(client):
    r = client.post("/api/forms/applications/SAMPLE-001/generate",
                    files={"file": ("RFA-XX-27-001.html", ANNOUNCEMENT.encode(), "text/html")})
    assert r.status_code == 200, r.text
    assert client.get(f"/api/forms/agent/runs/{r.json()['agent_run_id']}").json()["status"] == "done"


def items(client, app="SAMPLE-001"):
    return client.get(f"/api/checklist/applications/{app}").json()["items"]


def test_business_days_skip_weekends():
    assert checklist.business_days_before(date(2026, 12, 14), 5) == date(2026, 12, 7)   # Mon -> previous Mon
    assert checklist.business_days_before(date(2026, 12, 15), 1) == date(2026, 12, 14)


def test_reading_an_announcement_makes_each_persons_checklist(pi1):
    read_announcement(pi1)
    all_items = items(pi1)
    by = {(i["doc_key"], i["person_name"]) for i in all_items}
    assert ("specific_aims", None) in by and ("research_strategy", None) in by          # the PI's documents
    assert {("biosketch", "Dr. Maria Alvarez"), ("biosketch", "Dr. Elena Rossi"), ("biosketch", "Dr. Tomas Herrera")} <= by
    assert ("biosketch", "Dr. Aisha Rahman") not in by                                  # collaborators aren't senior/key
    assert ("subaward_package", "Dr. Aisha Rahman") in by                              # she's at another institution
    assert ("multi_pi_certification", "Dr. Tomas Herrera") in by and ("leadership_plan", None) in by   # two PIs
    assert all(i["source"] in ("nih", "team", "announcement") for i in all_items)
    rahman = next(i for i in all_items if i["person_name"] == "Dr. Aisha Rahman")
    assert rahman["user_id"] is None                                                    # no account yet


def test_deadlines_come_from_the_announcement(pi1, pi2):
    read_announcement(pi1)
    d = pi1.get("/api/checklist/applications/SAMPLE-001").json()["dates"]
    assert d == {"sponsor_due": "2026-12-14", "sps_internal": "2026-12-07"}
    aims = next(i for i in items(pi1) if i["doc_key"] == "specific_aims")
    rossi = next(i for i in items(pi1) if i["person_name"] == "Dr. Elena Rossi" and i["doc_key"] == "biosketch")
    assert aims["due_at"] == "2026-12-07" and rossi["due_at"] == "2026-11-30"          # team: a week before SPS
    cal = pi1.get("/api/checklist/deadlines").json()
    assert {"date": "2026-12-14", "kind": "sub", "application_id": "SAMPLE-001", "title": "RFA-XX-27-001 due date"} in cal
    assert any(x["kind"] == "rev" and x["date"] == "2026-12-07" for x in cal)
    theirs = pi2.get("/api/checklist/deadlines").json()
    assert theirs and all(x["kind"] == "frm" for x in theirs)                          # only their own items
    assert all(x["date"] == "2026-11-30" for x in theirs)


def test_uploads_tick_the_right_items(pi1, pi2):
    read_announcement(pi1)
    upload_document(pi1, name="Specific Aims", filename="aims.pdf")
    upload_document(pi1, name="Biosketch - Rossi", filename="rossi.pdf")        # the PI uploads someone else's
    done = {(i["doc_key"], i["person_name"]) for i in items(pi1) if i["status"] == "Done"}
    assert ("specific_aims", None) in done and ("biosketch", "Dr. Elena Rossi") in done
    assert ("biosketch", "Dr. Maria Alvarez") not in done                      # not the PI's own biosketch
    rossi = next(i for i in pi2.get("/api/checklist/mine").json() if i["doc_key"] == "biosketch")
    assert rossi["status"] == "Done" and rossi["document"]["is_pdf"]


def test_people_upload_and_mark_their_own_items(pi1, pi2):
    read_announcement(pi1)
    theirs = pi2.get("/api/checklist/mine").json()
    training = next(i for i in theirs if i["doc_key"] == "security_training")
    r = pi2.post(f"/api/checklist/items/{training['id']}/upload", files={"file": ("cert.pdf", PDF_BYTES, "application/pdf")})
    assert r.status_code == 200 and r.json()["status"] == "Done"
    aims = next(i for i in items(pi1) if i["doc_key"] == "specific_aims")
    assert pi2.post(f"/api/checklist/items/{aims['id']}/done").status_code == 403          # not theirs
    assert pi1.post(f"/api/checklist/items/{aims['id']}/done").json()["status"] == "Done"   # the PI's, by hand
    assert pi1.post(f"/api/checklist/items/{aims['id']}/undo").json()["status"] == "To do"


def test_submitting_the_form_ticks_the_form_item(pi1):
    read_announcement(pi1)
    send_ready_made(pi1)
    form = next(f for f in my_forms(pi1) if f["kind"] == "announcement")
    answers = {"site": "uconn_health", "person_months": [3, 3, 3, 3, 3], "project_manager": "no", "data_submitter": "no",
               "attends_meetings": "yes", "human_samples": "no", "vertebrate_animals": "no", "era_commons_id": "MALVAREZ",
               "research_security_training_date": "2026-01-15"}
    assert pi1.post(f"/api/forms/assignments/{form['id']}/submit", json={"answers": answers}).status_code == 200
    item = next(i for i in items(pi1) if i["doc_key"] == "team_form" and i["person_name"] == "Dr. Maria Alvarez")
    assert item["status"] == "Done"


def test_guest_gets_their_own_items_after_joining(pi1):
    guest = verify_guest(invite_guest(pi1, email="therrera@example.org"))   # Herrera joins as a guest
    read_announcement(pi1)
    theirs = guest.get("/api/checklist/mine").json()
    assert theirs and {i["person_name"] for i in theirs} == {"Dr. Tomas Herrera"}
    cert = next(i for i in theirs if i["doc_key"] == "multi_pi_certification")
    r = guest.post(f"/api/checklist/items/{cert['id']}/upload", files={"file": ("cert.pdf", PDF_BYTES, "application/pdf")})
    assert r.status_code == 200                                              # guests can upload their own part
    assert guest.get("/api/checklist/applications/SAMPLE-001").status_code == 403


def test_pi_sends_the_application_to_sps(pi1, pi2, sps):
    read_announcement(pi1)
    assert pi2.post("/api/checklist/applications/SAMPLE-001/send-to-sps").status_code == 403
    r = pi1.post("/api/checklist/applications/SAMPLE-001/send-to-sps")
    assert r.status_code == 200 and r.json()["open_items"] > 0
    apps = {a["id"]: a["status"] for a in sps.get("/api/collaboration/applications").json()}
    assert apps["SAMPLE-001"] == "In review by SPS"
    assert any("SAMPLE-001" in n["message"] for n in sps.get("/api/collaboration/notifications").json())
    assert pi1.post("/api/checklist/applications/SAMPLE-001/send-to-sps").status_code == 409


def test_model_failure_still_makes_the_standard_checklist(pi1, monkeypatch):
    def down(*a, **k):
        raise form_builder.judge.LLMError("The local model isn't reachable. Is Ollama running?")
    monkeypatch.setattr(form_builder, "ask_json", down)
    r = pi1.post("/api/forms/applications/SAMPLE-001/generate",
                 files={"file": ("RFA-XX-27-001.html", ANNOUNCEMENT.encode(), "text/html")})
    run = pi1.get(f"/api/forms/agent/runs/{r.json()['agent_run_id']}").json()
    assert run["status"] == "failed" and "still made" in run["error"]
    assert any(i["doc_key"] == "specific_aims" for i in items(pi1))


def test_sps_deadline_skips_federal_holidays():
    from backend.checklist import business_days_before, holidays
    from datetime import date
    assert date(2027, 1, 18) in holidays(2027)                                         # MLK Day
    assert business_days_before(date(2027, 1, 22), 5) == date(2027, 1, 14)              # skips MLK Day
    assert business_days_before(date(2026, 12, 14), 5) == date(2026, 12, 7)             # no holiday in between
    assert business_days_before(date(2026, 11, 30), 5) == date(2026, 11, 20)            # skips Thanksgiving


def test_co_investigators_get_research_plan_and_budget_uploads(pi1, pi2):
    read_announcement(pi1)
    by = {(i["doc_key"], i["person_name"]) for i in items(pi1)}
    assert {("coi_research_plan", "Dr. Elena Rossi"), ("coi_budget", "Dr. Elena Rossi")} <= by      # the Co-I
    assert not any(k in ("coi_research_plan", "coi_budget") and n != "Dr. Elena Rossi" for k, n in by)   # nobody else
    theirs = {i["doc_key"]: i for i in pi2.get("/api/checklist/mine").json()}
    plan = theirs["coi_research_plan"]
    r = pi2.post(f"/api/checklist/items/{plan['id']}/upload", files={"file": ("plan.pdf", PDF_BYTES, "application/pdf")})
    assert r.status_code == 200 and r.json()["status"] == "Done"
    budget = theirs["coi_budget"]
    assert budget["title"] == "Budget for their part of the work"
    r = pi2.post(f"/api/checklist/items/{budget['id']}/upload", files={"file": ("budget.pdf", PDF_BYTES, "application/pdf")})
    assert r.status_code == 200 and r.json()["status"] == "Done"
    pi_items = {(i["doc_key"], i["person_name"]): i for i in items(pi1)}
    assert pi_items[("budget", None)]["status"] == "To do"        # the Co-I's upload never ticks the PI's own budget
