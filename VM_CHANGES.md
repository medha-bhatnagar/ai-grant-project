# Changes for running on the team VM (and how to undo each one)

Starting point before these changes: commit `7321454` on branch `judge-agent`
(our work merged with the team's latest `main`).

Each step below is its own git commit. To undo one step, run `git revert <commit>`.
To go back to before all of them: `git reset --hard 7321454` (this throws away later work, so be sure).

Nothing here touches the VM, the team's databases, or other people's folders. These are code
changes on Colin's PC until the files are copied to `~/Team44` on the VM.

## Step 1: never write to the team's databases

- `judge/judge.py`
  - New `PROTECTED_DBS` = grant_rag, affiliation, admin, local, config.
  - New `write_db()`. Both places that write (`add_team_member`, `add_document`) now go through it,
    and it refuses any protected database.
  - New command `python judge.py setup-demo`. It loads the SAMPLE grants into our database only
    (`mongo_db`, default `grants`). It refuses protected databases and any database holding
    non-SAMPLE requests. It works the same on Windows, the VM, and inside Docker.
- `judge/test_judge.py`: new test `test_team_databases_are_never_written`.
- Reading is unchanged: the Judge can still read any database (read-only checks as before).
- Tested: 16 tests pass. `setup-demo` loaded `grants` on the PC, and `MONGO_DB=grant_rag` was refused.

## Step 2: Docker setup that can't clash with teammates

- `compose.yaml`
  - `name: colin-judge` gives it its own project name, so it can't replace anyone's containers.
  - Ports default to **8090** (website) and **8010** (judge), not 8080/8000. They're settable in `.env`.
  - `MONGO_DB` defaults to `grants`.
  - `CLAUDE_CODE_OAUTH_TOKEN` is passed from `.env`.
  - `people.json` is mounted alongside `agents.json`.
  - The Ollama `llm` service is now **off unless asked for** (`--profile ollama`), so it can't fight
    a teammate's Ollama on port 11434. The judge no longer waits for it.
- `judge/Dockerfile`
  - Installs Claude Code **2.1.319** (the version tested on the PC).
  - Copies `people.json`, `demo_data.js` and the sample grants, which were missing before, so the
    team tools and `setup-demo` work in the container.
  - The port comes from `JUDGE_PORT`.
- `dashboard/Dockerfile` and `dashboard/nginx.conf`: the ports come from compose (nginx's template
  feature) instead of the fixed 8080/8000.
- New `.env.example`: the settings to copy into `.env` on the VM (`.env` is git-ignored).
- **Not tested yet:** Docker isn't installed on the PC, so the containers have only been built on
  paper. The first real build is on the VM (steps below).

## Step 3: Linux line endings

- New `.gitattributes`: files get Linux line endings (LF) in git and in the zip; `.ps1` scripts keep
  Windows ones. Without it, the zip had Windows line endings, which break `.env` values and shell
  commands on the VM. It doesn't change any file's content.

## Step 4: read the team's past grants (read only)

The VM's MongoDB has a teammate's database `team44_shc22039_demo`, with a `past_submissions`
collection: 60 chunks of real NIH sample applications (title, PI, page number, text).

- `agents.json`
  - New settings `library_db` (`team44_shc22039_demo`) and `library_collection` (`past_submissions`).
  - New `past_grants` specialist: lists, summarizes and searches the past grants, naming the grant
    and page it relied on.
  - One new Judge rule: questions about past or sample grants in the library go to `past_grants`.
- `judge/judge.py`
  - Three new **read-only** query types: `library_list`, `library_read`, `library_search`. Search
    words are matched as plain text, never as a pattern.
  - `run_query` can read a second database. New tools `list_past_grants`, `read_past_grant` and
    `search_past_grants`.
  - `write_db()` now also refuses the library database, so nothing is ever written there.
- `judge/test_judge.py`: 2 new tests (18 total, all pass).
- Tested on the PC with a made-up stand-in library (`library_test`, deleted afterwards). Claude listed
  the grants, summarized one with page numbers, and SAMPLE-001 questions still worked.
- Not yet tested against the real `team44_shc22039_demo` on the VM.

## Step 5: one file for the Judge, one file per LLM

`agents.json` was split into an `agents/` folder, without changing any content:

```
agents/judge.json        the Judge
agents/settings.json     database address, reply style
agents/llms/<name>.json  one per LLM (budget, compliance, database, formatting, past_grants,
                         requirements, submission, writing) plus _TEMPLATE.json to copy
agents/README.md         how to add, remove or change an LLM
```

- `judge/judge.py`: `load_agents()` reads the folder. Files starting with `_` are ignored. A typo
  in a file gives an error naming that file and line.
- `compose.yaml` mounts the `agents/` folder, so edits apply without a rebuild. `judge/Dockerfile`
  copies it. `run_local.ps1`, `README.md` and `START_HERE.md` point to the new place.
- Tested: the folder loads exactly the same settings as the old `agents.json`. There's a new test
  (add, remove, typo), 19 tests pass, and a live Claude question was answered correctly.
- To undo: `git revert` this commit (it brings back `agents.json`).

## Step 6: merged with Medha's signed-in app (team main, Nov 15)

Medha added a web app with sign-in (`backend/`) and changed the dashboard to use it. Both changed
the same 4 files, so they were merged by hand:

- **One app, one container.** Her backend is now the server. The chat was added to it in the new
  file `backend/assistant.py` (`POST /api/chat`, `GET /api/team`). **Both need a signed-in user**
  (they return 401 otherwise), and each user has their own chat memory.
- `dashboard/index.html`: her v3 page (sign-in, live collaboration workspace, upload drop zones,
  panel-size slider), plus our real chat, short formatting, Grant teams cards and SAMPLE-004/005.
- `Dockerfile` (root): one image with her app plus the Judge (mongosh, Claude Code 2.1.319, agents/).
  It runs as a normal user, not root. `compose.yaml`: one service `app`, project name
  `grant-assistant`, port `APP_PORT` (default 8000) on 127.0.0.1 only, plus the Claude token and
  `MONGO_DB` from `.env`. `.env.example` has both her settings and ours.
- Removed `dashboard/Dockerfile`, `dashboard/nginx.conf` and `judge/Dockerfile` (replaced by the one image).
- `run_local.ps1` starts her app (with the chat) on http://localhost:8080.
- **Bugs found in her code and fixed:**
  - `backend/collaboration.py` imported `files.main` (her local folder name), so the app couldn't
    start from the repo. It now uses the package it's in.
  - `backend/config.py` looked for the demo user list one folder too high, so no one could sign in
    unless the path was set by hand. It now looks in `backend/`, as its own comment says. The
    default website folder is now `dashboard/`.
  - Her `Dockerfile` copied a `files/` folder that doesn't exist. Replaced (see above).
  - The chat sent the panel-size slider's value instead of the typed message. Fixed.
  - `.dockerignore` didn't exclude `.env`, so the Claude token could end up inside the image. Added.
- Tested locally: 19 tests pass. Chat and team are refused without sign-in (401). After demo
  sign-in, her collaboration workspace loads (1 document), Grant teams shows 6 people, and the chat
  answered "Is SAMPLE-003 within the budget limit?" correctly via the budget specialist.
- Not tested yet: the Docker build (no Docker on the PC).

## Running it on the VM

Run these in your own folder (`~/Team44`), never in a teammate's folder.

1. **Stop the old version first** (it used the name colin-judge and port 8090):
   `cd ~/Team44/ai-grant-project && docker compose -p colin-judge down`
2. Copy the zip from the PC (in **PowerShell on the PC**):
   `scp ai-grant-judge-code.zip cjw22003@uchcgrantai.cse.uconn.edu:~/Team44/`
3. On the VM: `cd ~/Team44 && unzip -o ai-grant-judge-code.zip && cd ai-grant-project`
4. Add the new settings to your existing `.env` (it keeps your Claude token):
   `printf 'APP_PORT=8090\nPUBLIC_URL=http://localhost:9090\n' >> .env`
5. `docker compose up -d --build`
6. From the PC: `ssh -N -L 9090:127.0.0.1:8090 cjw22003@uchcgrantai.cse.uconn.edu`, then open
   http://localhost:9090, choose a sign-in card, and pick a demo person.

**To undo on the VM:** `docker compose down` (removes only the grant-assistant container), then
delete `~/Team44/ai-grant-project`.
## Step 7: "who has or hasn't submitted their CV?" (simple version)

The bigger Monday-demo build (Docket tab, uploads, outbox emails) was undone, as asked. What's added:

- `samples/affiliation_sample1.csv`: the grant team (the professor's 5 investigators).
- `samples/cvs/`: the professor's CV files (`Data_Samples/CVs`). A CV counts as submitted when its
  file name starts with the person's last name. To mark someone as submitted, add their file here.
- `judge/judge.py`: new `cv_status` tool. Agent files can now list tools by name (`"tools": [...]`),
  and an unknown tool name gives a clear error.
- New LLM file `agents/llms/cv_checker.json`, plus one line in `agents/judge.json` that sends CV
  questions straight to it.
- `Dockerfile` copies the whole `samples/` folder.
- Tested: 20 tests pass. Live answer: "3 of 5 submitted (Liu, Slaughter, Creech); missing Tsai and Thomasen".
- To undo: `git revert` this commit.

## Step 8: budget spreadsheets from a plain request (Budget Builder)

- `agents/prompts/budget_spreadsheet.json`: the prompt. It holds the rules (NIH salary cap, calendar
  months, NRSA stipends, 27.5% fringe, $25,000 modules, 66.5% F&A), the exact JSON the AI must
  reply with, the sheet layout, the PHS 398 form mapping, the checks, and a worked example.
- New `judge/budget_sheet.py`: request -> AI JSON -> `check()` -> Excel with real formulas, saved in
  `data/budgets/`. The AI's totals are only used to catch mistakes, and impossible inputs are refused.
  Command line: `python judge/budget_sheet.py "..."` or `--from-json file.json` (no AI).
- New LLM `agents/llms/budget_builder.json` with the `make_budget_spreadsheet` tool.
- `backend/assistant.py`: `GET /api/budgets/<file>` to download, signed-in users only (401 otherwise).
- `dashboard/index.html`: chat replies can show download links, but only to this app's own `/api/` pages.
- `judge/requirements.txt`: openpyxl 3.1.5.
- Tested: 21 tests pass. Formulas were checked with a formula engine against Python math (example
  R21 = $166,500 a year; a 5-year test with cap, level 7 and equipment matched). Browser: "5-year
  R01, PI 2 months of $150k, postdoc level 3, $15k supplies" gave $1,248,750, checked by hand, and
  the downloaded file calculates the same.
- To undo: `git revert` this commit.

## Step 9: read the budget spreadsheet and fill out the PHS 398 form

- New `forms/phs398_modular_budget.pdf`: the NIH form template (from the professor's Data_Samples).
- New `judge/budget_form.py`: reads a budget spreadsheet and **calculates its formulas** (pycel), so
  it also works after someone edits and saves the spreadsheet in Excel. It writes one PDF with a
  filled form page per budget year (period, dates, direct, F&A, totals, cumulative) and a Personnel
  Justification page. Detailed budgets (over $250,000 a year) are refused with a message, since they
  need the R&R form. Command line: `python judge/budget_form.py data/budgets/FILE.xlsx`.
- `judge/budget_sheet.py`: the spreadsheet now has a "Project start date" input (the form needs it).
- `judge/judge.py`: `make_budget_spreadsheet` also fills the form for modular budgets. There's a new
  tool `fill_budget_form` for an existing spreadsheet, and `budget_builder.json` uses both.
- `backend/assistant.py`: the download route also serves the filled `.pdf` (signed-in only).
- `Dockerfile` copies `forms/`. `judge/requirements.txt`: pycel 1.0b30, reportlab 4.2.5.
- Chat footnote says "used its tools" again (it had come back as "checked the database").
- Tested: 22 tests pass. Edited spreadsheet (half-time postdoc, 09/01/2027 start) gave a $75,000
  modular form with the new dates, matching hand math. Browser: one message made both files ($166,500
  a year); both downloaded, and the PDF has 2 filled years plus the justification.
- To undo: `git revert` this commit.

## Step 10: CV emails approved in the chat (classic Outlook)

- New `judge/mailer.py`: sends through the **classic Outlook desktop app**, as whoever is signed in to
  it. No password is stored. Windows only; it needs classic Outlook signed in once.
- `judge/judge.py`: the Judge drafts CV-request emails (`draft_cv_emails`) and sends them
  (`send_approved_emails`) **only** if the drafts were shown in an earlier message and the user's latest
  message is a clear yes. That check is in code. `agents/settings.json` `email_test_to` sends every
  draft to a test address (currently colin.wilour@uconn.edu).
- Tests use a fake Outlook. **No real email has been sent yet** (classic Outlook isn't signed in on the PC).

## Step 11: merged the team's Nov 22 main (redesign, guests, tests, Graph mail)

The team added a redesigned dashboard (`app.css`, fonts), guest collaborators, real application data,
Microsoft Graph email for guest codes, `LLM_DB_Integration/` (Ollama + DB) and backend/browser tests.
Six files conflicted:

- `.env.example`, `compose.yaml`: kept both sides (their Graph/guest settings + our AI settings).
- `Dockerfile`: kept ours (it already does everything theirs does, plus mongosh, Claude and agents/),
  with their `EXPOSE 8000` added.
- `dashboard/Dockerfile`: kept their updated version (compose doesn't use it).
- `backend/collaboration.py`: took **theirs**. They fixed the `files.main` import their own way.
- `dashboard/index.html`: took **their redesign** and put the real chat back in: AI replies, short
  formatting, download and Outlook links, greetings, and the Grant teams card on Shared documents.
  Chat styles were added at the end of their `app.css`.
- Tested: the team's 45 backend tests and our 24 AI tests pass. Browser: their new design with demo SPS
  sign-in; the assistant answered "3 of 5 CVs submitted" via cv_checker.

## Step 12: My Forms and the Form Builder agent (branch `my-forms`)

Details: `MY_FORMS.md`. New tables only; no existing table, route or page was removed or changed in behaviour.

- **Pages:** a My forms tab for PIs, contributors and guests (General information form + one form per grant application, tagged with the announcement), Team forms for the application's PI, and a Forms tab plus a Form templates review queue for SPS.
- **Form Builder agent** (`judge/form_builder.py`, `agents/llms/form_builder.json`): reads an announcement (PDF, HTML, Word or text) section by section with the **local** `llama3.1:8b`, checks every quote against the text in code, and may only choose questions from `judge/form_catalog.py`. Its drafts must be approved by the PI or SPS before anyone receives them.
- **Chat:** "create the forms for SAMPLE-001" goes to the Form Builder; sending to the team is a two-step preview → yes, checked in code like the CV emails.
- `people.json`: `login_id` links P001 and P005 to the demo sign-ins.
- Tested: 74 backend tests and 29 Judge tests pass. Browser walk-through (PI, guest, SPS) with a stand-in for Ollama.
- **Not tested yet:** the real `llama3.1:8b` on the VM. Try it with `python judge/form_builder.py <announcement file>`.
- To undo: `git revert` this commit. The new tables stay in `app.db` but nothing reads them.

## Step 13: real checklists, deadlines and Ready to submit (branch `my-forms`)

Details: `MY_FORMS.md` ("Checklists and deadlines").

- Reading an announcement now also makes each person's checklist (standard NIH documents straight away, plus the documents the announcement asks for) and the deadlines (sponsor date; SPS = 5 business days earlier; team = 7 days before SPS).
- The **Requirements**, **Ready to submit** and **Deadlines** tabs show real data; the sample lists are gone. Items tick off on upload or form submission, or by hand. Ready to submit has a Preview button and a real Send to SPS for review.
- `backend/collaboration.py`: saving a new document moved into `store_new_document()` (same behaviour) so checklist uploads use it too; every upload checks the checklist.
- Tested: 83 backend tests (9 new) and 29 Judge tests pass; browser walk-through as PI.

## Step 14: Applications tab and one shared team list (branch `my-forms`)

Details: `MY_FORMS.md` ("Applications tab").

- New **Applications** tab for PIs: start an application from its funding announcement (it gets its own number, SAMPLE-101 onward), see its dates, add and remove team members, send the team their questions. The "Team forms" section under My forms moved here.
- The team list stays the grants database's `team` collection, shared with the chat and the Collaboration page. Adding uses Charlie's `add_team_member`; removing uses the new `remove_team_member` in `judge/judge.py` (not a chat tool; let Charlie know, since it is in his file).
- On a machine without MongoDB the team can't be changed (the page says so); on the VM it works.
- Tested: 88 backend tests (5 new) and 29 Judge tests pass; browser walk-through as PI with a stand-in team list.

## Step 15: administrator data and the document filler (branch `my-forms`)

Details: `DOC_FILLER.md`.

- New tables `institutions`, `institution_contacts` (fictional administrator data from `samples/admin/institutions.json`, loaded at startup with demo sign-in) and `filled_documents`.
- New: `backend/institution_data.py`, `backend/fill.py` (`/api/fill`), `judge/doc_filler.py`, `forms/fill_maps/`, two real blank forms in `forms/`, three TEST FORMS and an answer key in `samples/test_forms/`, and `python -m backend.run_fill_test` (end-to-end test with the real model).
- Changed: `backend/collaboration.py` (`store_new_document` can skip the checklist tick: drafts never complete items), `backend/main.py`, `backend/db.py`, `dashboard/index.html` and `app.css` (Fill forms panel), `judge/judge.py` (loads the `fill_document` chat tool), `agents/llms/form_builder.json` and `agents/judge.json` (the tool and one routing line).
- To measure the model on the VM: `docker compose exec app python -m backend.run_fill_test`.

## Step 16: the team's own accounts and emailing each other (branch `team-accounts`)

The team's names, NetIDs and emails come from the VM's MariaDB (database `Collaborators`, table `Affiliation`),
never from the repository (it is public). Only the NetIDs listed in `TEAM_NETIDS` are used, so nobody else in
that table (e.g. real faculty) gets an account or can be emailed through the chat.

- At startup each listed NetID becomes a **PI sign-in account** (`backend/db.py: seed_team_accounts`), shown on the demo sign-in page next to Demo PI 1 and 2.
- The Judge's **people directory** (`judge/judge.py: load_people`) is now `people.json` (the fictional demo people, unchanged) **plus** the team accounts (`judge/team_accounts.py`, cached 5 minutes). So the chat can find a teammate and add them to a team, and forms, checklists and "Applications you're helping with" reach their account.
- New Judge tool **`draft_custom_emails`**: "email Nina and Colin that the budget draft is ready" drafts one email per person, shows them, and sends only after a yes in the next message (`send_approved_emails`, same check as the CV emails). Only team accounts can receive these; addresses come only from MariaDB. Emails leave from the app's Gmail account (`GMAIL_SENDER`) with **Reply-To = the signed-in person**.
- New dependency `pymysql` (judge/requirements.txt). New settings in `.env` (see `.env.example`): `TEAM_NETIDS`, `MYSQL_HOST`, `MYSQL_PORT`, `MYSQL_USER` (read-only user), `MYSQL_PASSWORD`, `MYSQL_DATABASE`; `compose.yaml` passes them to the container.
- On the VM: each teammate's row must be in `Affiliation` (Name, Email, netID). Set the settings in `.env`, then `docker compose up -d --build`. The log says `loaded N team accounts from MariaDB`, or which NetIDs it couldn't find.
- Tested: 96 backend tests (7 new, MariaDB faked) and 29 Judge tests pass. Not yet run against the real MariaDB.
- Past grants: `agents/settings.json` `library_db` is now `grant_rag` (the VM's `team44_shc22039_demo` no longer exists; `grant_rag.past_submissions` has the chunks). `LIBRARY_DB` / `LIBRARY_COLLECTION` in `.env` override it.
- The chat can now see the app's applications: new Judge tools `my_applications` and `application_status` read them from this app's SQLite (through `backend/team.py`, registered in `form_builder.SERVICE`), with the Applications tab's permission checks (owner or SPS: the whole application; a team member: dates and their own checklist items). Before, the chat only saw MongoDB's old `requests` records. One routing line in `agents/judge.json`. Tests: 100 backend, 29 Judge.
- Co-Investigators get two checklist items with an Upload button, whatever the sponsor: **Research plan section** and **Budget for their part of the work** (`judge/doc_catalog.py`: new who `each_coi`, when `coi`; `backend/checklist.py`). They appear as soon as a Co-Investigator is added to the team (Applications tab or chat), and their upload goes into the application's documents. A Co-I's upload never ticks the PI's own Research Strategy or Budget. Tests: 101 backend, 29 Judge.
- Requirements → "Your team's items" now also lists what the team has finished ("Done by the team"), with Preview / Download of each uploaded file. Before, finished items vanished and only the count changed.
- **Files in the AI chat** (`backend/chat_files.py`, `/api/chat-files`, table `chat_files`): a 📎 button in the assistant attaches a Word (.docx), PDF or text file. It stays private to that person and chat until they ask to save it. The chat can: read it (questions, reference: `read_chat_file`), save it into an application (`save_chat_file`), fill an attached PDF form for a team member (`fill_chat_file`: saved into the application, then the document filler makes a draft), bring an application document into the chat (`open_application_document`), and revise a Word file (`revise_chat_file`: exact text replacements the model proposes and code applies, and/or one font and body size). A revision is a downloadable copy; it becomes a **new version** of the application document only after a yes in the user's next message (`save_revision`, checked in code like the emails); the original stays in the version history. Note: the Judge runs on Claude, so attached file text goes to Claude (fine for the demo with fictional files; not for confidential proposals without approval). Tests: 105 backend (4 new), 29 Judge.
- **The PI's Collaboration tab is hidden for now** (`dashboard/index.html`: `PI_COLLAB=false`; set it to `true` to bring it back). PIs land on Applications. Guests (outside collaborators) and SPS keep their Collaboration views, and nothing in the backend changed. Texts that pointed to "the Collaboration page" now point to the Applications page or the application's documents.
- **SPS's Form templates tab is hidden for now** (`dashboard/index.html`: `SPS_TEMPLATES=false`; set `true` to bring it back). SPS top tabs: Applications, Deadlines. The per-application Forms tab (who answered what) stays. PIs still review and send the drafted questions from the application's page (Applications tab).
- **Renamed to HuskyGrant**, with "AI grant application assistant" in small text under the name: browser tab title, sign-in page, and the PI and SPS headers (`dashboard/index.html`, `.brand` in `app.css`). Team emails now end "Sent by NAME from HuskyGrant."
