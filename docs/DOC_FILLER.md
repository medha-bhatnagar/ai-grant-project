# Document filler and administrator data

_Built 2026-12-02 on branch `my-forms`. Fills fillable PDF forms from data the app already has, and measures how well it does._

## What it does

A PI (or a team member, for themselves) picks a fillable PDF uploaded to an application and who it's for. The app fills what it can and saves a **draft** as a new document ("… (draft, auto-filled)"), with a report for every field: **filled** (value and where it came from), **needs you** (and why), **signature: left blank**, or **not needed**. It never signs, never submits, and a draft never ticks a checklist item.

Where: Applications → an application → **Fill forms from saved answers** (PI: add forms, fill for anyone on the team); team members: Applications → "Applications you're helping with" → **Fill my forms**. In the chat: "fill the ICF for Dr. Rahman on SAMPLE-101" (tool `fill_document`).

## How it decides what goes where

| Tier | For | How | Time on the VM |
|---|---|---|---|
| 1. Known form | The NIH Multiple PI Certification and the ICF Subrecipient form | A map, field by field, in `forms/fill_maps/<form>.json`, written by a person from where each box sits on the page (the ICF's internal names don't match its labels: "STATE" is the address box, "PHONE" is State, "FAX" is ZIP…) | seconds |
| 2. Any other fillable PDF | e.g. the three test forms | `llama3.1:8b` reads each field's name and the label printed next to it and picks ONE data key from a fixed list (`KEYS` in `judge/doc_filler.py`) or "none". The model also sees each field's section heading and the form title. Code then checks every pick (see below) | about 1 minute per 25 fields |

**The model never sees anyone's data and never writes a value.** Values come only from the database.

## Where the values come from (`backend/fill.py`, `values_for`)

| Data keys | Source |
|---|---|
| `person.*` | the person's General form and this application's form (newest wins), then `people.json`, then the team list |
| `application.*` | the application, the Form Builder's reading of the announcement (sponsor, cost sharing), the deadlines |
| `applicant.*` | administrator data for the applicant institution (UConn Health) |
| `institution.*` | administrator data for the person's own institution (the subrecipient, for outside people); their own form answers fill gaps (grants contact, FDP) |

## Administrator data (`backend/institution_data.py`)

- Tables `institutions` (UEI, FEIN, address, congressional district, eRA IPF, F&A and fringe rates, assurances, FDP and FCOI) and `institution_contacts` (signing official, SPS, grants admin, financial, IRB).
- Filled at startup (demo sign-in only) from **`samples/admin/institutions.json`: FICTIONAL** (UEIs like `DEMOUEI00001`, `example.org` emails). Rows SPS enters later (`source='sps'`) are never overwritten.
- **No salaries.** Budgets stay with the budget agent.
- This module is the only thing that reads these tables, so moving them to the team's MySQL `affiliation` database (plan item D6.1) changes this one file. Needs the team's OK on the tables and a MySQL driver.

## New tables (additions only)

`institutions`, `institution_contacts`, `filled_documents` (each draft: source document and version, draft document, who it's for, tier, field report, counts, job).

## Routes (`/api/fill`)

| Method & path | Who | What |
|---|---|---|
| `GET /applications/{app}/documents` | PI, SPS, team members (their own drafts only) | Fillable PDFs on the application (known form or not), the team, past drafts |
| `POST /applications/{app}/documents/{doc}` | yourself; the PI or SPS for anyone on the team | `{"person_id"\|"user_id", "ai": bool}` → background job `{run_id}`. `ai: true` uses the model even on a known form (to measure it) |
| `GET /runs/{id}` | whoever started it, SPS | status, summary, the draft and its report |
| `GET /filled/{id}/file` | the person, whoever made it, the PI, SPS | the draft PDF |
| `GET /institutions` | PI, SPS | the administrator data (read-only) |

## Test material

- `forms/nih_multiple_pi_certification.pdf`, `forms/icf_subrecipient.pdf`: real blank forms, with their maps.
- `samples/test_forms/test_*.pdf`: three made-up fillable **TEST FORMS** (subaward commitment, key personnel sheet, applicant institution sheet) with unfamiliar field names; `make_test_forms.py` rebuilds them; `answer_key.json` says what every field should get.

## Code's checks on the model's picks (tier 2)

The model only proposes; `_check_pick` in `judge/doc_filler.py` decides:

- yes/no keys only for checkboxes; signatures and signing dates are never filled; unknown keys are refused.
- **Whose institution:** if the field's own words, else its section heading, else the form title say "subrecipient / subaward" or "prime / applicant" (and not both), an `applicant.X` pick becomes `institution.X` or the other way round.
- **Money** ("$", amount, budget, total): left for a person (only the cost-sharing amount may be filled).
- **Dates:** a field that says "date" only gets one of the saved dates; and keys like the F&A rate, fringe rate, rate agreement date, sponsor due date, training date and person months need their own words in the label ("indirect / F&A", "fringe", "agreement", "due", "training", "months").

These came from the first real-model run on the VM (2 Dec 2026): 9 wrong values on the test forms, all of them now caught (`tests/test_fill.py::test_real_model_mistakes_are_caught`).

## Running the end-to-end test

```bash
# on the VM, inside the test copy's container
docker compose exec app python -m backend.run_fill_test                                    # short built-in announcement
docker compose cp ~/rfa-007.pdf app:/tmp/rfa-007.pdf
docker compose exec app python -m backend.run_fill_test --announcement /tmp/rfa-007.pdf   # the real one
```

It uses its own temporary database (the app's data and the grants database are untouched). It starts an application with the Form Builder, builds the team, saves Dr. Rossi's answers, uploads the five forms, fills each for the right person (the two real forms a second time with the model alone), and scores every field: **correct, WRONG (must be 0), missed, no data, left for a person**, plus the time.

Results here with the stand-in model: everything correct, 0 wrong (this checks the plumbing and tier 1; tier 2 accuracy needs the real model).

First real-model run (VM, 2 Dec 2026, before the checks above): known forms 29/29, test forms 58/67 with 9 wrong. The "(model only)" runs on the two real forms are a stress test (the ICF's internal field names are misleading); they're why those forms have maps.

## Known limits

- Fillable PDFs only. Flat or scanned PDFs and Word files aren't filled yet.
- Tier-2 accuracy depends on `llama3.1:8b`; run the test on the VM to measure it.
- Values that need a person stay blank: signatures, dates of signing, amounts, periods of performance, certifications (debarment, export controls).
