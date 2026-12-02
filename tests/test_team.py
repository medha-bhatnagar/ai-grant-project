"""Applications page: starting an application from an announcement and adding/removing team members.
The grants database (Mongo team list) and the model are faked; the team list is shared the same way the
chat assistant shares it, through the Judge's add_team_member / remove_team_member."""
import pytest

from tests.test_forms import ANNOUNCEMENT, fake_model

import form_builder
import judge as judge_engine

TEAM_DB = []


@pytest.fixture(autouse=True)
def fake_grants_db(monkeypatch):
    TEAM_DB.clear()

    def add(request_id, person_id, role, invited_by=""):
        person = next((p for p in judge_engine.load_people() if p["id"] == person_id), None)
        if not person:
            return f"ERROR: no person with id {person_id!r} in the people file."
        if role not in judge_engine.TEAM_ROLES:
            return "ERROR: role must be one of PI, Co-Investigator, Collaborator."
        if any(m["request_id"] == request_id and m["person_id"] == person_id for m in TEAM_DB):
            return f"{person['name']} is already on the team for {request_id}."
        TEAM_DB.append({"request_id": request_id, "person_id": person_id, "name": person["name"], "role": role,
                        "email": person["email"], "institution": person["institution"]})
        return f"Added {person['name']} to {request_id} as {role}. They now appear on the Collaboration page."

    def remove(request_id, person_id):
        before = len(TEAM_DB)
        TEAM_DB[:] = [m for m in TEAM_DB if not (m["request_id"] == request_id and m["person_id"] == person_id)]
        return f"Removed {person_id} from {request_id}." if len(TEAM_DB) < before else f"{person_id} isn't on the team."

    monkeypatch.setattr(judge_engine, "add_team_member", add)
    monkeypatch.setattr(judge_engine, "remove_team_member", remove)
    monkeypatch.setattr(form_builder, "team_members", lambda request_id: [m for m in TEAM_DB if m["request_id"] == request_id])
    monkeypatch.setattr(form_builder, "save_opportunity", lambda *a, **k: None)
    monkeypatch.setattr(form_builder, "ask_json", fake_model([]))


def start(client, name=""):
    r = client.post("/api/forms/applications", data={"title": name},
                    files={"file": ("RFA-XX-27-001.html", ANNOUNCEMENT.encode(), "text/html")})
    assert r.status_code == 200, r.text
    return r.json()


def page(client, app):
    r = client.get(f"/api/forms/applications/{app}/page")
    assert r.status_code == 200, r.text
    return r.json()


def test_an_announcement_starts_a_new_application(pi1, pi2):
    out = start(pi1)
    app = out["application_id"]
    assert app == "SAMPLE-101" and out["opportunity_id"] == "RFA-XX-27-001"
    assert [m["person_id"] for m in TEAM_DB] == ["P001"]                  # the owner is on the shared team list as PI
    assert pi1.get(f"/api/forms/agent/runs/{out['agent_run_id']}").json()["status"] == "done"
    p = page(pi1, app)
    assert p["dates"]["sponsor_due"] == "2026-12-14" and p["dates"]["sps_internal"] == "2026-12-07"
    assert p["questions"] and p["questions"]["status"] == "draft" and p["questions"]["count"] > 0
    assert [(t["role"], t["is_owner"], t["status"]) for t in p["team"]] == [("PI", True, "not_sent")]
    listed = {a["id"]: a for a in pi1.get("/api/forms/my-applications").json()}
    assert app in listed and listed[app]["team_size"] == 1
    assert start(pi1, name="My own name")["application_id"] == "SAMPLE-102"
    assert pi2.get(f"/api/forms/applications/{app}/page").status_code == 403


def test_adding_and_removing_a_person(pi1, pi2):
    app = start(pi1)["application_id"]
    r = pi1.post(f"/api/forms/applications/{app}/team", json={"person_id": "P005", "role": "Co-Investigator"})
    assert r.status_code == 200, r.text
    rossi = next(t for t in page(pi1, app)["team"] if t["person_id"] == "P005")
    assert rossi["status"] == "not_sent" and rossi["user_id"]                 # pi.demo2 has an account
    items = pi1.get(f"/api/checklist/applications/{app}").json()["items"]
    assert any(i["doc_key"] == "biosketch" and i["person_name"] == "Dr. Elena Rossi" for i in items)

    tpl = page(pi1, app)["questions"]["template_id"]
    r = pi1.post(f"/api/forms/applications/{app}/send", json={"template_id": tpl, "approve_draft": True})
    assert r.status_code == 200, r.text
    assert "Dr. Elena Rossi" in r.json()["sent_to"]
    assert any(f["application_id"] == app for f in pi2.get("/api/forms/mine").json())
    assert page(pi1, app)["questions"]["status"] == "approved"

    r = pi1.delete(f"/api/forms/applications/{app}/team/P005")
    assert r.status_code == 200, r.text
    assert all(t["person_id"] != "P005" for t in page(pi1, app)["team"])
    assert not any(f["application_id"] == app for f in pi2.get("/api/forms/mine").json())
    items = pi1.get(f"/api/checklist/applications/{app}").json()["items"]
    assert not any(i["person_name"] == "Dr. Elena Rossi" for i in items)


