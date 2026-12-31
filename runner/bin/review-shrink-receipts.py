#!/usr/bin/env python3
"""Drop the receipts of page refreshes: one was kept for each PR on each page
at each sweep, millions of them, until state.db replaced them. Those of
reports, comments, notes, deprecations and board rows stay as they are; one
lost could be sent again.

Without --apply it only counts. With it, receipt files still outside the
ledger are moved in, the ledger is copied to retired/, and its table is
replaced in one transaction, after checking that every delivery an accepted
review or a queued entry names reads exactly as before. Rerun it if it is
interrupted. Nothing else may be running: it says what is.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time

from review_lock import acquire
from review_pages import listing
from review_store import Store, fsync_dir, read

TABLE = "(id TEXT PRIMARY KEY, body TEXT NOT NULL, written REAL NOT NULL DEFAULT 0)"


def page_record(body):
    """Whether a receipt is certainly of a page that lists PRs."""
    try:
        record = json.loads(body)
        kind, target = record["kind"], record["target"]
        # a report is published too: any address that may be one is kept
        return kind in ("projection", "annotation") or (
            kind == "publish" and target.startswith("page:") and target.endswith("/devcall_pr_reviews.html"))
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def named(store):
    """The deliveries of every accepted review, and what queued entries wait on."""
    ids, level = set(), [store.root / "results"]
    for _ in ("owner", "repository", "number"):
        level = [Path(e.path) for directory in level for e in os.scandir(directory) if e.is_dir()]
    for pr in level:
        try:
            generations = list(os.scandir(pr / "generations"))
        except FileNotFoundError:
            continue                    # claimed, never accepted
        for generation in generations:
            if generation.name.isdigit():
                ids.update(i["id"] for i in read(Path(generation.path) / "bundle.json")["intents"] if not listing(i))
    for path in named_json(store.root / "outbox"):
        entry = read(path)
        ids.update([entry["id"], *entry.get("dependencies", [])])
    return ids


def named_json(directory):
    """Its records. Unlike glob, one that cannot be listed is an error."""
    return [Path(e.path) for e in os.scandir(directory) if e.name.endswith(".json")]


def check(store, files):
    """Stop unless moving each file into the ledger leaves what is read as it
    is: the file is what counts, and a row already there would win."""
    for f in files:
        record, row = read(f), store.query("SELECT body, written FROM receipt WHERE id = ?", (f.stem,))
        if not isinstance(record, dict) or record.get("id") != f.stem:
            raise SystemExit("receipt %s is damaged: nothing changed" % f.stem)
        if row and (json.loads(row[0]), row[1]) != (record, f.stat().st_mtime):
            raise SystemExit("receipt %s differs from its ledger row: nothing changed" % f.stem)


def hold(root):
    """Keep out the collector, the drain and every controller."""
    held = []
    (root / "gc").mkdir(exist_ok=True)
    for name in ("gc/collector.lock", "drain.lock"):
        stream = open(root / name, "a")
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit(name + " is held: stop its owner first")
        held.append(stream)
    for key in ("maintenance", "pause"):
        lock = acquire(root / "locks", key, time.monotonic() + 5)
        if lock is None:
            raise SystemExit("a run is live (%s): stop it first" % key)
        held.append(lock)
    return held


def back_up(db, path, retired):
    """A whole copy of the ledger. The caller's transaction keeps writers out."""
    retired.mkdir(exist_ok=True)
    for old in retired.glob("receipts.db.*.part"):
        old.unlink()
    if shutil.disk_usage(retired).free < path.stat().st_size + 2 * 10**9:
        raise SystemExit("not enough free space to copy the ledger")
    copy = retired / time.strftime("receipts.db.%Y%m%d-%H%M%S")
    temp = copy.with_name(copy.name + ".part")
    # by another process: closing the file in this one would drop SQLite's locks
    subprocess.run(["cp", "--", str(path), str(temp)], check=True)
    with open(temp, "rb") as stream:
        os.fsync(stream.fileno())
    count = "SELECT COUNT(*) FROM receipt"
    other = sqlite3.connect("file:%s?mode=ro&immutable=1" % temp, uri=True)
    same = other.execute(count).fetchone() == db.execute(count).fetchone()
    other.close()
    if not same:
        raise SystemExit("the copy of the ledger differs: nothing changed")
    os.replace(temp, copy)
    fsync_dir(retired)
    return copy


def checkpoint(db):
    """Empty the write-ahead log; a reader can hold it up for a moment."""
    deadline = time.monotonic() + 120
    while db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
        if time.monotonic() > deadline:
            raise SystemExit("a reader keeps the ledger's log busy: run this again")
        time.sleep(0.2)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--data", required=True)
    p.add_argument("--apply", action="store_true")
    a = p.parse_args()
    store = Store(a.data)
    root, path = store.root, Path(a.data) / "receipts.db"
    if not path.exists():
        raise SystemExit("no receipts.db")
    for needed in ("state.db", "landing/.migrated"):
        if not (root / needed).exists():
            raise SystemExit("%s is missing: page receipts may still be needed" % needed)
    held = hold(root) if a.apply else []
    needed = named(store)
    def look(ident):
        return store.has_receipt(ident), store.receipt_of(ident), store.receipt_time(ident)
    before = {i: look(i) for i in needed} if a.apply else {}
    files = named_json(root / "receipts")
    if a.apply:
        check(store, files)
        store.compact_receipts(float("inf"), limit=len(files) + 1)
        db = store.ledger()
        db.isolation_level = None
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA secure_delete=OFF")      # or the drop rewrites every page of it
        checkpoint(db)
        db.execute("BEGIN IMMEDIATE")
        db.execute("DROP TABLE IF EXISTS kept")
        db.execute("CREATE TABLE kept " + TABLE)
    else:
        db = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        print("receipt files not in the ledger: %d, of which pages %d" % (
            len(files), sum(page_record(f.read_bytes()) and f.stem not in needed for f in files)))
    kept = dropped = 0
    for row in db.execute("SELECT id, body, written FROM receipt"):
        if row[0] not in needed and page_record(row[1]):
            dropped += 1
            continue
        kept += 1
        if a.apply:
            db.execute("INSERT INTO kept VALUES(?, ?, ?)", row)
    print("ledger: keep %d, drop %d; accepted reviews and the outbox name %d" % (kept, dropped, len(needed)))
    if not a.apply:
        return
    if dropped:
        print("copied to", back_up(db, path, root / "retired"))
        db.execute("DROP TABLE receipt")
        db.execute("ALTER TABLE kept RENAME TO receipt")
        changed = [i for i, was in before.items() if look(i) != was]
        if changed or db.execute("SELECT COUNT(*) FROM receipt").fetchone()[0] != kept:
            db.execute("ROLLBACK")
            raise SystemExit("%d receipts would change, such as %s: nothing dropped" % (len(changed), changed[:3]))
        store.crash("receipts_before_commit")
        db.execute("COMMIT")
        store.crash("receipts_committed")
    else:
        db.execute("ROLLBACK")
    # also after a run interrupted between the two
    db.execute("VACUUM")
    checkpoint(db)
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise SystemExit("the ledger is damaged. The last copy in retired/ lacks every receipt written since it was made")
    print("ledger now %.1f MB" % (path.stat().st_size / 1e6))
    for lock in held:
        lock.close()


if __name__ == "__main__":
    main()
