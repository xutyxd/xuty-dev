"""Put the restored files of Forgejo in place. Nothing is deleted: what was there is moved to a folder next to
them, .before-restore-<date>, to be removed by hand once everything works.

With "check" it only makes sure that Forgejo is stopped: the job does it before restoring anything.
"""

import os
import pathlib
import shutil
import sqlite3
import sys
import time

if os.environ["WHAT"] not in ("all", "forgejo"):
    print("forgejo: skipped")
    sys.exit()

DATA = pathlib.Path("/target/forgejo")
FILES = pathlib.Path("/restore/source/forgejo")
DATABASE = pathlib.Path("/restore/staging/forgejo/forgejo.db")

# Leaving the WAL mode needs exclusive access: it fails if Forgejo has the database open
live = DATA / "forgejo.db"
if live.exists():
    try:
        db = sqlite3.connect(live, timeout=3)
        mode = db.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
        db.close()
    except sqlite3.OperationalError as err:
        sys.exit(f"ERROR: Forgejo is running ({err}). Stop it first.")
    if mode != "delete":
        sys.exit("ERROR: Forgejo is running. Stop it first.")

if sys.argv[1:] == ["check"]:
    print("forgejo: stopped, it can be restored")
    sys.exit()

if not DATABASE.is_file() or not FILES.is_dir():
    sys.exit("ERROR: the snapshot has no copy of Forgejo")

aside = DATA / time.strftime(".before-restore-%Y%m%d-%H%M%S")
aside.mkdir()
for entry in list(DATA.iterdir()):
    if not entry.name.startswith(".before-restore-") and entry.name != "lost+found":
        entry.rename(aside / entry.name)
for entry in FILES.iterdir():
    if entry.is_dir() and not entry.is_symlink():
        shutil.copytree(entry, DATA / entry.name, symlinks=True)
    else:
        shutil.copy2(entry, DATA / entry.name, follow_symlinks=False)
shutil.copy2(DATABASE, live)
print(f"forgejo: restored. The previous files are in {aside.name}")
