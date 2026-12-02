"""Document filler: fake administrator data + people's form answers -> filled PDF drafts, checked field by field.
The grants database and the model are faked (see tests/test_team.py); the fake model answers tier-2 matching
from samples/test_forms/answer_key.json, so these tests check the plumbing and every rule in code."""
import io
import json
import re
from pathlib import Path

import pytest
from pypdf import PdfReader

import doc_filler
import form_builder
from tests.test_forms import fake_model
from tests.test_team import fake_grants_db, start   # noqa: F401  (fixture used automatically)

ROOT = Path(__file__).resolve().parent.parent
KEY = json.loads((ROOT / "samples/test_forms/answer_key.json").read_text())


def model_from_answer_key(form_file):
    """A stand-in for llama3.1:8b that answers field matching exactly as the answer key says."""
    expected = KEY[form_file]["fields"]
    announcement_model = fake_model([])

    def ask_json(model_name, system, user, schema):
        if "matches" not in schema["properties"]:
            return announcement_model(model_name, system, user, schema)
        names = json.loads(user.split("FIELDS:\n", 1)[1])
        out = []
        for f in names:
            want = expected.get(f["field"])
            if isinstance(want, dict):
                out.append({"field": f["field"], "key": want["key"], "check_when": want["check_when"]})
            else:
                out.append({"field": f["field"], "key": want or "none"})
        return {"matches": out}
    return ask_json


def upload(client, app, path, name):
    r = client.post("/api/collaboration/documents", data={"application_id": app, "name": name, "category": "Form"},
                    files={"file": (Path(path).name, Path(path).read_bytes(), "application/pdf")})
    assert r.status_code in (200, 201), r.text
    return r.json().get("id") or r.json().get("document", {}).get("id")


def fill(client, app, doc_id, **body):
    r = client.post(f"/api/fill/applications/{app}/documents/{doc_id}", json=body)
    assert r.status_code == 200, r.text
    run = client.get(f"/api/fill/runs/{r.json()['run_id']}").json()
    assert run["status"] == "done", run
    return run["filled"]


def draft_fields(client, filled):
    r = client.get(f"/api/fill/filled/{filled['id']}/file")
    assert r.status_code == 200, r.text
    return {k: str(v.get("/V") or "") for k, v in (PdfReader(io.BytesIO(r.content)).get_fields() or {}).items()}


@pytest.fixture
def application(pi1, pi2, monkeypatch):
    monkeypatch.setattr(form_builder, "ask_json", fake_model([]))
    app = start(pi1)["application_id"]
    for pid in ("P005", "P008"):
        r = pi1.post(f"/api/forms/applications/{app}/team", json={"person_id": pid, "role": "Co-Investigator"})
        assert r.status_code == 200, r.text
    general = next(f for f in pi2.get("/api/forms/mine").json() if f["kind"] == "general")
    r = pi2.put(f"/api/forms/assignments/{general['id']}/answers", json={"answers": {
        "full_name": "Elena Rossi, PhD", "email": "erossi@example.org", "phone": "860-555-0105",
        "era_commons_id": "EROSSI_DEMO", "orcid": "0000-0000-0000-0005", "department": "Biostatistics Center",
        "title": "Biostatistician", "organization": "uconn_health", "research_security_training_date": "2026-09-15"}})
    assert r.status_code == 200, r.text
    return app


def test_known_form_icf_for_an_outside_collaborator(pi1, application):
    doc = upload(pi1, application, ROOT / "forms/icf_subrecipient.pdf", "ICF Subrecipient form")
    filled = fill(pi1, application, doc, person_id="P008")
    assert filled["tier"] == "known form" and filled["form_id"] == "icf_subrecipient"
    v = draft_fields(pi1, filled)
    assert v["I"] == "Partner University (DEMO)" and v["UEI"] == "DEMOUEI00002" and v["FEIN"] == "00-0000002"
    assert v["CONGRESSIONAL"] == "Providence" and v["PHONE"] == "RI" and v["FAX"] == "02900"   # misnamed boxes
    assert v["Subrecipient PI"] == "Dr. Aisha Rahman" and v["Admin Contact"] == "Alex Grant"
    assert v["Signing Official Name"] == "Morgan Sample" and v["Yes skip to SUBRECIPIENT CERTIFICATION"] == "/On"
    assert v["Signature30"] == "" and v["Total Costs"] == "" and v["Date"] == ""
    rows = {r["field"]: r for r in filled["report"]}
    assert rows["Signature30"]["status"] == "signature" and rows["Total Costs"]["status"] == "needs_you"
    assert rows["UEI"]["source"] == "Partner University (DEMO) administrator data"


def test_unknown_form_matched_by_the_model_for_yourself(pi1, pi2, application, monkeypatch):
    doc = upload(pi1, application, ROOT / "samples/test_forms/test_key_personnel.pdf", "Key personnel sheet")
    monkeypatch.setattr(form_builder, "ask_json", model_from_answer_key("test_key_personnel.pdf"))
    filled = fill(pi2, application, doc)                      # no person given: yourself
    assert filled["tier"] == "AI matching" and filled["for_person"] == "Dr. Elena Rossi"
    v = draft_fields(pi2, filled)
    assert v["F01"] == "Elena Rossi, PhD" and v["F07"] == "EROSSI_DEMO" and v["F13"] == "2026-09-15"
    assert v["F09"] and v["F10"] == "RFA-XX-27-001" and v["F11"] == "Co-Investigator"
    assert v["F15"] == "" and v["F14"] == "" and v["F16"] == ""          # signature, chair, date: for a person
    # a draft never completes a checklist item
    items = pi2.get("/api/checklist/mine").json()
    assert all(i["status"] == "To do" for i in items if i["application_id"] == application)
    # team members can only fill their own; the PI can fill anyone's
    r = pi2.post(f"/api/fill/applications/{application}/documents/{doc}", json={"person_id": "P008"})
    assert r.status_code == 403


