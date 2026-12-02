"""My Forms: who sees which form, answer checks, sending to the team, and the Form Builder agent.
No database server and no model are needed: the grant team and the model's replies are faked."""
import pytest

from backend import forms
from tests.conftest import invite_guest, sign_in, verify_guest

import form_builder

TEAM = [{"request_id": "SAMPLE-001", "person_id": "P001", "name": "Dr. Maria Alvarez", "role": "PI",
         "email": "malvarez@example.org", "institution": "UConn Health"},
        {"request_id": "SAMPLE-001", "person_id": "P005", "name": "Dr. Elena Rossi", "role": "Co-Investigator",
         "email": "erossi@example.org", "institution": "UConn Health"},
        {"request_id": "SAMPLE-001", "person_id": "P008", "name": "Dr. Aisha Rahman", "role": "Collaborator",
         "email": "collab@example.org", "institution": "Partner University (external)"}]


@pytest.fixture(autouse=True)
def fake_mongo(monkeypatch):
    monkeypatch.setattr(form_builder, "team_members", lambda request_id: [m for m in TEAM if m["request_id"] == request_id])
    monkeypatch.setattr(form_builder, "save_opportunity", lambda *a, **k: None)
    monkeypatch.setattr(forms, "_default_due", lambda opportunity_id: None)


def mine(client):
    r = client.get("/api/forms/mine")
    assert r.status_code == 200, r.text
    return r.json()


def ready_made(client):
    """The seeded RFA-HG-27-007 form, as the owner of SAMPLE-001 sees it."""
    t = client.get("/api/forms/applications/SAMPLE-001/overview").json()["templates"]
    return next(x for x in t if x["source"] == "manual" and x["opportunity_id"] == "RFA-HG-27-007")


def send_ready_made(pi1):
    r = pi1.post("/api/forms/applications/SAMPLE-001/send", json={"template_id": ready_made(pi1)["id"]})
    assert r.status_code == 200, r.text
    return r.json()


def test_every_investigator_gets_one_general_form(pi1):
    first, second = mine(pi1), mine(pi1)
    assert [f["kind"] for f in first] == ["general"] and first == second
    assert first[0]["title"] == "General information"


def test_general_form_answers_are_checked_saved_and_submitted(pi1):
    form = mine(pi1)[0]
    bad = pi1.put(f"/api/forms/assignments/{form['id']}/answers", json={"answers": {"email": "not-an-email"}})
    assert bad.status_code == 422 and "email" in bad.json()["detail"]["errors"]
    unknown = pi1.put(f"/api/forms/assignments/{form['id']}/answers", json={"answers": {"salary": 1}})
    assert unknown.status_code == 422
    ok = pi1.put(f"/api/forms/assignments/{form['id']}/answers",
                 json={"answers": {"full_name": "Demo PI One", "email": "pi.demo1@example.com"}})
    assert ok.status_code == 200
    missing = pi1.post(f"/api/forms/assignments/{form['id']}/submit")
    assert missing.status_code == 422 and "organization" in missing.json()["detail"]["errors"]
    done = pi1.post(f"/api/forms/assignments/{form['id']}/submit", json={"answers": {"organization": "uconn_health"}})
    assert done.status_code == 200
    again = pi1.put(f"/api/forms/assignments/{form['id']}/answers", json={"answers": {"phone": "1"}})
    assert again.status_code == 409
    assert pi1.post(f"/api/forms/assignments/{form['id']}/reopen").status_code == 200
    got = pi1.get(f"/api/forms/assignments/{form['id']}").json()
    assert got["can_edit"] and got["answers"]["organization"] == "uconn_health"


def test_other_people_cannot_open_or_change_my_form(pi1, pi2, sps):
    form = mine(pi1)[0]
    assert pi2.get(f"/api/forms/assignments/{form['id']}").status_code == 403
    assert pi2.put(f"/api/forms/assignments/{form['id']}/answers", json={"answers": {}}).status_code == 403
    assert sps.get(f"/api/forms/assignments/{form['id']}").json()["can_edit"] is False
    assert sps.put(f"/api/forms/assignments/{form['id']}/answers", json={"answers": {}}).status_code == 403


