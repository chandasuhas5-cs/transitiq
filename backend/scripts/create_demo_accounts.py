"""Create local demo accounts for development only and write their credentials to .demo-accounts (gitignored)."""
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.core import security  # noqa: E402
from app.database.db import init_db  # noqa: E402

OUT = Path(__file__).resolve().parents[2] / ".demo-accounts"
init_db()
lines = []
for email, name, roles in [("rider@transitiq.test", "Demo Rider", ("passenger",)),
                           ("operator@transitiq.test", "Demo Operator", ("passenger", "operator")),
                           ("admin@transitiq.test", "Demo Admin", ("passenger", "operator", "admin"))]:
    pw = "Tiq-" + secrets.token_urlsafe(12)
    try:
        security.create_local_user(email, name, pw, roles=roles, granted_by="demo-script", email_verified=True)
    except ValueError:
        print(f"{email} already exists, skipped"); continue
    lines.append(f"{email}\t{pw}\t{','.join(roles)}")
OUT.write_text("# DEV ONLY demo accounts (admin enrols TOTP at first sign-in)\n" + "\n".join(lines) + "\n")
OUT.chmod(0o600)
print(f"Wrote {len(lines)} account(s) to {OUT.name}")