def test_team_changes_are_checked(pi1, pi2):
    app = start(pi1)["application_id"]
    assert pi1.post(f"/api/forms/applications/{app}/team", json={"person_id": "P999", "role": "PI"}).status_code == 422
    assert pi1.post(f"/api/forms/applications/{app}/team", json={"person_id": "P005", "role": "Boss"}).status_code == 422
    assert pi1.delete(f"/api/forms/applications/{app}/team/P001").status_code == 409     # the owner stays
    assert pi2.post(f"/api/forms/applications/{app}/team", json={"person_id": "P005", "role": "Collaborator"}).status_code == 403
    assert pi2.post("/api/forms/applications", files={"file": ("x.exe", b"MZ", "application/octet-stream")}).status_code == 415


def test_people_search(pi1):
    found = pi1.get("/api/forms/people", params={"q": "rossi"}).json()
    assert [p["id"] for p in found] == ["P005"]
    assert len(pi1.get("/api/forms/people").json()) == len(judge_engine.load_people())


def test_without_the_grants_database_the_team_cant_change(pi1, monkeypatch):
    def down(*a):
        raise FileNotFoundError("mongosh")
    monkeypatch.setattr(judge_engine, "add_team_member", down)
    out = start(pi1)                                                         # the application still starts
    assert out["team_note"]
    r = pi1.post(f"/api/forms/applications/{out['application_id']}/team", json={"person_id": "P005", "role": "Collaborator"})
    assert r.status_code == 503 and "university server" in r.json()["detail"]

    def unreadable(request_id):
        raise form_builder.FormBuilderError("The grant team list can't be read right now.")
    monkeypatch.setattr(form_builder, "team_members", unreadable)
    assert page(pi1, out["application_id"])["team_editable"] is False


def test_adding_someone_before_any_announcement_still_gives_them_their_items(pi1, pi2):
    TEAM_DB.append({"request_id": "SAMPLE-001", "person_id": "P001", "name": "Dr. Maria Alvarez", "role": "PI",
                    "email": "x", "institution": "UConn Health"})
    r = pi1.post("/api/forms/applications/SAMPLE-001/team", json={"person_id": "P005", "role": "Co-Investigator"})
    assert r.status_code == 200, r.text
    mine = {i["doc_key"] for i in pi2.get("/api/checklist/mine").json() if i["application_id"] == "SAMPLE-001"}
    assert {"team_form", "biosketch", "security_training"} <= mine


def test_team_members_see_the_application_in_their_list(pi1, pi2):
    app = start(pi1)["application_id"]
    pi1.post(f"/api/forms/applications/{app}/team", json={"person_id": "P005", "role": "Co-Investigator"})
    listed = {a["id"]: a for a in pi2.get("/api/forms/my-applications").json()}
    assert app in listed and listed[app]["mine"] is False
    assert listed[app]["my_role"] == "Co-Investigator" and listed[app]["my_items"] >= 3
    assert listed[app]["dates"]["team_due"] == "2026-11-30"
    assert all(a["mine"] for a in pi1.get("/api/forms/my-applications").json())


def test_a_test_application_can_be_deleted(pi1, capsys, monkeypatch):
    from backend import delete_application as d
    monkeypatch.setattr(d, "remove_team_list", lambda app: "grants database: skipped in tests")
    app = start(pi1)["application_id"]
    pi1.post(f"/api/forms/applications/{app}/team", json={"person_id": "P005", "role": "Co-Investigator"})
    assert d.main([app]) == 0 and "Nothing deleted" in capsys.readouterr().out          # dry run first
    assert pi1.get(f"/api/forms/applications/{app}/page").status_code == 200
    assert d.main([app, "--yes"]) == 0
    assert pi1.get(f"/api/forms/applications/{app}/page").status_code == 404
    assert app not in {a["id"] for a in pi1.get("/api/forms/my-applications").json()}
    assert d.main(["SAMPLE-001", "--yes"]) == 1                                            # seeded demo data stays


def test_archive_hides_restore_brings_back_and_delete_needs_archive_and_name(pi1, pi2, monkeypatch):
    from backend import delete_application as d
    monkeypatch.setattr(d, "remove_team_list", lambda app: "skipped in tests")
    out = start(pi1)
    app, title = out["application_id"], out["title"]
    pi1.post(f"/api/forms/applications/{app}/team", json={"person_id": "P005", "role": "Co-Investigator"})
    assert pi2.post(f"/api/forms/applications/{app}/archive").status_code == 403          # only the owner
    assert pi1.post(f"/api/forms/applications/{app}/delete", json={"confirm_title": title}).status_code == 409
    assert pi1.post(f"/api/forms/applications/{app}/archive").status_code == 200
    gone = lambda client, path: all(app != (x.get("application_id") or x.get("id")) for x in client.get(path).json())
    for path in ("/api/forms/my-applications", "/api/checklist/mine", "/api/checklist/deadlines",
                 "/api/collaboration/applications"):
        assert gone(pi1, path), path
    assert gone(pi2, "/api/forms/my-applications") and gone(pi2, "/api/checklist/mine")
    assert [a["id"] for a in pi1.get("/api/forms/archived-applications").json()] == [app]
    assert pi1.post(f"/api/forms/applications/{app}/restore").status_code == 200
    assert not gone(pi1, "/api/forms/my-applications")
    pi1.post(f"/api/forms/applications/{app}/archive")
    assert pi1.post(f"/api/forms/applications/{app}/delete", json={"confirm_title": "wrong"}).status_code == 422
    assert pi1.post(f"/api/forms/applications/{app}/delete", json={"confirm_title": title}).status_code == 200
    assert pi1.get(f"/api/forms/applications/{app}/page").status_code == 404
    assert pi1.get("/api/forms/archived-applications").json() == []
