"""End-to-end test of the document filler, with the real model. Runs in its own temporary database and folder,
so it never touches the app's data or the grants database.

    python -m backend.run_fill_test                                  # short built-in announcement (a few minutes)
    python -m backend.run_fill_test --announcement /tmp/rfa-007.pdf  # the real one (about 12 more minutes)

The chain: fictional administrator data -> PI starts an application from the announcement (Form Builder)
-> team: Dr. Elena Rossi (pi.demo2, internal) and Dr. Aisha Rahman (outside, no account) -> Dr. Rossi fills
her forms -> five fillable PDFs are uploaded (two real forms, three made-up TEST FORMS) -> each is filled for
the right person, the real forms twice (with their map, and by the model alone, to measure the model)
-> every field is scored against samples/test_forms/answer_key.json (or the form's map).

Scores per form: correct, WRONG (a value in the wrong box: must be 0), missed (data existed but the box was
left blank), no data (right box, nothing saved), left for a person, and the time it took.
"""
import argparse
import io
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SHORT_ANNOUNCEMENT = """Part 2. Full Text of Announcement
Section I. Notice of Funding Opportunity Description
This announcement (RFA-ZZ-27-001) invites applications for a demonstration genomics center.
Section II. Award Information
Application budgets are limited to $500,000 direct costs per year. The maximum project period is 5 years.
Section III. Eligibility Information
This NOFO does not require cost sharing. Multiple PDs/PIs are allowed.
Section IV. Application and Submission Information
The PD/PI is expected to devote at least 3 person months, based on a 12-month calendar.
The Research Strategy is limited to 12 pages. Application Due Date(s): March 16, 2027
Section V. Application Review Information
"""

ROSSI_GENERAL = {"full_name": "Elena Rossi, PhD", "email": "erossi@example.org", "phone": "860-555-0105",
                 "era_commons_id": "EROSSI_DEMO", "orcid": "0000-0000-0000-0005", "organization": "uconn_health",
                 "department": "Biostatistics Center", "title": "Biostatistician", "appointment": "12-month",
                 "research_security_training_date": "2026-09-15", "sciencv_biosketch": "yes",
                 "education": [{"institution": "Northeast Example University", "degree": "PhD", "year": 2014,
                                "field": "Biostatistics"}]}


def setup_environment():
    tmp = Path(tempfile.mkdtemp(prefix="fill-test-"))
    os.environ.update(DB_PATH=str(tmp / "app.db"), STORAGE_DIR=str(tmp / "uploads"), AUTH_PROVIDER="demo", ALLOW_DEMO="1")
    os.environ.setdefault("USERS_CSV", str(ROOT / "backend" / "allowed_users.demo.csv"))
    return tmp


def fake_team_list():
    """An in-memory team list instead of the grants database (the team isn't what's being measured)."""
    import form_builder
    import judge
    team = []

    def add(request_id, person_id, role, invited_by=""):
        p = next(x for x in judge.load_people() if x["id"] == person_id)
        team.append({"request_id": request_id, "person_id": person_id, "name": p["name"], "role": role,
                     "email": p["email"], "institution": p["institution"]})
        return f"Added {p['name']} to {request_id} as {role}."
    judge.add_team_member = add
    judge.remove_team_member = lambda request_id, person_id: "removed"
    form_builder.team_members = lambda request_id: [m for m in team if m["request_id"] == request_id]
    form_builder.save_opportunity = lambda *a, **k: None


def wait(client, path, every=3, limit=3600):
    t0 = time.time()
    while True:
        r = client.get(path).json()
        if r.get("status") != "running":
            return r, time.time() - t0
        if time.time() - t0 > limit:
            sys.exit(f"gave up waiting for {path}")
        time.sleep(every)


