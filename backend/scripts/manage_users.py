"""Controlled provisioning of TRANSITIQ accounts (run on the server, never exposed over HTTP).

    python backend/scripts/manage_users.py create-admin --email ops@example.org --name "Ops Lead"
    python backend/scripts/manage_users.py create-operator --email driver.desk@example.org --name "Desk"
    python backend/scripts/manage_users.py grant --email someone@example.org --role operator
    python backend/scripts/manage_users.py revoke --email someone@example.org --role admin
    python backend/scripts/manage_users.py reset-mfa --email ops@example.org
    python backend/scripts/manage_users.py list
The password is prompted for (never passed on the command line). Admins enrol TOTP MFA at first sign-in.
"""
import argparse
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import security  # noqa: E402
from app.database.db import get_conn, init_db, iso, one, rows  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["create-admin", "create-operator", "grant", "revoke", "reset-mfa", "list"])
    ap.add_argument("--email")
    ap.add_argument("--name", default="")
    ap.add_argument("--role", choices=security.ROLES)
    a = ap.parse_args()
    init_db()
    if a.command == "list":
        with get_conn() as conn:
            for u in rows(conn, "SELECT u.id, u.email, u.provider, u.mfa_enabled, GROUP_CONCAT(r.role) roles FROM users u "
                                "LEFT JOIN user_roles r ON r.user_id=u.id GROUP BY u.id"):
                print(u)
        return 0
    if not a.email:
        ap.error("--email is required")
    if a.command.startswith("create"):
        pw = getpass.getpass("Password (12+ chars recommended): ")
        if pw != getpass.getpass("Repeat password: "):
            print("Passwords do not match", file=sys.stderr)
            return 1
        roles = ("passenger", "operator", "admin") if a.command == "create-admin" else ("passenger", "operator")
        try:
            uid = security.create_local_user(a.email, a.name or a.email.split("@")[0], pw, roles=roles,
                                             granted_by="provisioning-script", email_verified=True)
        except ValueError as exc:
            print(f"Could not create user: {exc}", file=sys.stderr)
            return 1
        print(f"Created user {uid} with roles {roles}")
        return 0
    with get_conn() as conn:
        u = one(conn, "SELECT id FROM users WHERE email=?", (a.email,))
        if not u:
            print("No such user", file=sys.stderr)
            return 1
        if a.command == "grant":
            conn.execute("INSERT OR IGNORE INTO user_roles VALUES (?,?,?,?)", (u["id"], a.role, "provisioning-script", iso()))
        elif a.command == "revoke":
            conn.execute("DELETE FROM user_roles WHERE user_id=? AND role=?", (u["id"], a.role))
        elif a.command == "reset-mfa":
            conn.execute("UPDATE users SET totp_secret=NULL, mfa_enabled=0, totp_last_step=0 WHERE id=?", (u["id"],))
        conn.execute("UPDATE sessions SET revoked=1 WHERE user_id=?", (u["id"],))
        conn.execute("INSERT INTO audit_logs (at, action, target, detail_json, outcome) VALUES (?,?,?,?, 'success')",
                     (iso(), f"cli.{a.command}", a.email, f'{{"role": "{a.role}"}}'))
    print("Done; the user's sessions were signed out.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
