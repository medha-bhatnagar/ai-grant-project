"""The chat's view of applications (my_applications / application_status): same data and permission checks
as the Applications tab, read from this app's SQLite database."""
import json

import judge
from backend import db
from backend import team   # noqa: F401  (registers the services)
import form_builder


def _judge(user):
    j = judge.Judge.__new__(judge.Judge)   # no model: the tools only
    j.user = user
    return j


def test_my_applications_lists_owned_ones(app_started):
    pi1 = db.find_user("pi.demo1")
    rows = json.loads(_judge(pi1)._app_service("applications"))
    assert {"SAMPLE-001", "SAMPLE-003"} <= {r["id"] for r in rows} and all(r["mine"] for r in rows)


def test_owner_sees_the_whole_application(app_started):
    pi1 = db.find_user("pi.demo1")
    out = json.loads(_judge(pi1)._app_service("application", "sample-001"))
    assert out["id"] == "SAMPLE-001" and "team" in out and "checklist_open" in out
    assert any(d["name"] == "Budget justification" for d in out["documents"])


def test_others_and_unknown_ids_are_refused(app_started):
    pi2 = db.find_user("pi.demo2")
    assert _judge(pi2)._app_service("application", "SAMPLE-001").startswith("ERROR")   # not on its team
    assert _judge(pi2)._app_service("application", "SAMPLE-999").startswith("ERROR")
    assert _judge(None)._app_service("applications").startswith("ERROR")              # not signed in


def test_services_registered():
    assert {"applications", "application"} <= set(form_builder.SERVICE)