def test_owner_sends_the_ready_made_form_to_the_team(pi1, pi2):
    out = send_ready_made(pi1)
    assert out["sent_to"] == ["Dr. Maria Alvarez", "Dr. Elena Rossi"]          # linked by people.json login_id
    assert out["needs_an_invitation"] == ["Dr. Aisha Rahman"]                 # no account yet
    assert send_ready_made(pi1)["already_had_it"] == ["Dr. Maria Alvarez", "Dr. Elena Rossi"]
    # The contributor sees the form even though SAMPLE-001 isn't one of "their" applications.
    assert "SAMPLE-001" not in [a["id"] for a in pi2.get("/api/collaboration/applications").json()]
    theirs = [f for f in mine(pi2) if f["kind"] == "announcement"]
    assert len(theirs) == 1 and theirs[0]["team_role"] == "Co-Investigator" and theirs[0]["application_id"] == "SAMPLE-001"
    assert any("My forms" in n["message"] for n in pi2.get("/api/collaboration/notifications").json())


def test_role_decides_which_questions_are_required(pi1, pi2):
    send_ready_made(pi1)
    contributor = next(f for f in mine(pi2) if f["kind"] == "announcement")
    r = pi2.post(f"/api/forms/assignments/{contributor['id']}/submit", json={"answers": {"site": "uconn_health"}})
    errors = r.json()["detail"]["errors"]
    assert "person_months" in errors and "era_commons_id" not in errors          # eRA Commons is asked of PIs only
    wrong_years = pi2.put(f"/api/forms/assignments/{contributor['id']}/answers",
                          json={"answers": {"person_months": [3, 3]}})
    assert wrong_years.status_code == 422


def test_general_answers_are_offered_not_saved(pi1):
    general = mine(pi1)[0]
    pi1.put(f"/api/forms/assignments/{general['id']}/answers",
            json={"answers": {"era_commons_id": "MALVAREZ", "organization": "uconn_health"}})
    send_ready_made(pi1)
    rfa = next(f for f in mine(pi1) if f["kind"] == "announcement")
    got = pi1.get(f"/api/forms/assignments/{rfa['id']}").json()
    assert got["prefill"]["era_commons_id"]["value"] == "MALVAREZ"
    assert got["prefill"]["site"]["value"] == "uconn_health"
    assert got["answers"] == {}


def test_guest_sees_only_their_application_and_no_general_form(pi1):
    send_ready_made(pi1)
    guest = verify_guest(invite_guest(pi1, email="collab@example.org"))
    assert mine(guest) == []                                    # not on the team yet when the form went out
    out = send_ready_made(pi1)
    assert out["sent_to"] == ["Dr. Aisha Rahman"]               # linked by email after accepting the invitation
    forms_ = mine(guest)
    assert [(f["kind"], f["application_id"], f["team_role"]) for f in forms_] == [("announcement", "SAMPLE-001", "Collaborator")]
    assert guest.get("/api/forms/applications/SAMPLE-001/overview").status_code == 403
    assert guest.get("/api/forms/templates").status_code == 403


def test_only_the_owner_or_sps_manages_an_applications_forms(pi1, pi2, sps):
    assert pi2.get("/api/forms/applications/SAMPLE-001/overview").status_code == 403
    assert pi2.post("/api/forms/applications/SAMPLE-001/send", json={"template_id": 2}).status_code == 403
    send_ready_made(pi1)
    staff = sps.get("/api/forms/applications/SAMPLE-001/overview").json()
    assert {a["user_name"] for a in staff["assignments"]} == {"Demo PI One", "Demo PI Two"}
    one = staff["assignments"][0]
    assert sps.get(f"/api/forms/applications/SAMPLE-001/assignments/{one['id']}/answers").status_code == 200


