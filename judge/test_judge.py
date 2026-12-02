"""Checks that need no LLM and no database.   Run:  pytest   (in the judge folder)"""
import json

import pytest
from fastapi.testclient import TestClient

import judge
import server


@pytest.fixture(autouse=True)
def pin_today():
    """Sample announcements are due Dec 14, 2026: keep the tests valid after that date."""
    import datetime
    import form_builder
    form_builder.TODAY = datetime.date(2026, 11, 1)


def test_read_queries_are_accepted_and_capped():
    assert judge.check_query({"op": "collections"}) == {"op": "collections"}
    assert judge.check_query({"op": "find", "collection": "budgets", "limit": 500})["limit"] == judge.MAX_DOCS


@pytest.mark.parametrize("args", [
    {"op": "drop", "collection": "x"},
    {"op": "find", "collection": "x; db.dropDatabase()"},
    {"op": "aggregate", "collection": "x", "pipeline": [{"$out": "copy"}]},
    {"op": "find", "collection": "x", "filter": {"$where": "sleep(1000)"}},
])
def test_writes_and_code_are_refused(args):
    with pytest.raises(judge.QueryError):
        judge.check_query(args)


def test_agents_json_is_complete():
    agents = judge.load_agents()
    assert agents["judge"]["model"] and agents["judge"]["instructions"]
    for name, spec in agents["specialists"].items():
        assert spec["model"] and spec["description"] and spec["instructions"], name


def test_judge_routes_and_the_specialist_answer_goes_straight_back(monkeypatch):
    db_model = judge.load_agents()["specialists"]["database"]["model"]
    judge_model = judge.load_agents()["judge"]["model"]
    replies = iter([
        {"action": "tool", "tool": "ask_database", "args": {"question": "How many requests?"}, "answer": ""},
        {"action": "tool", "tool": "count", "args": {"collection": "requests"}, "answer": ""},
        {"action": "answer", "tool": "", "args": {}, "answer": "There are 3 requests."},
    ])
    models = []
    monkeypatch.setattr(judge, "chat_json", lambda model, *a: models.append(model) or next(replies))
    monkeypatch.setattr(judge, "run_query", lambda args, **k: "3")
    steps = []
    assert judge.Judge(on_event=steps.append).reply("How many requests?") == "There are 3 requests."
    assert models == [judge_model, db_model, db_model]   # the Judge doesn't reword the answer
    assert steps == ['judge uses ask_database {"question": "How many requests?"}',
                     'database specialist uses count {"collection": "requests"}']


def test_request_questions_use_computed_facts(monkeypatch):
    records = ('{"requests": [{"request_id": "X-1", "items": [{"name": "Budget", "done": false}]}],'
               ' "budgets": [{"year": 1, "personnel": 150000, "equipment": 60000}],'
               ' "opportunity": {"opportunity_id": "O", "budget_rules": "no more than $200,000 in any one year"}}')
    facts = judge.request_facts(records)
    assert "Items still missing: Budget" in facts
    assert "Year 1: $210,000 is OVER the $200,000 yearly cap" in facts
    seen = {}
    monkeypatch.setattr(judge, "request_records", lambda *texts: ("X-1", records))
    monkeypatch.setattr(judge, "chat_text", lambda model, system, prompt: seen.update(prompt=prompt) or "Over by $10,000.")
    answer = judge.ask_specialist("budget", "Is X-1 within the limit?", on_event=lambda t: None)
    assert answer == "Over by $10,000." and isinstance(answer, judge.Final)
    assert "OVER the $200,000 yearly cap" in seen["prompt"]


def test_specialist_asks_which_request_when_none_is_named(monkeypatch):
    monkeypatch.setattr(judge, "request_records", lambda *texts: None)
    monkeypatch.setattr(judge, "request_ids", lambda: ["SAMPLE-001", "SAMPLE-002"])
    answer = judge.ask_specialist("requirements", "check the requirements", on_event=lambda t: None)
    assert "ask the user which request" in answer and not isinstance(answer, judge.Final)


def test_server_passes_what_the_user_is_viewing(monkeypatch):
    seen = []
    monkeypatch.setattr(judge, "chat_json", lambda model, system, messages: seen.append(messages[-1]["content"])
                        or {"action": "answer", "tool": "", "args": {}, "answer": "Hi!"})
    r = TestClient(server.app).post("/chat", json={"session_id": "t", "message": "hello", "context": "SAMPLE-001"})
    assert r.json()["reply"] == "Hi!"
    assert seen == ["(The user is viewing: SAMPLE-001)\nhello"]


def test_text_matches_ignore_capitals_and_tiny_limits_are_raised():
    q = judge.check_query({"op": "find", "collection": "documents", "limit": 1,
                           "filter": {"request_id": "SAMPLE-001", "section": "budget justification", "order": 2}})
    assert q["limit"] == judge.MIN_DOCS
    assert q["filter"]["section"] == {"$regex": "^budget\ justification$", "$options": "i"}
    assert q["filter"]["order"] == 2


