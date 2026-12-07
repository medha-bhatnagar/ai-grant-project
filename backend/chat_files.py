"""Files in the AI chat (/api/chat-files).

A person attaches a file to the chat (a Word document, PDF or text file) so the assistant can answer questions
about it, use it as a reference, fill it (a fillable PDF form) or revise it (a Word document). Attachments are
private to the person who attached them and to that chat. They become part of an application only when the person
asks for it (save to the application, or a fill, which needs the application's data).

Revisions never overwrite anything: a revised Word file is a new chat file the person can download, and it is
saved into the application as a NEW VERSION of the document only after the person approves it in a later message
(the approval check is in judge.py, like the emails). The original stays in the version history.

The chat's tools reach these functions through form_builder.SERVICE (registered at the bottom).
"""
import json
import re
import secrets
import sys
import threading
import time
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse

from . import db
from .collaboration import (_activity, _document_access, _file_type, _read_upload, _storage_path, _tick_checklist,
                            _user_can_access, store_new_document)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "judge"))
import doc_filler      # noqa: E402
import form_builder    # noqa: E402

current_user = __import__(__package__ + ".main", fromlist=["current_user"]).current_user
router = APIRouter(prefix="/api/chat-files", tags=["chat files"])

CHAT_TYPES = {".pdf", ".docx", ".txt", ".md"}
MAX_TEXT = 60000   # characters of a file's text handed to the assistant


def _now():
    return db.now()


def _row(con, user, file_id):
    """One chat file, only for the person who attached it."""
    try:
        file_id = int(str(file_id).lstrip("#"))
    except ValueError:
        raise HTTPException(404, "No such file in this chat")
    row = con.execute("SELECT * FROM chat_files WHERE id=? AND user_id=?", (file_id, user["id"])).fetchone()
    if not row:
        raise HTTPException(404, "No such file in this chat")
    return row