def score(form_name, expected, draft_values, values, report):
    """Compare every field of one filled form with what it should have got."""
    rows = {r["field"]: r for r in report}
    out = {"correct": 0, "wrong": 0, "missed": 0, "no_data": 0, "for_a_person": 0, "problems": []}
    for field, want in expected.items():
        got = draft_values.get(field, "")
        status = rows.get(field, {}).get("status")
        if want in (None, "signature"):
            if got not in ("", "/Off"):
                out["wrong"] += 1
                out["problems"].append(f"{field}: should be left for a person but got {got!r}")
            else:
                out["for_a_person"] += 1
            continue
        key = want if isinstance(want, str) else want["key"]
        value = (values.get(key) or {}).get("value")
        if isinstance(want, dict) and "check_when" in want:          # a yes/no checkbox
            should = value == want["check_when"]
            ticked = got not in ("", "/Off")
            if value is None:
                out["no_data" if not ticked else "wrong"] += 1
                out.setdefault("no_data_fields", []).append(f"{field} ({key})")
            elif ticked == should:
                out["correct"] += 1
            else:
                out["wrong" if ticked else "missed"] += 1
                out["problems"].append(f"{field}: {'ticked' if ticked else 'not ticked'}, should be the opposite ({key}={value})")
            continue
        if isinstance(want, dict) and "states" in want:               # a known form's radio group
            state = (want["states"] or {}).get(value)
            if value is None:
                out["no_data" if got in ("", "/Off") else "wrong"] += 1
            elif state is None:
                out["correct" if got in ("", "/Off") else "wrong"] += 1
            elif got == state:
                out["correct"] += 1
            else:
                out["wrong" if got not in ("", "/Off") else "missed"] += 1
                out["problems"].append(f"{field}: got {got!r}, expected {state!r}")
            continue
        if value in (None, ""):
            if got:
                out["wrong"] += 1
                out["problems"].append(f"{field}: no data for {key}, but got {got!r}")
            else:
                out["no_data"] += 1
                out.setdefault("no_data_fields", []).append(f"{field} ({key})")
        elif got == str(value):
            out["correct"] += 1
        elif got:
            out["wrong"] += 1
            out["problems"].append(f"{field}: got {got!r}, expected {value!r} ({key}; picked {rows.get(field, {}).get('key')})")
        else:
            out["missed"] += 1
            out["problems"].append(f"{field}: left blank, expected {value!r} ({key}; {status})")
    return out


