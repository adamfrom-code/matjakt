# -*- coding: utf-8 -*-
"""Automatiska säkerhetskopior - persistens är inte backup.

The Render disk survives deploys; it does not survive "the disk broke" or
"a migration ate the users table". Every night this copies each database in
the data directory into backups/<UTC-stamp>/ with sqlite's own backup API
(safe against concurrent writers - a plain file copy of a live WAL database
can produce a corrupt copy), integrity-checks the copies, and prunes to the
newest KEEP sets.

HONEST LIMIT: the backups live on the SAME disk as the data. They protect
against application bugs and bad migrations - not against losing the disk.
Off-site copies need storage credentials the server does not have; until
then, download a set now and then from the Render shell:

    tar czf /tmp/matjakt-backup.tgz /app/backend/data/backups

RESTORE: stoppa tjänsten (Render: Manual Deploy -> Suspend eller skala till
0), kopiera filerna från backups/<stämpel>/ till datakatalogen (skriv över),
starta tjänsten. Databaserna är självbärande - ingenting mer behövs.
Lokalt: samma sak mot backend/data/.

INNEHÅLLET, ÄRLIGT (B10). Inga CREDENTIALS finns i filerna: lösenord och
sessionstoken ligger som hashar, och API-nycklar, Stripe-hemligheter och
admin-token finns över huvud taget inte i någon databas. Men PERSONUPPGIFTER
finns det gott om - varje kontos e-postadress, hela det synkade
apptillståndet, hushållens listor och skafferier och all fritextfeedback.
Docstringen påstod tidigare bara det första och lät läsa som om ett set var
ofarligt att skicka runt. Det är det inte: ett backupset ska behandlas som
kontodatabasen, för det ÄR kontodatabasen. Nedladdningen (B5) krypteras
därför med en publik nyckel innan den lämnar processen.
"""

from contextlib import closing
import logging
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from .data_guard import guard_database_path

logger = logging.getLogger("matjakt.backup")

KEEP = 7
# Ett dygn mellan seten; kontrollen var timme kostar en stat().
INTERVAL_SECONDS = 24 * 3600
CHECK_EVERY_SECONDS = 3600


def backup_dir(data_dir: Path) -> Path:
    return Path(data_dir) / "backups"


def backup_sets(data_dir: Path) -> list[Path]:
    """Kataloger skapade av backupjobbet, inklusive äldre sekundstämplar."""
    root = backup_dir(data_dir)
    if not root.exists():
        return []
    return sorted(entry for entry in root.iterdir()
                  if re.fullmatch(r"[0-9]{8}T[0-9]{6}Z(?:-[0-9]{6})?", entry.name)
                  and not entry.is_symlink() and entry.is_dir())


def newest_set(data_dir: Path) -> Path | None:
    sets = backup_sets(data_dir)
    return sets[-1] if sets else None


def newest_age_seconds(data_dir: Path) -> float | None:
    newest = newest_set(data_dir)
    if newest is None:
        return None
    try:
        stamp = datetime.strptime(newest.name.split("-", 1)[0], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return (datetime.now(timezone.utc) - stamp).total_seconds()


# D10. NÄR EN BACKUP ÄR FÖR GAMMAL FÖR ATT KALLAS BACKUP.
# Cykeln tar ett set per dygn och kollar varje timme. 36 timmar ger alltså
# en hel missad natt plus tolv timmars marginal innan det larmar - tillräckligt
# för att en långsam cykel eller en deploy mitt i inte ska ge falsklarm, och
# kort nog att "backupen har varit död i en vecka" inte kan hända tyst.
MAX_AGE_SECONDS = 36 * 3600


def health(data_dir: Path) -> dict:
    """Backupens tillstånd, för /api/health och för larmen.

    D10: `newest_age_seconds` fanns men anropades bara av backuptråden
    SJÄLV. En backup ingen tittar på är ett antagande, inte ett skydd, och
    den dag den behövs är exakt fel dag att upptäcka att den slutade tas för
    tre veckor sedan.

    Formen är avsiktligt fattig på detaljer: ålder, antal set och en
    slutsats. Sökvägar och filstorlekar är spaningsdata och stannar bakom
    admin-token (jämför storage_info i api_server.py)."""
    data_dir = Path(data_dir)
    try:
        sets = backup_sets(data_dir)
    except OSError:
        sets = []
    ålder = newest_age_seconds(data_dir)
    if ålder is None:
        return {"sets": len(sets), "newestAgeHours": None, "ok": False,
                "reason": ("ingen säkerhetskopia finns" if not sets else
                           "den senaste kopians stämpel går inte att läsa")}
    for_gammal = ålder > MAX_AGE_SECONDS
    return {
        "sets": len(sets),
        "newestAgeHours": round(ålder / 3600, 1),
        "ok": not for_gammal,
        "reason": (f"senaste säkerhetskopian är {round(ålder / 3600, 1)} timmar gammal "
                   f"(gränsen är {MAX_AGE_SECONDS // 3600})" if for_gammal else None),
    }


def take_backup(data_dir: Path) -> dict:
    """One complete, verified, pruned backup set. Returns a small report."""
    data_dir = Path(data_dir)
    guard_database_path(data_dir, purpose="datakatalogen (backup)")
    root = backup_dir(data_dir)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-%f")
    sources = sorted(data_dir.glob("*.db"))
    if not sources:
        return {"stamp": stamp, "copied": [], "failed": []}
    root.mkdir(parents=True, exist_ok=True)
    copied, failed = [], []
    # Utanför backups/ tills varje fil är verifierad. Hälsa och nedladdning
    # kan då fortsätta läsa förra setet under hela kopieringen.
    with tempfile.TemporaryDirectory(dir=data_dir, prefix=".backup-") as tmp:
        stage = Path(tmp) / "set"
        stage.mkdir()
        for db_path in sources:
            try:
                source_uri = db_path.resolve().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(source_uri, uri=True)) as source, closing(
                    sqlite3.connect(stage / db_path.name)
                ) as destination:
                    source.backup(destination)
                    if destination.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                        raise sqlite3.DatabaseError("integritetskontrollen misslyckades")
                copied.append(db_path.name)
            except sqlite3.Error:
                failed.append(db_path.name)
                logger.exception("Kunde inte säkerhetskopiera %s", db_path.name)
        if failed or not copied:
            return {"stamp": stamp, "copied": [], "failed": failed}
        stage.rename(root / stamp)

    sets = backup_sets(data_dir)
    for stale in sets[:-KEEP]:
        shutil.rmtree(stale, ignore_errors=True)

    logger.info("Backup klar: %d databaser i backups/%s%s", len(copied), stamp,
                f" ({len(failed)} MISSLYCKADES)" if failed else "")
    return {"stamp": stamp, "copied": copied, "failed": failed}


def start_nightly(data_dir: Path) -> threading.Thread:
    """Daemon-tråd: ett verifierat backupset per dygn, första direkt om det
    saknas eller är gammalt. En krasch i en cykel dödar inte tråden."""
    guard_database_path(data_dir, purpose="datakatalogen (backup)")

    def run():
        while True:
            try:
                age = newest_age_seconds(data_dir)
                if age is None or age >= INTERVAL_SECONDS:
                    take_backup(data_dir)
            except Exception:
                logger.exception("Backupcykeln misslyckades - försöker igen om en timme")
            time.sleep(CHECK_EVERY_SECONDS)

    thread = threading.Thread(target=run, name="matjakt-backup", daemon=True)
    thread.start()
    return thread
