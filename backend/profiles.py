"""Investigator profiles, kept in the team's MariaDB database (default: `affiliation`).

Every investigator (users with role 'pi') has exactly one row in `investigator_profiles`, keyed by their
login_id. The row is made when the app starts (for everyone already on the guest list) and when someone
signs in, and it is updated whenever they save their General information form, so the profile always
matches that form. Guests and SPS staff have no profile.

Routes (under /api/profiles, signed-in users only):
  GET /api/profiles/me              your own profile (investigators)
  GET /api/profiles                 every profile (SPS only)
  GET /api/profiles/{login_id}      one profile (SPS, or the person themselves)

If MariaDB isn't reachable (e.g. on a laptop), the rest of the app keeps working: these calls log a line
and the routes answer 503.
"""
import json
import os
from contextlib import contextmanager
from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException

from . import config, db
from .collaboration import current_user   # same sign-in check as every other route

# Settings come from the environment (compose.yaml / .env). The password can also be a Docker secret.
HOST = os.environ.get("MARIADB_HOST", "127.0.0.1")
PORT = int(os.environ.get("MARIADB_PORT", "3306"))
USER = os.environ.get("MARIADB_USER", "grant_app")
DATABASE = os.environ.get("MARIADB_DATABASE", "affiliation")
TABLE = "investigator_profiles"

# The General information form's answers that are copied onto the profile (field key -> column).
GENERAL_TO_COLUMN = {
    "full_name": "full_name", "email": "email", "phone": "phone", "orcid": "orcid",
    "era_commons_id": "era_commons_id", "organization": "organization",
    "organization_other": "organization_other", "department": "department", "title": "title",
    "appointment": "appointment", "education": "education_json",
    "research_security_training_date": "research_security_training_date",
    "sciencv_biosketch": "sciencv_biosketch",
}

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
  id INT AUTO_INCREMENT PRIMARY KEY,
  login_id VARCHAR(100) NOT NULL UNIQUE,      -- the user's sign-in name (NetID) in the web app
  app_user_id INT,                            -- users.id in the app's own database
  display_name VARCHAR(200),
  full_name VARCHAR(200),
  email VARCHAR(200),
  phone VARCHAR(50),
  orcid VARCHAR(30),
  era_commons_id VARCHAR(50),
  organization VARCHAR(50),                   -- uconn_health | uconn_storrs | other
  organization_other VARCHAR(200),
  department VARCHAR(200),
  title VARCHAR(200),
  appointment VARCHAR(20),                    -- 12-month | 9-month
  education_json TEXT,                        -- list of degree, field, institution, year
  research_security_training_date DATE,
  sciencv_biosketch VARCHAR(5),               -- yes | no
  active TINYINT NOT NULL DEFAULT 1,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


class ProfileStoreUnavailable(RuntimeError):
    pass


@contextmanager
def connect():
    try:
        import pymysql
        import pymysql.cursors
    except ImportError:
        raise ProfileStoreUnavailable("PyMySQL isn't installed (pip install PyMySQL)")
    try:
        con = pymysql.connect(host=HOST, port=PORT, user=USER, password=config.secret("MARIADB_PASSWORD"),
                              database=DATABASE, charset="utf8mb4", autocommit=False, connect_timeout=5,
                              cursorclass=pymysql.cursors.DictCursor)
    except pymysql.MySQLError as e:
        raise ProfileStoreUnavailable(f"MariaDB at {HOST}:{PORT}/{DATABASE} can't be reached: {e}")
    try:
        yield con
        con.commit()
    except pymysql.MySQLError as e:   # e.g. no permission, table missing: the rest of the app keeps working
        con.rollback()
        raise ProfileStoreUnavailable(f"MariaDB error: {e}")
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _clean(row):
    """A profile row as JSON-friendly values."""
    if not row:
        return None
    out = dict(row)
    out["education"] = json.loads(out.pop("education_json") or "[]")
    for k, v in out.items():
        if isinstance(v, (datetime, date)):
            out[k] = v.isoformat()
    return out