def test_model_picks_are_checked_in_code(monkeypatch):
    f_text = {"name": "X", "kind": "text", "label": "", "nearby": "", "states": [], "page": 1}
    f_box = {"name": "Y", "kind": "button", "label": "", "nearby": "", "states": ["/Yes"], "page": 1}
    assert doc_filler._check_pick(f_text, {"key": "person.human_subjects"})["status"] == "needs_you"  # yes/no in a text box
    assert doc_filler._check_pick(f_box, {"key": "person.full_name", "check_when": "yes"})["status"] == "needs_you"
    assert doc_filler._check_pick(f_box, {"key": "person.human_subjects"})["status"] == "needs_you"  # no check_when
    assert doc_filler._check_pick(f_text, {"key": "made.up"})["status"] == "needs_you"
    assert doc_filler._check_pick(f_text, {"key": "person.email"}) == {"key": "person.email", "tier": 2}
    sig = {**f_text, "nearby": "Signature of authorized official"}
    assert doc_filler._is_signature(sig) and doc_filler._is_signing_date({**f_text, "nearby": "Date signed"})


def test_real_model_mistakes_are_caught():
    """The picks llama3.1:8b actually got wrong on the VM run of 2 Dec 2026, replayed through code's checks."""
    fields = {}
    for name in ("test_subaward_commitment.pdf", "test_institution_sheet.pdf"):
        fields.update({f["name"]: f for f in doc_filler.read_fields((ROOT / "samples/test_forms" / name).read_bytes())})
    swapped = {"Sub_AdminNm": "grants_admin.name", "Sub_AdminEmail": "grants_admin.email",
               "Sub_AdminPh": "grants_admin.phone", "IDC_Rate": "fa_rate", "Rate_Agr_Dt": "fa_agreement_date"}
    for field, rest in swapped.items():   # the prime's contact/rate on the subrecipient's form -> the subrecipient's
        assert doc_filler._check_pick(fields[field], {"key": f"applicant.{rest}"})["key"] == f"institution.{rest}"
    assert doc_filler._check_pick(fields["Txt1"], {"key": "institution.legal_name"})["key"] == "applicant.legal_name"
    for field, key in (("Budget_Total", "institution.fa_rate"), ("Period_Start", "application.sponsor_due"),
                       ("Period_End", "application.sponsor_due"), ("sps_received", "application.sponsor_due")):
        assert doc_filler._check_pick(fields[field], {"key": key})["status"] == "needs_you", field
    # second VM run (same day): new kinds of mistake
    assert doc_filler._check_pick(fields["PI_Prime"], {"key": "person.full_name"})["key"] == "application.contact_pi"
    for field in ("Sub_AdminNm", "Sub_AdminEmail", "Sub_AdminPh"):
        part = field.replace("Sub_Admin", "")
        rest = {"Nm": "name", "Email": "email", "Ph": "phone"}[part]
        assert doc_filler._check_pick(fields[field], {"key": f"institution.aor.{rest}"})["key"] == f"institution.grants_admin.{rest}"
    yes_box = doc_filler._check_pick(fields["FDP_Y"], {"key": "institution.fdp_clearinghouse", "check_when": "no"})
    no_box = doc_filler._check_pick(fields["FDP_N"], {"key": "institution.fdp_clearinghouse", "check_when": "yes"})
    assert yes_box["check_when"] == "yes" and no_box["check_when"] == "no"
    # third run: the model left the Yes box out; its No box was matched -> same question, same key
    assert doc_filler._check_pick(fields["FDP_Y"], {"key": "institution.fdp_clearinghouse"})["check_when"] == "yes"
    plan = {"FDP_Y": {"status": "needs_you"}, "FDP_N": {"key": "institution.fdp_clearinghouse", "check_when": "no"}}
    doc_filler._pair_boxes([fields["FDP_Y"], fields["FDP_N"]], plan)
    assert plan["FDP_Y"] == {"key": "institution.fdp_clearinghouse", "check_when": "yes", "tier": 2}


def test_every_correct_pick_passes_the_checks():
    for name, spec in KEY.items():
        if name.startswith("_"):
            continue
        fields = {f["name"]: f for f in doc_filler.read_fields((ROOT / "samples/test_forms" / name).read_bytes())}
        for field, want in spec["fields"].items():
            if want and want != "signature":
                item = want if isinstance(want, dict) else {"key": want}
                assert doc_filler._check_pick(fields[field], item).get("key") == item["key"], (name, field)


def test_every_test_form_is_fully_covered_by_its_answer_key():
    for name, spec in KEY.items():
        if name.startswith("_"):
            continue
        fields = {f["name"] for f in doc_filler.read_fields((ROOT / "samples/test_forms" / name).read_bytes())}
        assert fields == set(spec["fields"]), name
        unknown = {v if isinstance(v, str) else v["key"] for v in spec["fields"].values() if v and v != "signature"}
        assert unknown <= set(doc_filler.KEYS), unknown - set(doc_filler.KEYS)


def test_administrator_data_is_fictional_and_loaded(pi1):
    data = pi1.get("/api/fill/institutions").json()
    assert {i["id"] for i in data} == {"uconn-health", "partner-university", "partner-research-institute"}
    assert all(re.fullmatch(r"DEMOUEI\d+", i["uei"]) for i in data)
    assert all("example.org" in c["email"] for i in data for c in i["contacts"].values())
