"""Consistent copy of the SQLite database of Forgejo while it is running, with the online backup API.

Copying the file would not do: the last changes live in forgejo.db-wal. The source is mounted read-only.
"""

import os
import pathlib
import sqlite3
import sys

SOURCE = pathlib.Path("/source/forgejo/forgejo.db")
TARGET = pathlib.Path("/staging/forgejo/forgejo.db")

os.umask(0o027)
TARGET.parent.mkdir(parents=True, exist_ok=True)
# Without a -wal file Forgejo is stopped and nobody writes. SQLite would try to create that file, which a
# read-only mount does not allow: "immutable" tells it not to.
running = SOURCE.with_name(SOURCE.name + "-wal").exists()
source = sqlite3.connect(f"file:{SOURCE}?mode=ro{'' if running else '&immutable=1'}", uri=True, timeout=60)
target = sqlite3.connect(TARGET)
source.backup(target)
source.close()
target.execute("PRAGMA journal_mode=DELETE")
result = target.execute("PRAGMA quick_check").fetchone()[0]
repositories = target.execute("SELECT count(*) FROM repository").fetchone()[0]
target.close()
if result != "ok":
    sys.exit(f"ERROR: the copy is damaged: {result}")
print(f"forgejo.db: {TARGET.stat().st_size} bytes, {repositories} repositories")
