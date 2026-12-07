"""The AI assistant inside the signed-in app: POST /api/chat and GET /api/team.

The Judge and its LLMs live in ../judge (the engine) and ../agents (one file per LLM). This file only
connects them to the sign-in: both routes need a signed-in user, and each user gets their own chat
memory, so nobody can read or continue someone else's conversation.
"""
import sys
from pathlib import Path

from fastapi import APIRouter, Depends
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "judge"))
import server as judge_server  # noqa: E402  (the Judge's chat code: sessions, logging, errors)

router = APIRouter(prefix="/api", tags=["assistant"])
signed_in = __import__(__package__ + ".main", fromlist=["current_user"]).current_user   # same check as collaboration.py


class ChatIn(BaseModel):
    session_id: str = "default"
    message: str
    context: str = ""   # what the user is looking at, e.g. "SAMPLE-001 ([PI name 1])"


@router.post("/chat")
def chat(body: ChatIn, user=Depends(signed_in)):
    session = f"{user['login_id']}:{body.session_id}"[:200]
    who = f"signed in as {user['display_name']} ({'SPS staff' if user['role'] == 'sps' else 'investigator'})"
    context = f"{body.context}; {who}" if body.context else who   # so emails are signed by the right person
    from .chat_files import context_line   # the files attached in this chat, so the assistant knows their numbers
    files = context_line(user, body.session_id)
    context = f"{context}; {files}" if files else context
    # The form tools act as this user, with the same permission checks as the My forms pages.
    judge = judge_server.sessions.get(session) or judge_server.sessions.setdefault(session, judge_server.Judge())
    judge.user = {k: user.get(k) for k in ("id", "login_id", "display_name", "email", "role", "session_application_id")}
    judge.chat_session = body.session_id[:100]   # which chat's attached files (backend/chat_files.py)
    return judge_server.chat(judge_server.ChatIn(session_id=session, message=body.message, context=context))


@router.get("/team")
def team(user=Depends(signed_in)):
    return judge_server.team()


@router.get("/budgets/{name}")
def budget_file(name: str, user=Depends(signed_in)):
    """Download a budget spreadsheet the Budget Builder made (signed-in users only)."""
    import re
    import budget_sheet
    from fastapi import HTTPException
    from fastapi.responses import FileResponse
    if not re.fullmatch(r"[A-Za-z0-9_]+\.(xlsx|pdf)", name):
        raise HTTPException(404, "No such file")
    path = budget_sheet.OUT_DIR / name
    if not path.is_file():
        raise HTTPException(404, "No such file")
    kind = ("application/pdf" if name.endswith(".pdf")
            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    return FileResponse(path, filename=name, media_type=kind)