def test_formatting_is_read_from_word_files_and_checked():
    from pathlib import Path
    samples = Path(__file__).resolve().parent.parent / "samples"
    good = judge.read_docx_formatting(samples / "good_grant.docx")
    bad = judge.read_docx_formatting(samples / "bad_grant.docx")
    assert good["fonts"] == ["Arial"] and good["font_sizes"] == [11.0]
    assert bad["fonts"] == ["Times New Roman"] and bad["margins_in"]["left"] == 0.3
    rules = {"allowed_fonts": ["Arial"], "min_font_size": 11, "min_margin_in": 0.5}
    records = lambda fmt: json.dumps({"requests": [{"items": []}], "opportunity": {"formatting_rules": rules},
                                      "documents": [{"document": "g.docx", "formatting": fmt}]})
    assert "Formatting problems: none" in judge.request_facts(records(good))
    facts = judge.request_facts(records(bad))
    assert "Times New Roman is not allowed" in facts and "10 pt is below" in facts and "0.5 inch minimum" in facts


def test_people_file_lookup():
    found = json.loads(judge.find_person("Dr. Herrera"))
    assert [p["id"] for p in found] == ["P009"]
    assert "No one matching" in judge.find_person("Nobody Atall")


def test_add_team_member_checks_before_writing(monkeypatch):
    def no_writes(*a, **k):
        raise AssertionError("should not reach the database")
    monkeypatch.setattr(judge.subprocess, "run", no_writes)
    assert "role must be one of" in judge.add_team_member("SAMPLE-001", "P001", "Boss")
    assert "no person with id" in judge.add_team_member("SAMPLE-001", "P999", "PI")
    assert "can't be a PI" in judge.add_team_member("SAMPLE-001", "P007", "PI")   # a postdoc
    assert "request id must look like" in judge.add_team_member("bad id!", "P001", "PI")


def test_team_databases_are_never_written(monkeypatch):
    def no_writes(*a, **k):
        raise AssertionError("should not reach the database")
    monkeypatch.setattr(judge.subprocess, "run", no_writes)
    for name in ("grant_rag", "affiliation", "GRANT_RAG"):
        monkeypatch.setenv("MONGO_DB", name)
        assert "Refusing to write" in judge.add_team_member("SAMPLE-001", "P001", "PI")
        with pytest.raises(SystemExit, match="Refusing to write"):
            judge.setup_demo()
    monkeypatch.setenv("MONGO_DB", "grants")
    assert judge.write_db() == "grants"


def test_library_is_read_only_and_searches_plain_text(monkeypatch):
    q = judge.check_query({"op": "library_search", "collection": "past_submissions", "q": "aims (1)"})
    assert q["q"] == r"aims\ \(1\)"            # a pattern can't sneak in
    with pytest.raises(judge.QueryError):
        judge.check_query({"op": "library_read", "collection": "past_submissions", "q": ""})
    monkeypatch.setenv("LIBRARY_DB", "team44_shc22039_demo")
    monkeypatch.setenv("MONGO_DB", "team44_shc22039_demo")   # pointing our writes at the library
    with pytest.raises(PermissionError):
        judge.write_db()
    seen = {}
    monkeypatch.setattr(judge, "run_query", lambda args, max_chars=0, db=None: seen.update(db=db) or "[]")
    judge.list_past_grants()
    assert seen["db"] == "team44_shc22039_demo"


def test_past_grants_specialist_gets_the_library_tools():
    spec = judge.load_agents()["specialists"]["past_grants"]
    assert spec["library"] and not spec.get("database")
    assert "ask_past_grants" in judge.Judge(on_event=lambda t: None).agent.tools


def test_llms_are_added_and_removed_by_file(tmp_path, monkeypatch):
    import shutil
    shutil.copytree(judge.AGENTS_DIR, tmp_path / "agents")
    monkeypatch.setattr(judge, "AGENTS_DIR", tmp_path / "agents")
    llms = tmp_path / "agents" / "llms"
    assert "_TEMPLATE" not in judge.load_agents()["specialists"]        # the template is ignored
    shutil.copy(llms / "_TEMPLATE.json", llms / "biosketch.json")       # add one
    (llms / "budget.json").unlink()                                     # remove one
    tools = judge.Judge(on_event=lambda t: None).agent.tools
    assert "ask_biosketch" in tools and "ask_budget" not in tools
    (llms / "biosketch.json").write_text('{"model": "x",}', encoding="utf-8")   # a typo
    with pytest.raises(SystemExit, match="biosketch.json has a typo on line 1"):
        judge.load_agents()