ANNOUNCEMENT = (
    "<html><body><h1>Part 1. Overview Information</h1><p>Funding Opportunity Title Test Centers (UM1) Activity Code "
    "UM1 Research Project</p><p>Funding Opportunity Number RFA-XX-27-001</p><p>Application Due Dates December 14, "
    "2026</p><p>Section II. Award Information</p><p>Application budgets are limited to $500,000 direct costs. "
    "The maximum project period is 5 years.</p><p>Section III. Eligibility Information</p><p>Higher education "
    "institutions may apply.</p><p>Section IV. Application and Submission Information</p><p>Budgets should include "
    "support for a dedicated Project Manager who will devote a minimum of 6 person months, based on a 12-month "
    "calendar.</p><p>For single PD/PI applications, the PD/PI is expected to devote at least 3 person months.</p>"
    + "<p>Other instructions follow the How to Apply guide.</p>" * 40
    + "<p>Section V. Application Review Information</p><p>Reviewers will score.</p></body></html>")


def fake_model(calls):
    def ask_json(model_name, system, user, schema):
        calls.append(model_name)
        if "requirements" in schema["properties"]:
            return {"requirements": [
                {"category": "personnel", "requirement": "Project Manager at 6 person-months",
                 "source_quote": "Budgets should include support for a dedicated Project Manager who will devote "
                                 "a minimum of 6 person months"},
                {"category": "budget", "requirement": "Budget cap", "source_quote":
                    "Application budgets are limited to $500,000 direct costs."},
                {"category": "other", "requirement": "Made up", "source_quote": "Every PI must own a boat."}]}
        return {"rules": [
            {"catalog_key": "project_manager", "params": {"min_person_months": 6}, "unclear": False,
             "source_quote": "Budgets should include support for a dedicated Project Manager who will devote a "
                             "minimum of 6 person months"},
            {"catalog_key": "direct_cost_cap", "params": {"amount": 500000}, "unclear": False,
             "source_quote": "Application budgets are limited to $500,000 direct costs."},
            {"catalog_key": "data_submitter", "params": {}, "unclear": False,
             "source_quote": "Every center must have a data submitter."}]}
    return ask_json


def test_form_builder_drafts_a_form_that_must_be_approved(pi1, monkeypatch):
    calls = []
    monkeypatch.setattr(form_builder, "ask_json", fake_model(calls))
    r = pi1.post("/api/forms/applications/SAMPLE-001/generate",
                 files={"file": ("RFA-XX-27-001.html", ANNOUNCEMENT.encode(), "text/html")})
    assert r.status_code == 200, r.text
    assert r.json()["model"] == "llama3.1:8b"
    run = pi1.get(f"/api/forms/agent/runs/{r.json()['agent_run_id']}").json()      # background task has run
    assert run["status"] == "done", run
    assert set(calls) == {"llama3.1:8b"}                                         # local model only
    template = pi1.get(f"/api/forms/templates/{run['template_id']}").json()
    assert template["status"] == "draft" and template["opportunity_id"] == "RFA-XX-27-001"
    keys = [f.get("key") for f in template["fields"]]
    assert "project_manager" in keys and "data_submitter" not in keys            # the invented quote was dropped
    assert not any(q["source_quote"] == "Every PI must own a boat." and q["quote_found"] for q in template["requirements"])
    cap = next(x for x in template["rules"] if x["catalog_key"] == "direct_cost_cap")
    assert "per year" in cap["flag"]                                             # ambiguous: flagged, not guessed
    assert "6 person-months" in next(f for f in template["fields"] if f.get("key") == "project_manager")["help"]
    refused = pi1.post("/api/forms/applications/SAMPLE-001/send", json={"template_id": template["id"]})
    assert refused.status_code == 409                                            # drafts are never sent
    assert pi1.post(f"/api/forms/templates/{template['id']}/approve").status_code == 200
    assert pi1.post("/api/forms/applications/SAMPLE-001/send", json={"template_id": template["id"]}).json()["sent_to"]


