"""The project team's own accounts, read from the VM's MariaDB: database Collaborators, table Affiliation
(Name, Email, netID, Phone, title). Only the NetIDs listed in TEAM_NETIDS are used, so nobody else in that
table (e.g. real faculty) gets an account or can be emailed through the chat.

Settings (.env on the VM, never committed):
    TEAM_NETIDS      the team's NetIDs, comma-separated, e.g. meb23002,nvc23001,cjw22003,cjm22038,shc22039
    MYSQL_HOST       default 127.0.0.1
    MYSQL_PORT       default 3306
    MYSQL_USER       a READ-ONLY MariaDB user, default grantai_ro
    MYSQL_PASSWORD   its password
    MYSQL_DATABASE   default Collaborators

Each listed person becomes:
  - a PI sign-in account (backend/db.py: seed_team_accounts), login = the NetID;
  - an entry in the people directory the Judge reads (judge.py: load_people), so the chat can find the person,
    add them to a team, and email them (draft_custom_emails), and so forms and checklists reach their account.

No TEAM_NETIDS, or MariaDB unreachable: no team accounts (the demo people in people.json still work).
"""
import os
import re
import time

NETID = re.compile(r"[A-Za-z0-9._-]{2,40}")
CACHE_SECONDS = 300
_cache = {"at": 0.0, "people": None}


def netids():
    """The team's NetIDs from TEAM_NETIDS, lower case, in order, without duplicates."""
    out = []
    for n in re.split(r"[,\s]+", os.environ.get("TEAM_NETIDS", "").strip().lower()):
        if n and NETID.fullmatch(n) and n not in out:
            out.append(n)
    return out


def _fetch_rows():
    """Every row of the Affiliation table (read only). The table's name is matched without regard to case."""
    import pymysql
    con = pymysql.connect(host=os.environ.get("MYSQL_HOST", "127.0.0.1"), port=int(os.environ.get("MYSQL_PORT", 3306)),
                          user=os.environ.get("MYSQL_USER", "grantai_ro"), password=os.environ.get("MYSQL_PASSWORD", ""),
                          database=os.environ.get("MYSQL_DATABASE", "Collaborators"), connect_timeout=5,
                          read_timeout=10, cursorclass=pymysql.cursors.DictCursor)
    with con, con.cursor() as cur:
        cur.execute("SHOW TABLES")
        tables = [next(iter(r.values())) for r in cur.fetchall()]
        table = next((t for t in tables if str(t).lower() == "affiliation"), None)
        if not table:
            raise RuntimeError(f"no Affiliation table (tables: {', '.join(map(str, tables)) or 'none'})")
        cur.execute(f"SELECT * FROM `{table}` LIMIT 5000")
        return cur.fetchall()


def _field(row, *names):
    """A column's value by any of its likely names (Name / name, netID / NetID, Phone# / Phone, ...)."""
    low = {re.sub(r"[^a-z]", "", str(k).lower()): v for k, v in row.items()}
    for n in names:
        v = low.get(n)
        if v not in (None, ""):
            return str(v).strip()
    return ""


def read(fresh=False):
    """The listed team members found in Affiliation, as people-directory entries (cached for 5 minutes)."""
    wanted = netids()
    if not wanted:
        return []
    if not fresh and _cache["people"] is not None and time.time() - _cache["at"] < CACHE_SECONDS:
        return _cache["people"]
    try:
        rows = _fetch_rows()
    except Exception as e:   # remembered too, so a down database doesn't slow every page for 5 seconds
        print(f"team accounts: MariaDB can't be read ({e}); using the last list ({len(_cache['people'] or [])})", flush=True)
        _cache.update(at=time.time(), people=_cache["people"] or [])
        return _cache["people"]
    found = {}
    for r in rows:
        netid, name, email = _field(r, "netid").lower(), _field(r, "name"), _field(r, "email").lower()
        if netid in wanted and netid not in found and name and "@" in email:
            found[netid] = {"id": netid, "login_id": netid, "name": name, "email": email,
                            "title": _field(r, "title", "affiliation"), "department": "", "institution": "UConn",
                            "phone": _field(r, "phone", "phonenumber", "phoneno"),
                            "can_be_pi": True, "team_account": True}
    missing = [n for n in wanted if n not in found]
    if missing:
        print(f"team accounts: not in Affiliation (or no name/email): {', '.join(missing)}", flush=True)
    people = [found[n] for n in wanted if n in found]
    _cache.update(at=time.time(), people=people)
    return people