def test_cv_status_finds_3_of_5():
    s = json.loads(judge.cv_status())
    assert s["team_size"] == 5
    assert {p["name"]: p["cv_file"] for p in s["submitted"]} == {
        "George Liu": "Liu_CV.pdf", "James Slaughter": "Slaughter_CV.pdf", "C.Creech": "Creech_CV.pdf"}
    assert [p["name"] for p in s["not_submitted"]] == ["Chih-Ming Tsai", "Issac Thomasen"]
    assert "ask_cv_checker" in judge.Judge(on_event=lambda t: None).agent.tools
    with pytest.raises(SystemExit, match="Unknown tool"):
        judge._named_tools({"tools": ["delete_everything"]})


def test_budget_spreadsheet_from_the_prompt_example(tmp_path):
    import copy
    import budget_sheet
    from openpyxl import load_workbook
    example = budget_sheet.load_prompt()["example"]["response"]
    s = budget_sheet.make_budget(data=example, out_dir=tmp_path)
    assert [y["total"] for y in s["per_year"]] == [166500, 166500] and s["warnings"] == []
    ws = load_workbook(tmp_path / s["file"])["Budget"]
    formulas = [c.value for row in ws.iter_rows() for c in row if isinstance(c.value, str) and c.value.startswith("=")]
    assert any("CEILING(" in f for f in formulas) and any("INDEX(" in f for f in formulas)   # real formulas
    wrong = copy.deepcopy(example)
    wrong["totals"]["total"] = [999, 999]                    # an AI arithmetic slip is caught
    assert budget_sheet.make_budget(data=wrong, out_dir=tmp_path)["warnings"]
    wrong["personnel"][0]["calendar_months"] = 14            # impossible effort is refused
    with pytest.raises(budget_sheet.BudgetError, match="calendar months"):
        budget_sheet.make_budget(data=wrong, out_dir=tmp_path)
    assert "ask_budget_builder" in judge.Judge(on_event=lambda t: None).agent.tools


def test_form_is_filled_from_the_spreadsheet(tmp_path):
    import budget_form
    import budget_sheet
    from openpyxl import load_workbook
    from pypdf import PdfReader
    s = budget_sheet.make_budget(data=budget_sheet.load_prompt()["example"]["response"], out_dir=tmp_path)
    form = budget_form.make_form(tmp_path / s["file"])
    assert [y["total"] for y in form["per_year"]] == [166500, 166500] and form["cumulative_total"] == 333000
    text = " ".join(p.extract_text() for p in PdfReader(tmp_path / form["file"]).pages)
    assert form["pages"] == 3 and "166,500.00" in text and "333,000.00" in text and "Personnel Justification" in text
    wb = load_workbook(tmp_path / s["file"])                 # someone edits the spreadsheet in Excel ...
    ws = wb["Budget"]
    row = next(r for r in range(1, ws.max_row + 1)
               if ws.cell(row=r, column=1).value == "Postdoc (TBD) (Postdoc): calendar months per year")
    ws.cell(row=row, column=2).value = 6
    wb.save(tmp_path / "edited.xlsx")
    assert budget_form.make_form(tmp_path / "edited.xlsx")["per_year"][0]["direct"] == 75000   # ... the form follows


def test_cv_emails_open_in_outlook_and_demo_mode_redirects(monkeypatch):
    from urllib.parse import parse_qs, urlparse
    monkeypatch.delenv("EMAIL_TEST_TO", raising=False)
    monkeypatch.setattr(judge, "load_agents", lambda: {"settings": {"email_test_to": ""}})
    d = json.loads(judge.draft_cv_emails("Demo SPS Staff"))
    assert [x["to_name"] for x in d["drafts"]] == ["Chih-Ming Tsai", "Issac Thomasen"] and not d["test_mode"]
    link = urlparse(d["drafts"][0]["outlook_link"])
    q = parse_qs(link.query)
    assert link.netloc == "outlook.office.com" and q["to"] == ["drowe@uchc.edu"]
    assert "Dear Dr. Tsai" in q["body"][0] and "Demo SPS Staff" in q["body"][0]
    assert "to" not in parse_qs(urlparse(d["drafts"][1]["outlook_link"]).query)   # Thomasen: no address on file
    monkeypatch.setenv("EMAIL_TEST_TO", "me@example.edu")                         # demo mode: everything to me
    d = json.loads(judge.draft_cv_emails("Demo SPS Staff"))
    assert d["test_mode"] and all(parse_qs(urlparse(x["outlook_link"]).query)["to"] == ["me@example.edu"]
                                  for x in d["drafts"])