def test_form_builder_failure_is_reported_not_stuck(pi1, monkeypatch):
    def down(*a, **k):
        raise form_builder.judge.LLMError("The local model isn't reachable. Is Ollama running?")
    monkeypatch.setattr(form_builder, "ask_json", down)
    r = pi1.post("/api/forms/applications/SAMPLE-001/generate",
                 files={"file": ("nofo.html", ANNOUNCEMENT.encode(), "text/html")})
    run = pi1.get(f"/api/forms/agent/runs/{r.json()['agent_run_id']}").json()
    assert run["status"] == "failed" and "Ollama" in run["error"]


def test_generate_needs_an_announcement_and_the_right_person(pi1, pi2):
    assert pi1.post("/api/forms/applications/SAMPLE-001/generate").status_code == 422
    assert pi1.post("/api/forms/applications/SAMPLE-001/generate",
                    files={"file": ("x.exe", b"MZ", "application/octet-stream")}).status_code == 415
    assert pi2.post("/api/forms/applications/SAMPLE-001/generate",
                    files={"file": ("n.html", ANNOUNCEMENT.encode(), "text/html")}).status_code == 403


def test_draft_edits_are_checked(pi1, monkeypatch):
    monkeypatch.setattr(form_builder, "ask_json", fake_model([]))
    r = pi1.post("/api/forms/applications/SAMPLE-001/generate",
                 files={"file": ("n.html", ANNOUNCEMENT.encode(), "text/html")})
    template_id = pi1.get(f"/api/forms/agent/runs/{r.json()['agent_run_id']}").json()["template_id"]
    fields = pi1.get(f"/api/forms/templates/{template_id}").json()["fields"]
    bad = pi1.put(f"/api/forms/templates/{template_id}", json={"fields": [{"key": "x", "type": "script", "label": "x"}]})
    assert bad.status_code == 422
    ok = pi1.put(f"/api/forms/templates/{template_id}", json={"fields": fields[:3], "title": "Shorter"})
    assert ok.status_code == 200
    assert pi1.get(f"/api/forms/templates/{template_id}").json()["title"] == "Shorter"


def test_a_cut_off_model_answer_keeps_its_complete_items():
    cut = '{"requirements": [{"category": "effort", "requirement": "a", "source_quote": "q1"}, {"category": "oth'
    assert form_builder.salvage_list(cut, form_builder.REQUIREMENTS_SCHEMA) == {
        "requirements": [{"category": "effort", "requirement": "a", "source_quote": "q1"}]}
    assert form_builder.salvage_list("nonsense", form_builder.REQUIREMENTS_SCHEMA) is None


def test_one_slow_part_doesnt_lose_the_rest(monkeypatch):
    calls = []

    def flaky(model_name, system, user, schema):
        calls.append(user)
        if len(calls) == 1:
            raise form_builder.judge.LLMError("The local model took longer than 5 minutes on one part.")
        return {"requirements": [{"category": "other", "requirement": "Applications are due soon", "source_quote": "Applications are due"}]}
    monkeypatch.setattr(form_builder, "ask_json", flaky)
    found = form_builder.extract_requirements({"II": "Award text.", "IV": "Applications are due soon."}, "m", lambda t: None)
    assert len(calls) == 2 and len(found) == 1
    monkeypatch.setattr(form_builder, "ask_json", lambda *a: (_ for _ in ()).throw(form_builder.judge.LLMError("down")))
    with pytest.raises(form_builder.judge.LLMError):
        form_builder.extract_requirements({"II": "x"}, "m", lambda t: None)


