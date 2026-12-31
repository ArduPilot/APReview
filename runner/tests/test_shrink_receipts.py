#!/usr/bin/env python3
"""Dropping the receipts of page refreshes, and no others."""
import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import time
import unittest

from review_fixtures import BIN, PR, complete_claim, workspace
from review_lock import acquire, try_lock
from review_store import Store, StubAdapter, atomic, delivery_id, read

SCRIPT = str(BIN / "review-shrink-receipts.py")
REPORT = "page:end/DevCallReviews/PRReviews/owner/repo/1/1.html"
LISTING = "page:end/DevCallReviews/AIReview/devcall_pr_reviews.html"


class Shrink(unittest.TestCase):
    def setUp(self):
        self.root = workspace(self)
        self.store = Store(self.root)
        self.store.pages.owed()
        atomic(self.root / "landing" / ".migrated", dict(at=1))
        report = delivery_id(PR, 1, "publish", REPORT)
        with try_lock(self.store.locks, PR) as lock:
            claim = complete_claim(self.store, lock)
            self.store.accept(lock, PR, claim, [
                dict(kind="publish", target=REPORT, retained=True),
                dict(kind="comment", target=PR, dependencies=[report])])
        self.store.drain(StubAdapter(self.root))
        self.needed = [report, delivery_id(PR, 1, "comment", PR)]
        self.assertTrue(all(map(self.store.has_receipt, self.needed)))
        self.add("held-note", "note", PR)
        self.add("old-report", "publish", "page:end/DevCallReviews/PRReviews/owner/repo/9/1.html")
        self.others = ["held-note", "old-report"]
        self.pages = ["page-%d" % n for n in range(1530)]
        with self.store.ledger() as db:
            db.execute("INSERT INTO receipt VALUES('odd', '{', 5)")
            for n, ident in enumerate(self.pages[:1500]):
                db.execute("INSERT INTO receipt VALUES(?, ?, 5)", (ident, json.dumps(self.record(ident, *self.page(n)))))
        for n, ident in enumerate(self.pages[1500:]):
            self.add(ident, *self.page(n))
        # some in the ledger, some still files
        for ident in self.needed[:1] + self.others[:1]:
            os.utime(self.root / "receipts" / (ident + ".json"), (1000, 1000))
        self.store.compact_receipts(2000)
        self.before = self.look(self.store)

    @staticmethod
    def page(n):
        kind = ("projection", "publish", "annotation")[n % 3]
        return kind, LISTING if n % 5 or kind == "publish" else REPORT

    @staticmethod
    def record(ident, kind, target):
        return dict(id=ident, pr=PR, generation=1, kind=kind, target=target, state="published", filler="x" * 300)

    def add(self, ident, kind, target):
        atomic(self.root / "receipts" / (ident + ".json"), self.record(ident, kind, target))

    def look(self, store):
        return {i: (store.receipt_of(i), store.receipt_time(i)) for i in self.needed + self.others}

    def run_script(self, *args, code=0):
        child = subprocess.run([sys.executable, SCRIPT, "--data", str(self.root), *args], capture_output=True, text=True)
        self.assertEqual(child.returncode, code, child.stderr)
        return child.stdout + child.stderr

    def driven(self, changes, *args):
        """Run it with the store's code changed first."""
        code = ("import os, runpy, sys, review_store\nS = review_store.Store\n%s\n"
                "sys.argv = ['x', '--data', %r, '--apply']\nrunpy.run_path(%r, run_name='__main__')\n"
                % (changes, str(self.root), SCRIPT))
        return subprocess.run([sys.executable, "-c", code], cwd=BIN, capture_output=True, text=True)

    def everything(self, path=None):
        db = sqlite3.connect("file:%s?%s" % (path or self.root / "receipts.db", "immutable=1" if path else "mode=ro"), uri=True)
        try:
            return db.execute("SELECT * FROM receipt ORDER BY id").fetchall()
        finally:
            db.close()

    def rows(self, path=None):
        # immutable: reading the copy leaves no files beside it
        db = sqlite3.connect("file:%s?mode=ro%s" % (path or self.root / "receipts.db", "&immutable=1" if path else ""), uri=True)
        try:
            return {r[0] for r in db.execute("SELECT id FROM receipt")}
        finally:
            db.close()

    def copies(self):
        return list((self.root / "retired").glob("receipts.db.*")) if (self.root / "retired").exists() else []

    def test_only_page_receipts_go_and_a_whole_copy_is_kept(self):
        self.store.ledger().execute("PRAGMA wal_checkpoint(TRUNCATE)")
        size = (self.root / "receipts.db").stat().st_size
        self.assertEqual(self.look(self.store), self.before)        # an idle reader, as the dashboard keeps
        self.assertIn("ledger now", self.run_script("--apply"))
        self.assertEqual(self.rows(), {*self.needed, *self.others, "odd"})
        self.assertEqual(self.look(self.store), self.before)
        self.assertEqual(self.look(Store(self.root)), self.before)
        self.assertLess((self.root / "receipts.db").stat().st_size, size / 5)
        copy, = self.copies()
        self.assertEqual(self.rows(copy), {*self.needed, *self.others, "odd", *self.pages})
        left = self.everything()
        self.assertEqual([r for r in self.everything(copy) if r[0] not in self.pages], left)
        self.assertIn("drop 0", self.run_script("--apply"))
        self.assertEqual(self.copies(), [copy])
        # the ledger is as good as before: it takes new receipts, and nothing is sent again
        self.add("later", "note", PR)
        self.store.compact_receipts(time.time() + 60)
        self.assertIn("later", self.rows())
        with try_lock(self.store.locks, PR) as lock:
            self.store.rebuild(lock, PR)
        self.assertEqual(list((self.root / "outbox").glob("*.json")), [])

    def test_counting_changes_nothing(self):
        before = self.rows()
        self.assertIn("keep 3, drop 1500", self.run_script())
        self.assertEqual((self.rows(), self.copies()), (before, []))

    def test_one_a_review_or_a_queued_entry_names_is_kept_whatever_it_is(self):
        entry = dict(id="waiting", pr=PR, generation=1, kind="comment", target=PR, state="owed", dependencies=["page-1"],
                     failures=0, next_attempt=0, created=1)
        atomic(self.root / "outbox" / "waiting.json", entry)
        self.run_script("--apply")
        self.assertIn("page-1", self.rows())
        self.assertNotIn("page-2", self.rows())

    def test_stopped_at_any_point_it_loses_nothing_and_can_be_rerun(self):
        for point in ("receipts_before_commit", "receipts_committed"):
            with self.subTest(point):
                self.add("page-again", "projection", LISTING)
                child = self.driven("def init(self, *a, _init=S.__init__, **k):\n"
                                    "    _init(self, *a, **k)\n"
                                    "    self.crash = lambda p: os._exit(9) if p == %r else None\n"
                                    "S.__init__ = init" % point)
                self.assertEqual(child.returncode, 9, child.stderr)
                self.assertEqual(self.look(Store(self.root)), self.before)
                self.assertEqual("page-again" in self.rows(), point == "receipts_before_commit")
                self.run_script("--apply")
                self.assertEqual(self.rows(), {*self.needed, *self.others, "odd"})
                self.assertEqual(self.look(Store(self.root)), self.before)

    def test_a_receipt_that_would_change_undoes_it_all(self):
        self.store.compact_receipts(time.time() + 60)
        before = self.everything()
        child = self.driven("def time(self, ident, _time=S.receipt_time):\n"
                            "    names = [r[0] for r in self.ledger().execute('SELECT name FROM sqlite_master')]\n"
                            "    after = self.ledger().in_transaction and 'kept' not in names\n"
                            "    return 1 if after else _time(self, ident)\n"
                            "S.receipt_time = time")
        self.assertIn("2 receipts would change", child.stderr)
        self.assertEqual(self.everything(), before)
        self.run_script("--apply")
        self.assertEqual(self.look(Store(self.root)), self.before)

    def test_a_file_that_does_not_match_the_ledger_stops_it_first(self):
        held, page = self.others[0], self.pages[0]
        rows = self.everything()
        def refused(ident, record, message, when=None):
            path = self.root / "receipts" / (ident + ".json")
            atomic(path, record)
            if when:
                os.utime(path, (when, when))
            files = {p.name: p.read_bytes() for p in path.parent.iterdir()}
            self.assertIn(message, self.run_script("--apply", code=1))
            self.assertEqual({p.name: p.read_bytes() for p in path.parent.iterdir()}, files)
            self.assertEqual((self.everything(), self.copies()), (rows, []))
            path.unlink()
        refused(held, dict(self.before[held][0], state="other"), "differs", 1000)
        refused(held, self.before[held][0], "differs", 2000)
        refused(page, dict(self.before[held][0], id=page), "differs", 5)
        refused("null", None, "damaged")
        # but the same receipt in both, as a compaction that died leaves it, is fine
        path = self.root / "receipts" / (held + ".json")
        atomic(path, self.before[held][0])
        os.utime(path, (1000, 1000))
        self.run_script("--apply")
        self.assertEqual(self.look(Store(self.root)), self.before)

    def test_it_refuses_beside_anything_that_could_use_a_receipt(self):
        (self.root / "gc").mkdir(exist_ok=True)
        before = self.rows()
        for name in ("gc/collector.lock", "drain.lock"):
            with open(self.root / name, "a") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                self.assertIn(name + " is held", self.run_script("--apply", code=1))
        for key in ("maintenance", "pause"):
            with acquire(self.root / "locks", key, time.monotonic() + 5, shared=True):
                self.assertIn("a run is live (%s)" % key, self.run_script("--apply", code=1))
        self.assertEqual((self.rows(), self.copies()), (before, []))

    def test_it_refuses_records_it_cannot_vouch_for(self):
        before = self.rows()
        outbox = self.root / "outbox"
        outbox.chmod(0)
        self.run_script("--apply", code=1)
        outbox.chmod(0o755)
        bundle = self.store.pr_dir(PR) / "generations/1/bundle.json"
        text = bundle.read_text()
        bundle.write_text("{")
        self.run_script("--apply", code=1)
        bundle.write_text(text)
        (self.root / "landing/.migrated").unlink()
        self.assertIn("may still be needed", self.run_script("--apply", code=1))
        self.assertEqual((self.rows(), self.copies()), (before, []))


if __name__ == "__main__":
    unittest.main()
