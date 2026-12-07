import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import judge, pytest

def test_files(monkeypatch):
    monkeypatch.setenv("FILES_DBS", "grant_rag")
    calls = []
    chunks = [{"collection": "announcements", "doc_link": "Announcements/RFA.pdf", "chunk_id": f"Announcements/RFA.pdf#{i}",
               "text": f"part {i}", "doc_type": "pdf", "funding_source": "NIH"} for i in (10, 2, 0, 1)]
    def fake(args, max_chars=0, db=None):
        calls.append((judge.check_query(args), db))
        if args["op"] == "files_list":
            return json.dumps([{"collection": "announcements", "file": "Announcements/RFA.pdf", "doc_type": "pdf", "chunks": 4}])
        if args["op"] == "files_read":
            return json.dumps(chunks)
        return json.dumps([{"collection": "past_submissions", "text": "data sharing plan", "doc_link": "x.pdf"}])
    monkeypatch.setattr(judge, "run_query", fake)
    assert "grant_rag/announcements: Announcements/RFA.pdf" in judge.list_files()
    out = judge.read_file("RFA")
    assert out.index("part 0") < out.index("part 1") < out.index("part 2") < out.index("part 10")   # numeric order
    assert "embedding" not in out
    assert "data sharing" in judge.search_files("data sharing")
    assert all(db == "grant_rag" for _, db in calls)
    assert calls[1][0]["q"] == "RFA" and "collection" not in calls[0][0]   # every collection by default

def test_files_queries_stay_read_only(monkeypatch):
    with pytest.raises(judge.QueryError):
        judge.check_query({"op": "files_read", "q": ""})
    assert judge.check_query({"op": "files_search", "q": "a.*b"})["q"] == r"a\.\*b"
    with pytest.raises(judge.QueryError):
        judge.check_query({"op": "files_list", "collection": "bad name!"})
    monkeypatch.setenv("FILES_DBS", "my_files")
    monkeypatch.setenv("MONGO_DB", "my_files")
    with pytest.raises(PermissionError):
        judge.write_db()

def test_files_specialist_gets_the_tools(monkeypatch):
    spec = judge.load_agents()["specialists"]["files"]
    assert spec["files"]
    seen = {}
    class FakeAgent:
        def __init__(self, name, model, instructions, tools, on_event): seen.update(tools)
        def ask(self, q): return "ok"
    monkeypatch.setattr(judge, "Agent", FakeAgent)
    judge.ask_specialist("files", "what files are there?")
    assert {"list_files", "read_file", "search_files"} <= set(seen)