def test_echoed_instructions_and_unrelated_document_quotes_are_dropped(monkeypatch):
    replies = iter([{"requirements": [
        {"category": "other", "requirement": "meetings and travel", "source_quote": "Applications are due"},
        {"category": "other", "requirement": "Applications close in December", "source_quote": "Applications are due"}]}])
    monkeypatch.setattr(form_builder, "ask_json", lambda *a: next(replies))
    found = form_builder.extract_requirements({"IV": "Applications are due soon."}, "m", lambda t: None)
    assert [f["requirement"] for f in found] == ["Applications close in December"]
    text = "Human subjects research needs IRB approval. Applications are due soon."
    reqs = [{"category": "other", "requirement": "x", "source_quote": q, "quote_found": True}
            for q in ("Human subjects research needs IRB approval.", "Applications are due soon.")]
    monkeypatch.setattr(form_builder, "ask_json", lambda *a: {"documents": [
        {"doc_key": "letters", "source_quote": "Applications are due soon."},
        {"doc_key": "human_subjects", "source_quote": "Human subjects research needs IRB approval."}]})
    assert [d["doc_key"] for d in form_builder.map_documents(reqs, text, "m", lambda t: None)] == ["human_subjects"]


def test_numbers_must_be_in_the_quote_and_later_sentences_fill_them_in(monkeypatch):
    assert form_builder.number_in_quote(2000000, "Budgets are limited to $2M in direct costs per year")
    assert form_builder.number_in_quote(20, "20% of the direct costs must be allocated")
    assert not form_builder.number_in_quote(0, "The Project Manager is expected to devote a minimum of 4 person months")
    text = ("The PD(s)/PI(s) must designate a dedicated Project Manager. "
            "The Project Manager is expected to devote a minimum of 4 person months.")
    reqs = [{"category": "personnel", "requirement": "x", "source_quote": q, "quote_found": True}
            for q in ("The PD(s)/PI(s) must designate a dedicated Project Manager.",
                      "The Project Manager is expected to devote a minimum of 4 person months.")]
    monkeypatch.setattr(form_builder, "ask_json", lambda *a: {"rules": [
        {"catalog_key": "project_manager", "params": {"min_person_months": 0}, "unclear": False,
         "source_quote": "The PD(s)/PI(s) must designate a dedicated Project Manager."},
        {"catalog_key": "project_manager", "params": {"min_person_months": 4}, "unclear": False,
         "source_quote": "The Project Manager is expected to devote a minimum of 4 person months."}]})
    rules = form_builder.map_rules(reqs, text, "m", lambda t: None)
    assert len(rules) == 1 and rules[0]["params"] == {"min_person_months": 4}
    assert "4 person months" in rules[0]["source_quote"]


def test_announcement_number_title_and_project_period_are_read():
    m = form_builder.metadata("Notice Number: PAR-25-123\nFunding Opportunity Title Pilot Studies in Genomics\n"
                              "Activity Code R21 ... The maximum project period is 12 months.")
    assert m["opportunity_id"] == "PAR-25-123" and m["title"] == "Pilot Studies in Genomics"
    assert m["project_years"] == 1
    assert form_builder.project_years("The scope of the proposed project should determine the project period. "
                                      "The maximum project period is 5 years.") == 5
    assert form_builder.project_years("Award Project Period\nThe maximum project period is five years.") == 5
    assert form_builder.project_years("no period stated") is None


def test_past_due_dates_are_skipped_and_nofo_numbers_beat_notices():
    from datetime import date
    text = ("Notice Number: NOT-TR-26-007. This notice concerns PAR-26-115.\n"
            "Application Due Date(s): January 22, 2025; February 16, 2027\n")
    m = form_builder.metadata(text, today=date(2026, 11, 30))
    assert m["opportunity_id"] == "PAR-26-115" and m["due_date"] == "2027-02-16"
    assert form_builder.metadata("Notice Number: NOT-TR-26-007. Due Date: January 22, 2025",
                                 today=date(2026, 11, 30)) == {**m, "opportunity_id": "NOT-TR-26-007", "due_date": None,
                                                                "title": None, "agency": None}
