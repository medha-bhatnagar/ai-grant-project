"""The project team's own accounts (private/team.csv) and emailing them through the Judge."""
import json

import pytest

import judge
import team_accounts
from backend import db
from tests.conftest import sign_in

ROWS = [   # what MariaDB's Affiliation table returns (column names as in the team's table)
    {"Name": "Test Person One", "Email": "one@example.edu", "netID": "tst00001", "Phone#": "555-0101", "title": "Student"},
    {"Name": "Test Person Two", "Email": "two@example.edu", "netID": "TST00002", "Phone#": None, "title": "Student"},
    {"Name": "Real Faculty", "Email": "faculty@example.edu", "netID": "fac00009", "Phone#": "", "title": "Professor"},
    {"Name": "", "Email": "", "netID": "tst00003", "Phone#": "", "title": ""},
    {"Name": "Somebody Else", "Email": "else@example.edu", "netID": "pi.demo1", "Phone#": "", "title": ""},
]


@pytest.fixture
def team_file(monkeypatch):
    """TEAM_NETIDS set and MariaDB faked (the real one is only on the VM)."""
    monkeypatch.setenv("TEAM_NETIDS", "tst00001, tst00002,tst00003 pi.demo1")
    monkeypatch.setattr(team_accounts, "_fetch_rows", lambda: ROWS)
    monkeypatch.setitem(team_accounts._cache, "people", None)
    yield


def test_only_listed_netids_with_name_and_email(team_file):
    people = team_accounts.read()
    assert [p["login_id"] for p in people] == ["tst00001", "tst00002", "pi.demo1"]   # not fac00009, not the blank row
    assert people[0]["phone"] == "555-0101" and all(p["can_be_pi"] and p["team_account"] for p in people)


def test_no_netids_or_no_mariadb_means_no_team_accounts(monkeypatch):
    monkeypatch.setitem(team_accounts._cache, "people", None)
    monkeypatch.delenv("TEAM_NETIDS", raising=False)
    assert team_accounts.read() == []
    monkeypatch.setenv("TEAM_NETIDS", "tst00001")

    def down():
        raise OSError("connection refused")
    monkeypatch.setattr(team_accounts, "_fetch_rows", down)
    assert team_accounts.read() == []
    assert any(p["login_id"] == "pi.demo1" for p in judge.load_people())   # the demo people still work


def test_team_accounts_become_pi_sign_ins(team_file, app_started):
    one = db.find_user("tst00001")
    assert one and one["role"] == "pi" and one["display_name"] == "Test Person One"
    assert db.find_user("fac00009") is None
    c = sign_in("tst00002")
    assert c.get("/api/me").status_code == 200


def test_directory_keeps_demo_people_and_adds_the_team(team_file):
    people = judge.load_people()
    ids = [p["id"] for p in people]
    assert "P001" in ids and "P005" in ids                       # people.json, unchanged
    assert "tst00001" in ids and "tst00002" in ids               # the team file
    demo1 = [p for p in people if p.get("login_id") == "pi.demo1"]
    assert len(demo1) == 1 and demo1[0]["name"] == "Dr. Maria Alvarez"   # people.json wins over a duplicate row
    assert "tst00001" in judge.find_person("Person One")


def _judge(user=None):
    j = judge.Judge.__new__(judge.Judge)   # no model: the tools only
    j.turn, j.pending, j.user, j.message = 1, None, user, ""
    return j


def test_custom_emails_only_to_team_accounts(team_file):
    j = _judge({"display_name": "Test Person One", "email": "one@example.edu"})
    out = json.loads(j._draft_custom_emails({"emails": [
        {"to": "Person Two", "subject": "Budget", "body": "The draft is ready."},
        {"to": "tst00001", "subject": "Budget", "body": "Copy for me."}]}))
    assert [d["to"] for d in out["drafts"]] == ["Test Person Two <two@example.edu>", "Test Person One <one@example.edu>"]
    assert out["replies_go_to"] == "one@example.edu" and "Sent by Test Person One from HuskyGrant" in out["drafts"][0]["body"]
    # a demo person, real faculty in the table, or an unknown name can't be emailed; nothing is drafted
    err = j._draft_custom_emails({"emails": [{"to": "Maria Alvarez", "subject": "s", "body": "b"}]})
    assert err.startswith("ERROR") and j.pending is None
    err = j._draft_custom_emails({"emails": [{"to": "Real Faculty", "subject": "s", "body": "b"}]})
    assert err.startswith("ERROR")
    err = j._draft_custom_emails({"emails": [{"to": "Test Person", "subject": "s", "body": "b"}]})
    assert "2 match" in err


def test_custom_emails_need_a_later_yes(team_file, monkeypatch):
    import mailer
    sent = []
    monkeypatch.setattr(mailer, "send", lambda to, subject, body, reply_to=None: sent.append((to, reply_to)) or "app@x")
    j = _judge({"display_name": "Test Person One", "email": "one@example.edu"})
    j._draft_custom_emails({"emails": [{"to": "Person Two", "subject": "Hi", "body": "Hello"}]})
    j.message = "yes, send them"
    assert j._send_emails({}).startswith("ERROR")          # same turn: not shown yet
    j.turn += 1
    out = j._send_emails({})
    assert "SENT to Test Person Two" in out and sent == [("two@example.edu", "one@example.edu")]


def test_reply_to_header():
    import base64
    import mailer
    raw = mailer.build_message("app@example.com", "two@example.edu", "Hi", "Hello", "one@example.edu")
    assert b"Reply-To: one@example.edu" in base64.urlsafe_b64decode(raw)
