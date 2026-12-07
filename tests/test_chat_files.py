"""Files attached to the AI chat: read, save into an application, revise a Word file, and save the revision as a
new version only after a yes in a later message."""
import io
import json

from docx import Document

import judge
from backend import chat_files, db


def _docx(*paragraphs):
    d = Document()
    for t in paragraphs:
        d.add_paragraph(t)
    b = io.BytesIO()
    d.save(b)
    return b.getvalue()


AIMS = _docx("Specific Aims", "Aim 1: Identify salivary proteins in 120 adults.", "Power analysis TBD.")


def _attach(client, content=AIMS, name="Specific Aims.docx", session="s1"):
    r = client.post("/api/chat-files", data={"session_id": session},
                    files={"file": (name, content, "application/octet-stream")})
    assert r.status_code == 200, r.text
    return r.json()


def _judge(user, session="s1"):
    j = judge.Judge.__new__(judge.Judge)   # no model: the tools only
    j.user, j.chat_session, j.turn, j.message, j.pending_revision = user, session, 1, "", None
    return j


def test_attach_list_and_private(pi1, pi2):
    f = _attach(pi1)
    assert f["kind"] == "Word document"
    assert [x["id"] for x in pi1.get("/api/chat-files?session_id=s1").json()] == [f["id"]]
    assert pi1.get(f"/api/chat-files/{f['id']}/download").status_code == 200
    assert pi2.get(f"/api/chat-files/{f['id']}/download").status_code == 404      # someone else's chat file
    assert pi1.post("/api/chat-files", data={"session_id": "s1"},
                    files={"file": ("x.xlsx", b"PK\x03\x04", "application/octet-stream")}).status_code == 415
    me = db.find_user("pi.demo1")
    assert f"#{f['id']} Specific Aims.docx (Word document)" in chat_files.context_line(me, "s1")
    assert chat_files.context_line(me, "other chat") == ""


def test_read_and_save(pi1):
    f = _attach(pi1)
    me = db.find_user("pi.demo1")
    j = _judge(me)
    assert "Aim 1: Identify salivary proteins" in j._app_service("chat_read", f"#{f['id']}")
    out = j._app_service("chat_save", f["id"], "sample-001", "Specific Aims draft", "Specific Aims")
    assert "Saved" in out and "SAMPLE-001" in out
    docs = pi1.get("/api/collaboration/documents", params={"application_id": "SAMPLE-001"}).json()
    assert any(d["name"] == "Specific Aims draft" for d in docs)
    other = db.find_user("pi.demo2")
    assert _judge(other)._app_service("chat_read", f["id"]).startswith("ERROR")   # not their file


def test_revise_makes_a_copy_and_saving_needs_a_later_yes(pi1):
    f = _attach(pi1)
    me = db.find_user("pi.demo1")
    j = _judge(me)
    j._app_service("chat_save", f["id"], "SAMPLE-001", "Specific Aims draft", "")
    out = json.loads(j._revise_chat_file({"file_id": f"#{f['id']}", "font": "Arial", "font_size": 11,
                                          "edits": [{"find": "Power analysis TBD.", "replace": "Power: 80% at alpha 0.05."},
                                                    {"find": "not in the file", "replace": "x"}]}))
    assert out["saved_to_application"] and out["not_found"] == ["not in the file"]
    rid = int(out["revised_file"].lstrip("#"))
    revised = Document(io.BytesIO(pi1.get(f"/api/chat-files/{rid}/download").content))
    texts = [p.text for p in revised.paragraphs]
    assert "Power: 80% at alpha 0.05." in texts and "Power analysis TBD." not in texts
    assert all(r.font.name == "Arial" for p in revised.paragraphs for r in p.runs)
    original = Document(io.BytesIO(pi1.get(f"/api/chat-files/{f['id']}/download").content))
    assert "Power analysis TBD." in [p.text for p in original.paragraphs]        # the original is untouched
    j.message = "yes, save it"
    assert j._save_revision({}).startswith("ERROR")                               # same turn: not shown yet
    j.turn += 1
    j.message = "no, wait"
    assert j._save_revision({}).startswith("ERROR")                               # not an approval
    j.message = "yes, save it"
    assert "Saved as version 2" in j._save_revision({})
    docs = pi1.get("/api/collaboration/documents", params={"application_id": "SAMPLE-001"}).json()
    assert next(d for d in docs if d["name"] == "Specific Aims draft")["current_version"] == 2


def test_only_word_files_are_revised_and_only_pdfs_filled(pi1):
    f = _attach(pi1, b"Just text.", "notes.txt")
    me = db.find_user("pi.demo1")
    assert _judge(me)._app_service("chat_revise", f["id"], [{"find": "Just", "replace": "Only"}]).startswith("ERROR")
    assert _judge(me)._app_service("chat_fill", f["id"], "SAMPLE-001", "").startswith("ERROR")