def expected_from_map(form_map):
    exp = {}
    for field, spec in form_map["fields"].items():
        if spec.get("signature"):
            exp[field] = "signature"
        elif spec.get("leave"):
            exp[field] = None
        else:
            exp[field] = {"key": spec["key"], "states": spec["states"]} if spec.get("states") else spec["key"]
    for field in form_map.get("leave", {}):
        exp[field] = None
    return exp


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--announcement", help="announcement file (.pdf .html .docx .txt); default: a short built-in one")
    ap.add_argument("--no-ai-on-known-forms", action="store_true", help="skip measuring the model on the two real forms")
    args = ap.parse_args()
    tmp = setup_environment()
    sys.path.insert(0, str(ROOT))
    from fastapi.testclient import TestClient
    from backend import db, main as app_main
    from backend.fill import values_for, _team
    import doc_filler
    fake_team_list()
    from pypdf import PdfReader

    print(f"model: {doc_filler.model()}   temporary data: {tmp}")
    with TestClient(app_main.app) as pi1, TestClient(app_main.app) as pi2:
        pi1.get("/auth/demo/login?login_id=pi.demo1")
        pi2.get("/auth/demo/login?login_id=pi.demo2")
        health = pi1.get("/api/forms/agent/health").json()
        print("model reachable:", health)

        # 1. the application, from the announcement (Form Builder)
        if args.announcement:
            name, data = Path(args.announcement).name, Path(args.announcement).read_bytes()
        else:
            name, data = "RFA-ZZ-27-001.txt", SHORT_ANNOUNCEMENT.encode()
        print(f"\n1. starting an application from {name}; Form Builder reading...")
        t0 = time.time()   # in this test the job runs inside the upload request, so time the request too
        r = pi1.post("/api/forms/applications", files={"file": (name, data, "application/octet-stream")}).json()
        app_id = r["application_id"]
        run, _ = wait(pi1, f"/api/forms/agent/runs/{r['agent_run_id']}", every=5)
        secs = time.time() - t0
        print(f"   application {app_id}")
        print(f"   Form Builder: {run['status']} in {secs:.0f}s. {run.get('summary') or run.get('error') or ''}")

        # 2. the team
        for pid in ("P005", "P008"):
            pi1.post(f"/api/forms/applications/{app_id}/team", json={"person_id": pid, "role": "Co-Investigator"})
        print("2. team: Dr. Maria Alvarez (PI), Dr. Elena Rossi (Co-I, pi.demo2), Dr. Aisha Rahman (Co-I, outside, no account)")

        # 3. Dr. Rossi fills her forms
        general = next(f for f in pi2.get("/api/forms/mine").json() if f["kind"] == "general")
        r = pi2.put(f"/api/forms/assignments/{general['id']}/answers", json={"answers": ROSSI_GENERAL})
        if r.status_code != 200:
            print("   Dr. Rossi's General form wasn't saved:", r.text[:300])
        page = pi1.get(f"/api/forms/applications/{app_id}/page").json()
        if page.get("questions"):
            pi1.post(f"/api/forms/applications/{app_id}/send",
                     json={"template_id": page["questions"]["template_id"], "approve_draft": True})
            mine = next((f for f in pi2.get("/api/forms/mine").json() if f.get("application_id") == app_id), None)
            if mine:
                a = pi2.get(f"/api/forms/assignments/{mine['id']}").json()
                answers = {}
                for f in a["fields"]:
                    k = f.get("key")
                    if f.get("type") == "yes_no":
                        answers[k] = "yes" if k == "human_samples" else "no"
                    elif f.get("type") == "person_months_by_year":
                        answers[k] = [2.0] * int(f.get("years") or 5)
                    elif k == "site":
                        answers[k] = "uconn_health"
                    elif k == "research_security_training_date":
                        answers[k] = "2026-09-15"
                    elif k == "era_commons_id":
                        answers[k] = "EROSSI_DEMO"
                r = pi2.put(f"/api/forms/assignments/{mine['id']}/answers", json={"answers": answers})
                if r.status_code != 200:
                    print("   Dr. Rossi's announcement form wasn't saved:", r.text[:300])
                print(f"3. Dr. Rossi saved her General form and her {page['questions']['count']}-question announcement form")
        else:
            print("3. Dr. Rossi saved her General form (no announcement questions were made)")

        # 4. upload the forms
        forms_dir, test_dir = ROOT / "forms", ROOT / "samples" / "test_forms"
        key = json.loads((test_dir / "answer_key.json").read_text())
        maps = {p.stem: json.loads(p.read_text()) for p in (forms_dir / "fill_maps").glob("*.json")}
        jobs = [  # (file, person, expected answers, measure the model on a known form?)
            (forms_dir / "icf_subrecipient.pdf", "P008", expected_from_map(maps["icf_subrecipient"]), False),
            (forms_dir / "nih_multiple_pi_certification.pdf", "owner", expected_from_map(maps["nih_multiple_pi_certification"]), False),
            (test_dir / "test_subaward_commitment.pdf", "P008", key["test_subaward_commitment.pdf"]["fields"], False),
            (test_dir / "test_key_personnel.pdf", "P005", key["test_key_personnel.pdf"]["fields"], False),
            (test_dir / "test_institution_sheet.pdf", "owner", key["test_institution_sheet.pdf"]["fields"], False),
        ]
        if not args.no_ai_on_known_forms:
            jobs += [(j[0], j[1], j[2], True) for j in jobs[:2]]
        doc_ids = {}
        for path, *_ in jobs:
            if path.name not in doc_ids:
                r = pi1.post("/api/collaboration/documents", data={"application_id": app_id, "name": path.stem, "category": "Blank form"},
                             files={"file": (path.name, path.read_bytes(), "application/pdf")})
                doc_ids[path.name] = r.json().get("id")
        print(f"4. uploaded {len(doc_ids)} fillable PDFs")

        # 5. fill and score
        print("\n5. filling and scoring")
        results = []
        with db.db() as con:
            team = {p.get("person_id"): p for p in _team(con, app_id)}
            owner = next(p for p in _team(con, app_id) if p.get("role") == "PI")
        for path, who, expected, ai in jobs:
            person = owner if who == "owner" else team[who]
            body = {"person_id": person["person_id"]} if person.get("person_id") else {"user_id": person["user_id"]}
            body["ai"] = ai
            t0 = time.time()
            r = pi1.post(f"/api/fill/applications/{app_id}/documents/{doc_ids[path.name]}", json=body).json()
            run, _ = wait(pi1, f"/api/fill/runs/{r['run_id']}", every=2)
            secs = time.time() - t0
            label = f"{path.name}{' (model only)' if ai else ''} for {person.get('name')}"
            if run["status"] != "done":
                print(f"   {label}: FAILED: {run.get('error')}")
                results.append({"form": label, "failed": run.get("error")})
                continue
            filled = run["filled"]
            pdf = pi1.get(f"/api/fill/filled/{filled['id']}/file").content
            got = {k: str(v.get("/V") or "") for k, v in (PdfReader(io.BytesIO(pdf)).get_fields() or {}).items()}
            with db.db() as con:
                values = values_for(con, app_id, person)
            s = score(path.name, expected, got, values, filled["report"])
            fillable = s["correct"] + s["missed"] + s["wrong"]
            results.append({"form": label, "tier": filled["tier"], "seconds": round(secs, 1), **s})
            print(f"   {label}\n      {filled['tier']}, {secs:.0f}s: correct {s['correct']}/{fillable}, WRONG {s['wrong']}, "
                  f"missed {s['missed']}, no data {s['no_data']}, left for a person {s['for_a_person']}")
            for p in s["problems"][:8]:
                print(f"         - {p}")
            if s.get("no_data_fields"):
                print(f"         no data saved for: {', '.join(s['no_data_fields'])}")

    total = {k: sum(r.get(k, 0) for r in results) for k in ("correct", "wrong", "missed", "no_data", "for_a_person")}
    print(f"\nTOTAL: correct {total['correct']}, WRONG {total['wrong']}, missed {total['missed']}, "
          f"no data {total['no_data']}, left for a person {total['for_a_person']}")
    out = tmp / "fill_test_report.json"
    out.write_text(json.dumps({"model": doc_filler.model(), "announcement": name, "results": results, "total": total}, indent=2))
    print(f"full report: {out}")
    return 1 if total["wrong"] else 0


if __name__ == "__main__":
    sys.exit(main())