def test_emails_are_sent_only_after_approval_in_a_later_message(monkeypatch):
    import mailer
    sent = []
    monkeypatch.setattr(mailer, "send", lambda to, subject, body: sent.append(to) or "me@uconn.edu")   # never real
    monkeypatch.setenv("EMAIL_TEST_TO", "tester@example.edu")
    j = judge.Judge(on_event=lambda t: None)
    j.message, j.turn = "Email the people who haven't sent their CV", 1
    drafts = json.loads(j._draft_emails({"sender": "Demo SPS Staff"}))
    assert len(drafts["drafts"]) == 2 and drafts["test_mode"]
    assert "hasn't seen" in j._send_emails({}) and sent == []           # same message: refused
    j.message, j.turn = "(The user is viewing: Docket)\nno, wait", 2
    assert "isn't a clear approval" in j._send_emails({}) and sent == []  # not a yes: refused
    j.message = "(The user is viewing: Docket)\nYes, send them"
    out = j._send_emails({})
    assert sent == ["tester@example.edu", "tester@example.edu"] and out.count("SENT") == 2
    assert "no drafts" in j._send_emails({})                              # can't send twice


def test_judge_has_the_team_tools():
    assert {"find_person", "list_team", "add_team_member"} <= set(judge.Judge(on_event=lambda t: None).agent.tools)


# ---------------------------------------------------------------- My Forms: Form Builder and sending forms

def test_form_builder_runs_locally_and_has_its_tools():
    spec = judge.load_agents()["specialists"]["form_builder"]
    assert not spec["model"].startswith("claude")          # announcement work stays on the VM's Ollama
    assert set(judge._named_tools(spec)) == {"draft_announcement_form", "form_status", "fill_document"}


def test_announcement_sections_and_facts_are_read_without_a_model():
    import form_builder
    text = ("Table of Contents Section II. Award Information Section IV. Application and Submission Information "
            "Funding Opportunity Title Big Centers (UM1) Activity Code UM1 Research ... RFA-HG-27-007 "
            "Application Due Dates New December 14, 2026 ... Part 2. Full Text of Announcement "
            "Section I. Notice of Funding Opportunity Description background. Section II. Award Information budgets are limited. "
            "Section III. Eligibility Information anyone. Section IV. Application and Submission Information "
            "Project Manager. See Section III. Eligibility Information for registrations. "
            "Section V. Application Review Information scores.")
    sections = form_builder.split_sections(text)
    assert sections["II"].startswith("Section II. Award Information budgets")    # the body, not the table of contents
    assert "Project Manager" in sections["IV"] and "registrations" in sections["IV"]   # a mention isn't a heading
    assert "scores" not in sections["IV"] and sections["III"].endswith("anyone.")
    assert form_builder.metadata(text) == {"opportunity_id": "RFA-HG-27-007", "title": "Big Centers (UM1)",
                                           "mechanism": "UM1", "due_date": "2026-12-14", "agency": None,
                                           "project_years": None}


def test_quotes_are_checked_and_params_cleaned():
    import form_builder
    import form_catalog
    assert form_catalog.quote_in("a minimum of 4 person months", "...devote a minimum\nof 4 person   months, based")
    assert form_catalog.quote_in("eﬀort of 3 person months", "aggregate effort of 3 person months")   # PDF ligature
    assert not form_catalog.quote_in("at least 5 person months", "at least 3 person months")
    params, problems = form_builder.clean_params({"min_person_months": "4", "amount": -1, "evil": "x", "text": " Hi "})
    assert params == {"min_person_months": 4, "text": "Hi"} and problems == ["amount=-1 is out of range"]


def test_forms_are_sent_only_after_approval_in_a_later_message(monkeypatch):
    import form_builder
    sent = []
    monkeypatch.setitem(form_builder.SERVICE, "preview", lambda user, app: {
        "template_id": 7, "form": "RFA form", "status": "approved", "will_get_it": ["A", "B"]})
    monkeypatch.setitem(form_builder.SERVICE, "send", lambda user, app, tid: sent.append((user["id"], app, tid)) or "SENT")
    j = judge.Judge(on_event=lambda t: None)
    j.user = {"id": 1, "role": "pi"}
    j.message, j.turn = "send the forms for SAMPLE-001", 1
    assert json.loads(j._preview_forms({"application_id": "SAMPLE-001"}))["template_id"] == 7
    assert "hasn't seen" in j._send_forms({})                                   # same turn: refused
    j.message, j.turn = "hmm, wait", 2
    assert "isn't a clear approval" in j._send_forms({})
    j.message, j.turn = "yes, send it", 3
    assert j._send_forms({}) == "SENT" and sent == [(1, "SAMPLE-001", 7)]
    assert "no form waiting" in j._send_forms({})                               # only once


def test_form_tools_need_a_signed_in_user():
    import form_builder
    assert "signed-in" in form_builder.TOOLS["form_status"][1]({"application_id": "SAMPLE-001"})
    j = judge.Judge(on_event=lambda t: None)
    assert "signed-in" in j._preview_forms({"application_id": "SAMPLE-001"})