def _store(con, user, session_id, name, suffix, content, kind="upload", source_id=None, document_id=None,
           application_id=None):
    key = f"chat/{secrets.token_hex(16)}{suffix}"
    path = _storage_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    cur = con.execute(
        """INSERT INTO chat_files(user_id,session_id,name,storage_key,content_type,size_bytes,kind,source_file_id,
           application_id,document_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (user["id"], session_id, name, key, _file_type(suffix), len(content), kind, source_id, application_id,
         document_id, _now()))
    return cur.lastrowid


def _describe(path, name):
    """What kind of file it is, in words, e.g. 'PDF form, 63 fillable fields'."""
    suffix = Path(name).suffix.lower()
    if suffix == ".pdf":
        try:
            n = len(doc_filler.read_fields(path.read_bytes()))
            return f"PDF form, {n} fillable fields"
        except doc_filler.FillError:
            return "PDF"
        except Exception:
            return "PDF"
    return {".docx": "Word document", ".txt": "text file", ".md": "text file"}.get(suffix, "file")


# ============================================================================ routes (the page)

@router.post("")
async def upload(file: UploadFile = File(...), session_id: str = Form("default"), user=Depends(current_user)):
    if user.get("role") == "guest":
        raise HTTPException(403, "Guests can't attach files to the assistant")
    suffix, content, _ = await _read_upload(file)
    if suffix not in CHAT_TYPES:
        raise HTTPException(415, "The assistant can read Word (.docx), PDF and text files")
    name = Path(file.filename or f"file{suffix}").name[:200]
    with db.db() as con:
        file_id = _store(con, user, str(session_id)[:100], name, suffix, content)
        path = _storage_path(con.execute("SELECT storage_key FROM chat_files WHERE id=?", (file_id,)).fetchone()[0])
    return {"id": file_id, "name": name, "kind": _describe(path, name)}


@router.get("")
def list_files(session_id: str = "default", user=Depends(current_user)):
    with db.db() as con:
        rows = con.execute("SELECT id,name,kind,size_bytes,application_id,document_id,created_at FROM chat_files "
                           "WHERE user_id=? AND session_id=? ORDER BY id", (user["id"], str(session_id)[:100])).fetchall()
    return [dict(r) for r in rows]


@router.get("/{file_id}/download")
def download(file_id: int, user=Depends(current_user)):
    with db.db() as con:
        row = _row(con, user, file_id)
    path = _storage_path(row["storage_key"])
    if not path.is_file():
        raise HTTPException(404, "Stored file is missing")
    return FileResponse(path, media_type=row["content_type"], filename=row["name"],
                        headers={"X-Content-Type-Options": "nosniff"})


def context_line(user, session_id):
    """For the assistant's message context: the files attached in this chat."""
    with db.db() as con:
        rows = con.execute("SELECT * FROM chat_files WHERE user_id=? AND session_id=? ORDER BY id DESC LIMIT 12",
                           (user["id"], str(session_id)[:100])).fetchall()
    if not rows:
        return ""
    parts = []
    for r in reversed(rows):
        where = f", saved in {r['application_id']}" if r["application_id"] else ""
        what = "revised copy" if r["kind"] == "revision" else _describe(_storage_path(r["storage_key"]), r["name"])
        parts.append(f"#{r['id']} {r['name']} ({what}{where})")
    return "files attached in this chat: " + "; ".join(parts)


# ============================================================================ what the chat's tools call

def chat_read(user, file_id):
    """The file's text (for questions and reference), with what kind of file it is."""
    with db.db() as con:
        row = _row(con, user, file_id)
    path = _storage_path(row["storage_key"])
    import judge
    try:
        text = judge.read_file_text(path)
    except Exception as e:
        return f"ERROR: couldn't read {row['name']} ({e})."
    if not text.strip():
        return f"{row['name']} has no readable text (it may be a scanned image)."
    cut = len(text) > MAX_TEXT
    return (f"FILE #{row['id']}: {row['name']} ({_describe(path, row['name'])})\n\n" + text[:MAX_TEXT]
            + ("\n\n[... the rest of the file was cut off]" if cut else ""))


def chat_save(user, file_id, application_id, name="", category=""):
    """Save a chat file into an application's documents (it may also complete a checklist item)."""
    application_id = str(application_id or "").strip().upper()
    with db.db() as con:
        row = _row(con, user, file_id)
        app = _user_can_access(con, user, application_id)
        if user["role"] not in ("pi", "sps") and user["id"] != app["owner_user_id"]:
            raise HTTPException(403, "You can't add documents to this application")
        if row["application_id"] == application_id and row["document_id"]:
            return f"#{row['id']} is already saved in {application_id} (document {row['document_id']})."
        content = _storage_path(row["storage_key"]).read_bytes()
        suffix = Path(row["name"]).suffix.lower()
        title = (name or Path(row["name"]).stem).strip()[:200]
        doc_id = store_new_document(con, user, application_id, title, (category or "Other").strip()[:80],
                                    row["name"], suffix, content, row["content_type"])
        con.execute("UPDATE chat_files SET application_id=?, document_id=? WHERE id=?", (application_id, doc_id, row["id"]))
    return f"Saved #{row['id']} into {application_id} as '{title}' (document {doc_id}). It's on the Collaboration page."


def chat_open(user, document_id, session_id="default"):
    """Bring an application document into the chat (its current version), so it can be read or revised."""
    with db.db() as con:
        doc = _document_access(con, user, int(document_id))
        v = con.execute("SELECT * FROM document_versions WHERE document_id=? AND version=?",
                        (doc["id"], doc["current_version"])).fetchone()
        if not v:
            raise HTTPException(404, "This document has no file yet")
        suffix = Path(v["original_name"]).suffix.lower()
        if suffix not in CHAT_TYPES:
            raise HTTPException(415, "The assistant can read Word (.docx), PDF and text files")
        content = _storage_path(v["storage_key"]).read_bytes()
        file_id = _store(con, user, session_id, v["original_name"], suffix, content, kind="opened",
                         application_id=doc["application_id"], document_id=doc["id"])
    return chat_read(user, file_id)


def chat_fill(user, file_id, application_id, person_name=""):
    """Fill an attached PDF form for a team member: it's saved into the application first (filling needs the
    application's data), then the document filler makes a DRAFT next to it."""
    from . import fill
    application_id = str(application_id or "").strip().upper()
    with db.db() as con:
        row = _row(con, user, file_id)
        if not row["name"].lower().endswith(".pdf"):
            return "ERROR: only fillable PDF forms can be filled. Attach the PDF version of the form."
    if not (row["application_id"] == application_id and row["document_id"]):
        out = chat_save(user, file_id, application_id, category="Form (blank)")
        if out.startswith("ERROR"):
            return out
    with db.db() as con:
        document_id = con.execute("SELECT document_id FROM chat_files WHERE id=?", (row["id"],)).fetchone()[0]
        person = fill._find_person(con, user, application_id, name=person_name or None)
        fill._check_may_fill(con, user, application_id, person)
        run_id = fill._start(con, user, application_id)
    threading.Thread(target=fill.run_fill, args=(run_id, dict(user), application_id, document_id, person),
                     daemon=True).start()
    for _ in range(25):
        time.sleep(1)
        status = fill.run_status(run_id, user)
        if status["status"] != "running":
            if status["status"] == "failed":
                return f"ERROR: {status['error']}"
            return (f"Made a DRAFT of {row['name']} for {person.get('name')}: {status['summary']} It's saved on "
                    f"{application_id} as a new document for a person to check; nothing was signed or sent.")
    return (f"Started filling {row['name']} for {person.get('name')} (job {run_id}). The draft will appear in "
            f"{application_id}'s documents in a minute or two.")


def _paragraphs(document):
    """Every paragraph, tables and headers included."""
    def walk(container):
        for p in container.paragraphs:
            yield p
        for t in getattr(container, "tables", []):
            for r in t.rows:
                for c in r.cells:
                    yield from walk(c)
    yield from walk(document)
    for s in document.sections:
        yield from walk(s.header)
        yield from walk(s.footer)


def _replace_in(p, find, new):
    """Replace text in one paragraph, keeping the formatting of the run where the text starts."""
    if find not in p.text:
        return 0
    for r in p.runs:                     # simple case: the text is inside one run
        if find in r.text:
            n = r.text.count(find)
            r.text = r.text.replace(find, new)
            return n
    full, n = p.text, p.text.count(find)  # the text crosses runs: rewrite the paragraph in its first run's style
    p.runs[0].text = full.replace(find, new)
    for r in p.runs[1:]:
        r.text = ""
    return n


def chat_revise(user, file_id, edits=None, font="", font_size=None, session_id="default"):
    """A revised copy of a Word document: exact text replacements (the model proposes them; code applies only
    text that is really in the file) and/or one font and size for the whole document. Saved as a new chat file."""
    from docx import Document
    from docx.oxml.ns import qn
    from docx.shared import Pt
    import io
    edits = edits or []
    edits = [edits] if isinstance(edits, dict) else edits
    with db.db() as con:
        row = _row(con, user, file_id)
    if not row["name"].lower().endswith(".docx"):
        return ("ERROR: only Word (.docx) documents can be revised. For a PDF, attach the Word version; "
                "a PDF form can be filled instead.")
    if not edits and not font and not font_size:
        return 'ERROR: give "edits" (a list of {"find", "replace"}) and/or "font" / "font_size".'
    size = None
    if font_size not in (None, ""):
        try:
            size = float(font_size)
        except (TypeError, ValueError):
            return "ERROR: font_size must be a number, e.g. 11."
        if not 8 <= size <= 16:
            return "ERROR: font_size must be between 8 and 16."
    document = Document(str(_storage_path(row["storage_key"])))
    done, missing = [], []
    for e in edits:
        find, new = str(e.get("find", "")), str(e.get("replace", ""))
        if not find.strip():
            continue
        n = sum(_replace_in(p, find, new) for p in _paragraphs(document))
        (done if n else missing).append((find, n))
    if font or size:
        # the font goes everywhere; the size only on body text (headings keep their own size)
        heading = lambda name: str(name or "").startswith(("Heading", "Title"))
        for st in [x for x in document.styles if x.type == 1]:
            if font:
                st.font.name = font
            if size and st.name == "Normal":
                st.font.size = Pt(size)
        for p in _paragraphs(document):
            for r in p.runs:
                if font:
                    r.font.name = font
                if size and not heading(p.style.name if p.style is not None else ""):
                    r.font.size = Pt(size)
        if font:   # Word also keeps a separate name for East Asian text
            for p in _paragraphs(document):
                for r in p.runs:
                    rpr = r._element.get_or_add_rPr()
                    rpr.get_or_add_rFonts().set(qn("w:eastAsia"), font)
    if not done and not font and not size:
        return "ERROR: none of the text to replace was found in the document, so nothing changed: " + "; ".join(
            repr(f[:60]) for f, _ in missing)
    buf = io.BytesIO()
    document.save(buf)
    stem = Path(row["name"]).stem
    with db.db() as con:
        new_id = _store(con, user, session_id or row["session_id"], f"{stem} (revised).docx", ".docx", buf.getvalue(),
                        kind="revision", source_id=row["id"], application_id=row["application_id"],
                        document_id=row["document_id"])
    changes = [f"replaced {n}× {f[:50]!r}" for f, n in done]
    if font or size:
        changes.append("font set to " + " ".join(x for x in (font, f"{size:g} pt" if size else "") if x))
    return json.dumps({
        "revised_file": f"#{new_id}", "download": f"/api/chat-files/{new_id}/download",
        "changes": changes, "not_found": [f[:80] for f, _ in missing],
        "saved_to_application": bool(row["document_id"]),
        "next": ("Show the changes and the download link as [Download the revised file](/api/chat-files/%d/download). "
                 % new_id) + ("Then ask: 'Save this as a new version of the document in %s? Reply yes to save.' Nothing "
                              "has been saved to the application." % row["application_id"] if row["document_id"] else
                              "It isn't part of an application; it can be saved into one with save_chat_file.")})


def chat_save_revision(user, revision_id):
    """Save a revised copy as a NEW VERSION of the application document it came from (the original stays in the
    version history). Called only after the person approved it (checked in judge.py)."""
    with db.db() as con:
        row = _row(con, user, revision_id)
        if row["kind"] != "revision" or not row["document_id"]:
            return "ERROR: this file isn't a revision of an application document. Save it with save_chat_file instead."
        doc = _document_access(con, user, row["document_id"], need="edit")
        content = _storage_path(row["storage_key"]).read_bytes()
        version = doc["current_version"] + 1
        key = f"{secrets.token_hex(16)}.docx"
        path = _storage_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        con.execute("""INSERT INTO document_versions(document_id,version,original_name,storage_key,content_type,
                       size_bytes,uploaded_by,uploaded_at) VALUES(?,?,?,?,?,?,?,?)""",
                    (doc["id"], version, row["name"], key, row["content_type"], len(content), user["id"], _now()))
        con.execute("UPDATE documents SET current_version=?, status='Uploaded', updated_at=? WHERE id=?",
                    (version, _now(), doc["id"]))
        _activity(con, user["id"], doc["application_id"], doc["id"], "version_uploaded",
                  {"version": version, "name": row["name"], "via": "assistant revision"})
        _tick_checklist(con, user, doc["application_id"], doc["id"])
    return (f"Saved as version {version} of '{doc['name']}' in {doc['application_id']}. "
            f"The earlier version is still in its history on the Collaboration page.")


form_builder.SERVICE.update({"chat_read": chat_read, "chat_save": chat_save, "chat_open": chat_open,
                             "chat_fill": chat_fill, "chat_revise": chat_revise,
                             "chat_save_revision": chat_save_revision})
