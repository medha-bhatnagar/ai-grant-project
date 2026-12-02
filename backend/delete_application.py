"""Delete one test application and everything attached to it. For cleaning up demo data only.

    python -m backend.delete_application SAMPLE-102          # shows what would be deleted
    python -m backend.delete_application SAMPLE-102 --yes    # deletes it

Only applications made from the Applications tab (SAMPLE-101 and up) can be deleted, so the seeded demo
applications stay. Removes its rows from every table, its uploaded files, and its team list in the grants
database (only the test copy's own database: the Judge's write guard refuses team databases).
In the app, the owner does the same with Archive, then "Delete for good" (see backend/team.py).
"""
import os
import re
import subprocess
import sys
from pathlib import Path

from . import config, db

FIRST_DELETABLE = 101


def plan(con, application_id):
    """(table, sql, params) in a safe order: children before parents."""
    docs = "SELECT id FROM documents WHERE application_id=?"
    forms = "SELECT id FROM form_assignments WHERE application_id=?"
    a = (application_id,)
    return [
        ("form_answers", f"DELETE FROM form_answers WHERE assignment_id IN ({forms})", a),
        ("form_assignments", "DELETE FROM form_assignments WHERE application_id=?", a),
        ("form_templates", "DELETE FROM form_templates WHERE application_id=?", a),
        ("requirement_items", "DELETE FROM requirement_items WHERE application_id=?", a),
        ("application_dates", "DELETE FROM application_dates WHERE application_id=?", a),
        ("agent_runs", "DELETE FROM agent_runs WHERE application_id=?", a),
        ("comments", f"DELETE FROM comments WHERE document_id IN ({docs})", a),
        ("document_collaborators", f"DELETE FROM document_collaborators WHERE document_id IN ({docs})", a),
        ("tasks", "DELETE FROM tasks WHERE application_id=?", a),
        ("activity_logs", "DELETE FROM activity_logs WHERE application_id=?", a),
        ("chat_messages", "DELETE FROM chat_messages WHERE application_id=?", a),
        ("guest_invitations", "DELETE FROM guest_invitations WHERE application_id=?", a),
        ("sessions", "DELETE FROM sessions WHERE application_id=?", a),
        ("document_versions", f"DELETE FROM document_versions WHERE document_id IN ({docs})", a),
        ("documents", "DELETE FROM documents WHERE application_id=?", a),
        ("application_archive", "DELETE FROM application_archive WHERE application_id=?", a),
        ("applications", "DELETE FROM applications WHERE id=?", a),
    ]


def count_sql(sql):
    return re.sub(r"^DELETE FROM (\w+)", r"SELECT COUNT(*) FROM \1", sql)


def remove_team_list(application_id):
    """The application's team rows and request in the grants database, through the Judge's write guard."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "judge"))
    import judge
    try:
        target = judge.write_db()
    except PermissionError as e:
        return f"grants database: skipped ({e})"
    script = r"""
const d = db.getSiblingDB(process.env.JUDGE_DB); const id = process.env.APP_ID;
print(JSON.stringify({team: d.team.deleteMany({request_id: id}).deletedCount,
                      requests: d.requests.deleteMany({request_id: id}).deletedCount}));
"""
    try:
        out = subprocess.run([judge.MONGOSH, judge.setting("mongo_url"), "--quiet", "--norc", "--eval", script],
                             capture_output=True, text=True, timeout=30,
                             env={**os.environ, "JUDGE_DB": target, "APP_ID": application_id})
    except Exception as e:   # no MongoDB here (e.g. a laptop)
        return f"grants database: not reachable ({e})"
    return f"grants database '{target}': {out.stdout.strip() or out.stderr.strip()[-200:]}"


def main(argv):
    if not argv or argv[0].startswith("-"):
        print(__doc__)
        return 2
    application_id, really = argv[0], "--yes" in argv
    m = re.fullmatch(r"SAMPLE-(\d+)", application_id)
    if not m or int(m.group(1)) < FIRST_DELETABLE:
        print(f"Refusing: only applications SAMPLE-{FIRST_DELETABLE} and up (made from the Applications tab) can be deleted.")
        return 1
    with db.db() as con:
        app = con.execute("SELECT id, title FROM applications WHERE id=?", (application_id,)).fetchone()
        if not app:
            print(f"No application {application_id}.")
            return 1
        print(f"{application_id}: {app['title']}")
        for table, sql, params in plan(con, application_id):
            n = con.execute(count_sql(sql), params).fetchone()[0]
            if n:
                print(f"  {table}: {n} row(s)")
        if not really:
            print("Nothing deleted. Run again with --yes to delete all of the above.")
            return 0
    print(f"Deleted {application_id}.")
    print(delete_everything(application_id))
    return 0


def delete_everything(application_id):
    """Delete the application, its rows in every table, its uploaded files and its grants-database team list.
    Used by this command and by the app's "Delete for good" (archived applications only). Returns a note
    on the grants database."""
    with db.db() as con:
        files = [r["storage_key"] for r in con.execute(
            "SELECT storage_key FROM document_versions WHERE document_id IN "
            "(SELECT id FROM documents WHERE application_id=?)", (application_id,))]
        for _table, sql, params in plan(con, application_id):
            con.execute(sql, params)
    for key in files:
        path = Path(config.STORAGE_DIR) / key
        if path.is_file():
            path.unlink()
    return remove_team_list(application_id)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