# ============================================================================ writes (the app's code only)

def init():
    """Create the table if needed and give every active investigator a profile. Called at startup."""
    try:
        with connect() as con, con.cursor() as cur:
            cur.execute("SHOW TABLES LIKE %s", (TABLE,))
            if not cur.fetchone():
                cur.execute(SCHEMA)   # needs CREATE; or make it by hand with Database/mariadb_profiles.sql
        with db.db() as local:
            users = [dict(r) for r in local.execute("SELECT * FROM users WHERE role='pi' AND active=1")]
        for u in users:
            ensure_profile(u)
        print(f"profiles: {len(users)} investigator profile(s) checked in MariaDB {DATABASE}.{TABLE}", flush=True)
    except ProfileStoreUnavailable as e:
        print(f"profiles: skipped ({e})", flush=True)


def ensure_profile(user):
    """Make sure this investigator has a profile row. Never overwrites what's there."""
    if not user or user.get("role") != "pi":
        return
    try:
        with connect() as con, con.cursor() as cur:
            cur.execute(f"""INSERT INTO {TABLE} (login_id, app_user_id, display_name, full_name, email)
                            VALUES (%s, %s, %s, %s, %s)
                            ON DUPLICATE KEY UPDATE app_user_id=VALUES(app_user_id), active=1""",
                        (user["login_id"], user["id"], user.get("display_name"), user.get("display_name"),
                         user.get("email") or None))
    except ProfileStoreUnavailable as e:
        print(f"profiles: couldn't make a profile for {user.get('login_id')}: {e}", flush=True)


def update_from_general_form(user, answers):
    """Copy the answers someone just saved on their General information form onto their profile."""
    if not user or user.get("role") != "pi":
        return
    cols = {}
    for key, value in (answers or {}).items():
        col = GENERAL_TO_COLUMN.get(key)
        if not col:
            continue
        if col == "education_json":
            value = json.dumps(value or [])
        elif value in ("", [], None):
            value = None
        cols[col] = value
    if not cols:
        return
    ensure_profile(user)
    try:
        with connect() as con, con.cursor() as cur:
            cur.execute(f"UPDATE {TABLE} SET {', '.join(f'{c}=%s' for c in cols)} WHERE login_id=%s",
                        (*cols.values(), user["login_id"]))
    except ProfileStoreUnavailable as e:
        print(f"profiles: couldn't update {user.get('login_id')}: {e}", flush=True)


# ============================================================================ reads

def get_profile(login_id):
    with connect() as con, con.cursor() as cur:
        cur.execute(f"SELECT * FROM {TABLE} WHERE login_id=%s", (login_id,))
        return _clean(cur.fetchone())


def all_profiles():
    with connect() as con, con.cursor() as cur:
        cur.execute(f"SELECT * FROM {TABLE} WHERE active=1 ORDER BY full_name, login_id")
        return [_clean(r) for r in cur.fetchall()]


# ============================================================================ routes

router = APIRouter(prefix="/api/profiles", tags=["profiles"])


def _read(fn, *args):
    try:
        return fn(*args)
    except ProfileStoreUnavailable as e:
        print(f"profiles: {e}", flush=True)
        raise HTTPException(503, "Investigator profiles can't be read right now. They work on the university server.")


@router.get("/me")
def my_profile(user=Depends(current_user)):
    if user["role"] != "pi":
        raise HTTPException(404, "Only investigators have a profile")
    ensure_profile(user)
    return _read(get_profile, user["login_id"])


@router.get("")
def list_profiles(user=Depends(current_user)):
    if user["role"] != "sps":
        raise HTTPException(403, "Only SPS staff can see every profile")
    return _read(all_profiles)


@router.get("/{login_id}")
def one_profile(login_id: str, user=Depends(current_user)):
    if user["role"] != "sps" and user.get("login_id") != login_id.lower():
        raise HTTPException(403, "You can only see your own profile")
    profile = _read(get_profile, login_id.lower())
    if not profile:
        raise HTTPException(404, "No profile for that user")
    return profile
