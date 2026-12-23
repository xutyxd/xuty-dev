"""Check a restored copy of Forgejo: the database is sound and every repository it lists is there."""

import pathlib
import sqlite3
import subprocess
import sys

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "/restore")
REPOSITORIES = ROOT / "source/forgejo/git/gitea-repositories"

db = sqlite3.connect(f"file:{ROOT / 'staging/forgejo/forgejo.db'}?mode=ro", uri=True)
result = db.execute("PRAGMA integrity_check").fetchone()[0]
if result != "ok":
    sys.exit(f"ERROR: forgejo.db is damaged: {result}")
rows = db.execute("SELECT lower(owner_name), lower_name FROM repository").fetchall()
if not rows:
    sys.exit("ERROR: forgejo.db has no repositories")
if not (ROOT / "source/forgejo/gitea/conf/app.ini").stat().st_size:
    sys.exit("ERROR: app.ini (the keys that encrypt part of the database) is empty")

missing = [f"{owner}/{name}" for owner, name in rows if not (REPOSITORIES / owner / f"{name}.git" / "HEAD").is_file()]
if missing:
    sys.exit(f"ERROR: repositories in the database without files: {missing}")
print(f"forgejo.db: ok, {len(rows)} repositories, all of them with files")
