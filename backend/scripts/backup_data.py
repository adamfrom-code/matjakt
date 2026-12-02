# -*- coding: utf-8 -*-
"""Säkerhetskopierar Matjakts databaser - persistens är inte backup.

The Render disk survives deploys; it does not survive "the disk broke" or
"a migration ate the users table". This script copies every database in
DATA_DIR into DATA_DIR/backups/<UTC-timestamp>/ using sqlite's own backup
API (safe against concurrent writers - a plain file copy of a live WAL
database can produce a corrupt copy), then prunes to the newest KEEP sets.

    python backend/scripts/backup_data.py            # ta en backup
    python backend/scripts/backup_data.py --list     # visa vad som finns
    python backend/scripts/backup_data.py --verify SENASTE  # integritetskolla

RECOVERY: stoppa servern, kopiera filerna från backups/<stämpel>/ till
DATA_DIR, starta servern. Ingenting mer - databaserna är självbärande.
On Render: run it in the service Shell; the backups live on the same disk,
so for real disaster-tolerance download the newest set now and then
(Shell -> tar czf /tmp/b.tgz /app/backend/data/backups && ... or via an
admin endpoint later). Secrets never enter these files - the databases hold
hashed passwords and hashed session tokens only.
"""

import argparse
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from services import backup  # noqa: E402

from services.environment import load_dotenv  # noqa: E402
from services.data_guard import guard_database_path  # noqa: E402

load_dotenv(ROOT / ".env")
DATA_DIR = Path(os.environ.get("MATJAKT_DATA_DIR") or ROOT / "backend" / "data")
guard_database_path(DATA_DIR, purpose="datakatalogen (backup)")
BACKUP_DIR = backup.backup_dir(DATA_DIR)


def list_backups():
    sets = backup.backup_sets(DATA_DIR)
    if not sets:
        print("Inga backuper ännu.")
        return
    for backup_set in sets:
        files = list(backup_set.glob("*.db"))
        size = sum(f.stat().st_size for f in files)
        print(f"  {backup_set.name}  {len(files)} databaser  {size/1e6:.1f} MB")


def verify(name: str) -> int:
    sets = backup.backup_sets(DATA_DIR)
    if not sets:
        print("Inga backuper att verifiera.")
        return 1
    target = sets[-1] if name == "SENASTE" else BACKUP_DIR / name
    bad = 0
    files = sorted(target.glob("*.db")) if target in sets else []
    if not files:
        print("Backupset saknas eller innehåller inga databaser.")
        return 1
    for db_path in files:
        connection = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            status = connection.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            connection.close()
        print(f"  {db_path.name:<16} {status}")
        if status != "ok":
            bad += 1
    return 1 if bad else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--verify", metavar="STÄMPEL")
    args = parser.parse_args()
    if args.list:
        list_backups()
        return 0
    if args.verify:
        return verify(args.verify)
    result = backup.take_backup(DATA_DIR)
    if not result["copied"] or result["failed"]:
        print("Inget komplett backupset skapades.", file=sys.stderr)
        return 1
    print(f"Backup klar: {len(result['copied'])} databaser i backups/{result['stamp']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
