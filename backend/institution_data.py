"""Administrator data (institutions, their signing officials and contacts, rates, assurances): the only module
that reads or writes it, so moving it to the team's MySQL/PostgreSQL database later changes this file alone
(engineering/implementation-todo.md D6.1, R1.3).

The repo ships FICTIONAL data in samples/admin/institutions.json, loaded at startup. Rows SPS entered
(source='sps') are never overwritten by the seed. No salaries here: budgets go through the budget agent.
"""
import json
import re
from pathlib import Path

from . import config

SEED = Path(config.BASE).parent / "samples" / "admin" / "institutions.json"
FIELDS = ["legal_name", "address", "city", "state", "zip", "congressional_district", "uei", "fein", "era_commons_ipf",
          "fa_rate_percent", "fa_base", "fa_agreement_date", "cognizant_agency", "fringe_rate_percent",
          "human_subjects_assurance", "animal_welfare_assurance", "fdp_clearinghouse", "coi_policy_compliant"]
HOME_INSTITUTION = "uconn-health"


def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_seed(con, path=SEED):
    """Upsert the fictional seed. Returns how many institutions were loaded."""
    if not Path(path).is_file():
        return 0
    data = json.loads(Path(path).read_text())
    n = 0
    for inst in data.get("institutions", []):
        row = con.execute("SELECT source FROM institutions WHERE id=?", (inst["id"],)).fetchone()
        if row and row["source"] != "demo_seed":
            continue   # SPS's own values win
        values = [inst.get(f) for f in FIELDS]
        values = [int(v) if isinstance(v, bool) else v for v in values]
        con.execute(f"""INSERT INTO institutions(id, names_json, {', '.join(FIELDS)}, source, updated_at)
                        VALUES(?,?,{','.join('?' * len(FIELDS))},'demo_seed',?)
                        ON CONFLICT(id) DO UPDATE SET names_json=excluded.names_json,
                        {', '.join(f'{f}=excluded.{f}' for f in FIELDS)}, updated_at=excluded.updated_at""",
                    (inst["id"], json.dumps(inst.get("names", [])), *values, _now()))
        con.execute("DELETE FROM institution_contacts WHERE institution_id=?", (inst["id"],))
        for role, c in (inst.get("contacts") or {}).items():
            con.execute("INSERT INTO institution_contacts VALUES(?,?,?,?,?,?)",
                        (inst["id"], role, c["name"], c.get("title"), c.get("email"), c.get("phone")))
        n += 1
    return n


def _norm(text):
    return re.sub(r"\s*\((?:external|demo)\)\s*", " ", str(text or ""), flags=re.I).strip().lower()


def find_institution(con, name_or_id):
    """An institution by id, legal name or one of its names (people.json uses names like 'Partner University
    (external)'). None if unknown."""
    if not name_or_id:
        return None
    row = con.execute("SELECT * FROM institutions WHERE id=?", (name_or_id,)).fetchone()
    if row:
        return dict(row)
    want = _norm(name_or_id)
    for r in con.execute("SELECT * FROM institutions"):
        if want in {_norm(n) for n in json.loads(r["names_json"])} | {_norm(r["legal_name"])}:
            return dict(r)
    return None


def contacts(con, institution_id):
    return {r["role"]: dict(r) for r in con.execute("SELECT * FROM institution_contacts WHERE institution_id=?",
                                                    (institution_id,))}


def home(con):
    """The applicant institution (UConn Health)."""
    return find_institution(con, HOME_INSTITUTION)


def listing(con):
    """All institutions with their contacts, for the SPS view and the filler's report."""
    out = []
    for r in con.execute("SELECT * FROM institutions ORDER BY id='uconn-health' DESC, legal_name"):
        d = dict(r)
        d["names"] = json.loads(d.pop("names_json"))
        d["contacts"] = contacts(con, r["id"])
        out.append(d)
    return out
