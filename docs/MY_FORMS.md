# My Forms, checklists and deadlines: schema, API and pages

_Built 2026-11-29 on branch **`my-forms`**, made from `judge-agent` (commit `c74ef66`). The other docs in `docs/` describe the older `main` snapshot; this file covers only what My Forms adds. Design and task list: `engineering/my-forms-implementation.md` and `engineering/my-forms-todo.md`._

## Files

| File | What |
|---|---|
| `backend/forms.py` (new) | The `/api/forms` routes, permission checks, sending forms to the team, running the Form Builder in the background, and the functions the chat tools use |
| `backend/db.py` | 4 new tables (below) |
| `backend/main.py` | Registers the forms router and seeds the two ready-made forms at startup |
| `backend/assistant.py` | Gives the Judge's chat session the signed-in user, so the form tools check permissions |
| `judge/form_catalog.py` (new) | The fixed list of questions the agent may use, the seed forms, and answer checking (code, never a model) |
| `judge/form_builder.py` (new) | The Form Builder agent: reads the announcement, asks the local model for requirements and rules, checks every quote; MongoDB copy; chat tools. `python judge/form_builder.py FILE` tries it on one file |
| `judge/judge.py` | Loads the form tools; Judge-level `preview_forms_to_send` / `send_forms_to_team` with the approval check in code |
| `agents/llms/form_builder.json` (new) | The Form Builder specialist, on `llama3.1:8b` (local Ollama) |
| `agents/judge.json` | Two routing lines for forms |
| `people.json` | `login_id` added to P001 (pi.demo1) and P005 (pi.demo2), so team members can be matched to sign-ins |
| `dashboard/index.html`, `dashboard/app.css` | My forms tab, form renderer, Team forms, SPS Forms tab and Form templates queue |
| `tests/test_forms.py` (new), `judge/test_judge.py` | 12 + 5 tests |
| `backend/checklist.py` (new) | Checklists per person, deadlines, ticking items off, Send to SPS (`/api/checklist`) |
| `judge/doc_catalog.py` (new) | The fixed list of application documents and who provides each |
| `backend/collaboration.py` | Saving a new document moved into `store_new_document()` (same behaviour), and every upload now checks the checklist |
| `tests/test_checklist.py` (new) | 9 tests |
| `backend/team.py` (new) | Applications tab: start an application from its announcement; add and remove team members |
| `judge/judge.py` | One new function, `remove_team_member` (next to Charlie's `add_team_member`; not a chat tool) |
| `tests/test_team.py` (new) | 5 tests |

## Database

Added to `SCHEMA` in `backend/db.py` (new tables only; no existing table changed). Seeded by `backend/forms.init()` at startup: an approved **General information** form and a ready-made **RFA-HG-27-007** form (the demo fallback).

| Table | Purpose | Key columns |
|---|---|---|
| `form_templates` | A form: its questions as data | `kind` (general/announcement), `opportunity_id` (e.g. RFA-HG-27-007), `application_id` (the application whose announcement it was made from), `fields_json` (field definitions, see `judge/form_catalog.py`), `source` (manual/agent), `status` (draft/approved/retired), `agent_run_id`, `approved_by/at` |
| `form_assignments` | One person's copy of a form | `template_id`, `user_id`, `application_id` (NULL for General), `team_role` (PI/Co-Investigator/Collaborator), `status` (Not started/In progress/Submitted), `due_at`, `assigned_by`, `submitted_at`. `UNIQUE(template_id, user_id, application_id)` |
| `form_answers` | Answers, one row per question | `(assignment_id, field_key)` PK, `value_json`, `source` (user / prefill-confirmed) |
| `agent_runs` | What the Form Builder agent did | `kind` (build_form), `application_id`, `opportunity_id`, `started_by`, `model`, `status` (running/done/failed), `summary`, `error`, `result_json` (requirements and rules with quotes and flags) |

- No salary is stored in these tables. Answers never go into any AI prompt or into `activity_logs`.
- New activity events: `form_submitted`, `form_reopened`, `form_approved`, `forms_sent`, `form_drafted_by_ai`. New notifications: `form_assigned`, `form_submitted`.
- **MongoDB (`grants` database of the Judge):** the Form Builder also copies an announcement's `sections`, `requirements`, `rules` and `rules_status` onto its `opportunities` document (`opportunity_id` = announcement number), through the `write_db()` guard. This copy is best-effort; the form itself lives in SQLite. The grant team is read from `grants.team` and linked to app users by `people.json` `login_id` (or by email for guests).
## API (`/api/forms`)

All routes need a signed-in user. Bodies are **JSON** (except `generate`, which takes a file upload). Errors as above; validation errors are `422` with `{"detail": {"message": "...", "errors": {"<field key>": "<sentence>"}}}`.

| Method & path | Who | What |
|---|---|---|
| `GET /mine` | Any | The caller's forms (General first). Creates the General form for investigators. Guests: only their application's forms |
| `GET /assignments/{id}` | the assignee; SPS and the application owner read-only | `{assignment, fields, answers, prefill, can_edit}`. `prefill` = answers from the person's earlier forms, offered for confirmation, never saved for them |
| `PUT /assignments/{id}/answers` | the assignee | `{"answers": {...}, "prefilled": [keys]}`. Saves a draft (types checked, "required" not yet). 409 if submitted |
| `POST /assignments/{id}/submit` | the assignee | Optional same body. Full check; Submitted; notifies the owner |
| `POST /assignments/{id}/reopen` | assignee, owner, SPS | Back to In progress |
| `GET /applications/{app}/overview` | Owner, SPS | Team (with who has an account), forms for the application, everyone's status, latest Form Builder runs |
| `GET /applications/{app}/assignments` | Owner, SPS | Who has which form and its status |
| `GET /applications/{app}/assignments/{id}/answers` | Owner, SPS | Read-only answers |
| `POST /applications/{app}/send` | Owner, SPS | `{"template_id": n, "due_at": "YYYY-MM-DD"?}`. Approved forms only. One form per team member with an account → `{sent_to, already_had_it, needs_an_invitation, note, due_at}` |
| `POST /applications/{app}/generate` | Owner, SPS | multipart: `file` (.pdf .html .htm .docx .txt, ≤25 MB; optional if the announcement is already in the application's documents) and `opportunity_id` (optional). Starts the Form Builder in the background → `{agent_run_id, status, model}` |
| `GET /agent/runs/{id}` | whoever started it, SPS | `{status, summary, error, model, template_id}` |
| `GET /agent/health` | Any | Is the Form Builder's model reachable in Ollama? |
| `GET /templates?status=draft` | SPS (all), PIs (their applications'); guests 403 | Forms to review |
| `GET /templates/{id}` | SPS; owner; any investigator for ready-made approved forms | Fields plus the agent's requirements and rules (quotes, flags) |
| `PUT /templates/{id}` | SPS, owner | `{"fields": [...], "title"?}`. Drafts only; fields are checked |
| `POST /templates/{id}/approve` · `/retire` | SPS, owner | Status change |

**Chat:** the Judge has two new tools (`preview_forms_to_send`, `send_forms_to_team`, approval checked in code like the CV emails) and a new specialist `form_builder` (`draft_announcement_form`, `form_status`). `backend/assistant.py` now gives the Judge session the signed-in user, so these tools use the same permission checks as the routes above.

## Document filler

Filling uploaded PDF forms from saved answers and the (fictional) administrator data is described in `DOC_FILLER.md`.

## Checklists and deadlines (`backend/checklist.py`)

**When:** every time an announcement is read (My forms → Team forms → Create form with the Form Builder). First, straight away and without AI, the standard NIH list and the dates; then, after the model runs, the extra documents the announcement asks for (each with its quote). Reading a new announcement refreshes the list: done items stay done, open items that no longer apply are removed.

**Who gets what** (`judge/doc_catalog.py`): the PI (application owner) gets the application's documents (Specific Aims, Research Strategy with the page limit read from the announcement, budget, justification, facilities, equipment, DMS plan, …). Every PI and Co-Investigator gets a biosketch and a research security training item. Everyone gets their team form. With two or more PIs: a leadership plan (PI) and a Multiple PI Certification for each PI. People at another institution get the subrecipient package. Team members without an app account show up for the PI as "invite them first".

**Done:** automatically when a matching document is uploaded (the uploader's own item; or the person named on the file, e.g. "Biosketch - Rossi"; or an application item uploaded by the PI/SPS) or when the person submits their form; or by hand with Mark done. No SPS sign-off per item.

**Deadlines:** sponsor due date from the announcement; SPS internal deadline = 5 business days earlier; the PI's items are due on the SPS date; everyone else's items and forms are due 7 days before that.

**Tables:** `requirement_items` (application, document key, person, user, role, source nih/announcement/team, quote, page limit, due date, status, the document that completed it) and `application_dates` (sponsor_due, sps_internal).

| Method & path | Who | What |
|---|---|---|
| `GET /api/checklist/mine` | Any | My items in every application (guests: their application) |
| `GET /api/checklist/applications/{app}` | Owner, SPS | The whole team's items and the dates |
| `POST /api/checklist/items/{id}/done` · `/undo` | the item's person, owner, SPS | Mark done / not done |
| `POST /api/checklist/items/{id}/upload` | the item's person (guests too), owner, SPS | Upload the file for this item (stored as an application document) and mark it done |
| `GET /api/checklist/deadlines` | Any | Calendar entries: sponsor and SPS dates (owner/SPS), my items and forms, my team's open items (owner) |
| `POST /api/checklist/applications/{app}/send-to-sps` | Owner | Status → In review by SPS; notifies SPS. Allowed with open items (the response says how many) |

## Applications tab (`backend/team.py`, routes under `/api/forms`)

**One team list.** The team is the grants database's `team` collection, the same list the chat assistant (`list_team`, `add_team_member`) and the Collaboration page's "Grant teams" use. The page adds people through the Judge's own `add_team_member` (same checks, same `write_db()` guard) and removes them with the new `remove_team_member`. People are picked from `people.json`, like in the chat. The application's owner always counts as its PI, even if the list doesn't name them. Without the grants database (e.g. on a laptop) the team can't be changed and the page says so; everything else works.

**New applications** are numbered SAMPLE-101, SAMPLE-102, … (Charlie's demo data uses SAMPLE-001..005), named from the announcement's title unless the PI types a name. The owner goes on the team as PI, and the announcement is read in the background (checklist and deadlines first, then the questions).

**Team changes** refresh the checklist (a removed person's open items go; done items stay). A removed person's unanswered questions for that application are deleted; submitted answers are kept.

**Sending questions:** "Send questions to N people" approves the questions (if they're still a draft) and sends them to everyone on the team who has an account and hasn't got them. Pressing it is the person's approval; "See the questions" shows each question with the announcement sentence it comes from and lets the PI remove questions first.

| Method & path | Who | What |
|---|---|---|
| `GET /my-applications` | Investigators | My applications with SPS date, team size and how many answered |
| `POST /applications` | PIs | multipart `file` (announcement) and optional `title` → `{application_id, agent_run_id, …}` |
| `GET /applications/{app}/page` | Owner, SPS | Title, announcement number, dates, team with each person's status (answered / started / not_started / not_sent / needs_account), `team_editable`, the questions, the latest reading run |
| `GET /people?q=` | Investigators | Search the people file |
| `POST /applications/{app}/team` | Owner, SPS | `{"person_id": "P005", "role": "Co-Investigator"}` |
| `DELETE /applications/{app}/team/{person_id}` | Owner, SPS | Remove someone (not the owner: 409) |
| `POST /applications/{app}/send` | Owner, SPS | now also takes `"approve_draft": true` |

## Pages

| Who | Where | What they can do |
|---|---|---|
| PI and internal contributor | **My forms** tab (badge = forms not yet submitted) | Fill in the General information form once; open each grant form (tagged with the announcement and application at the bottom of its card), save drafts, submit, reopen. Answers known from earlier forms appear pre-filled with "Please check it" |
| PI (owner) | **Applications** tab | List of their applications; **Start a new application** from an announcement; one application's page: key dates, **Team** (add from the people list, remove, each person's status, view answers), **Questions for your team** (see them, send them). The old "Team forms" section under My forms is gone |
| Guest (external contributor) | **My forms** tab | Only the forms for the application they were invited to; no General form |
| SPS | **Forms** tab on each application; **Form templates** top tab | Same team view as the owner; review queue of AI drafts |
| Everyone | **Requirements** tab (was the sample "Requests") | Their own checklist: upload or mark done; "Why it's needed" quote; the PI also sees the team's open items |
| PI | **Ready to submit** | Finished items with **Preview** (PDF opens in the review window with comments) or Download, "Not done yet", and **Send to SPS for review** |
| Everyone | **Deadlines** | Real dates only (the sample dates are gone); empty until an announcement is read or something is assigned with a due date |

Each question can show "Why we ask" (the announcement sentence it comes from) and "Used for" (which grant documents use the answer).

## Decisions made while building (change them if the team disagrees)

- Guests don't get a General form; they answer only their application's form.
- The owner PI and SPS can both approve AI drafts, and both can read team members' answers.
- Known answers are shown pre-filled for the person to confirm; they're never saved for them.
- SPS internal deadline: 5 business days before the sponsor's due date. Team members' items and forms: 7 days before that.
- No emails: people are told through in-app notifications.
- Outside-institution questions (grants office contact, FDP Clearinghouse) are always asked of people at another institution, because subrecipient paperwork needs them for any announcement.
- If the grant team list (MongoDB) can't be read, the people already working on the application in the app are used instead, and the page says so.

## Known limits

- **Not yet tested with the real model.** The tests and the browser check used a stand-in for Ollama. Run `python judge/form_builder.py <announcement file>` on the VM to see what `llama3.1:8b` actually finds before demo day.
- The chat path uses the Judge, which is set to `claude-opus-5-5` on this branch: the Judge's routing and reply go through Claude, while the Form Builder's own work stays on Ollama.
- HTML announcements can't be uploaded as application documents (the app allows .pdf .doc .docx .xls .xlsx .txt); use the upload on the Team forms section instead.
