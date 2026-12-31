#!/usr/bin/env python3
"""The garbage collector removes only what nothing can still need."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))
from review_guardian import identity  # noqa: E402

OLD = time.time() - 10 * 86400


def write(path, data="x", age=OLD):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    os.utime(path, (age, age))


def age_tree(root, age=OLD):
    for dirpath, dirnames, filenames in os.walk(root):
        for name in filenames + dirnames:
            os.utime(os.path.join(dirpath, name), (age, age), follow_symlinks=False)
    os.utime(root, (age, age))


class GC(unittest.TestCase):
    def setUp(self):
        base = Path(os.environ.get("REVIEW_TEST_DIR", "/data/review")) / "supervisor-tests"
        base.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="gc-", dir=base))
        self.data, self.cache = self.root / "data", self.root / "cache"
        (self.root / "etc").mkdir()
        run = self.data / "runs" / "followup-1"
        write(run / "run.json", {"created": OLD})
        write(run / "summary.json", {"state": "complete", "heartbeat": OLD})
        for name in ("free", "claimed", "fresh", "worktree"):
            a = run / "attempts" / name
            for keep in ("job.json", "launch.json", "review.json", "payload.log"):
                write(a / keep, {})
            write(a / "status.json", {"state": "terminal"})
            write(a / "context.json", {})
            write(a / "cold-evidence" / "build" / "big.o")
        (run / "attempts" / "worktree" / "wt").mkdir()
        write(run / "attempts" / "stray.txt")
        age_tree(run)
        write(run / "attempts" / "fresh" / "cold-evidence" / "new.o", age=time.time())
        write(self.data / "results" / "o" / "r" / "1" / "claim.json",
              {"attempts": [str(run / "attempts" / "claimed")], "selected": {}})
        live = self.data / "runs" / "all-2"
        write(live / "run.json", {"created": time.time()})
        write(live / "summary.json", {"state": "running", "heartbeat": time.time()})
        write(live / "attempts" / "busy" / "cold-evidence" / "x.o")
        write(self.data / "receipts" / "r1.json", {})
        write(self.data / "pr34599" / "build" / "a.o")
        write(self.data / "uv-cache" / "blob")
        write(self.data / "pr-today" / "a.o", age=time.time())
        write(self.data / "fu_20260928_2037_EbmO" / "told.tsv")
        write(self.data / "tmp" / "old-scratch" / "f")
        write(self.cache / "venvs" / "stale" / "bin" / "python")
        write(self.cache / "venvs" / "used" / "bin" / "python", age=time.time())
        for p in (self.data / "pr34599", self.data / "uv-cache", self.data / "fu_20260928_2037_EbmO",
                  self.data / "tmp" / "old-scratch"):
            age_tree(p)
        age_tree(self.cache / "venvs" / "stale", time.time() - 20 * 86400)

    def gc(self, *args, ok=True):
        r = subprocess.run([sys.executable, str(BIN / "review-gc.py"), "--data", str(self.data),
                            "--cache", str(self.cache), "--root", str(self.root), *args],
                           capture_output=True, text=True)
        if not ok:
            return r
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads((self.data / "gc" / "last.json").read_text())

    def test_a_report_deletes_nothing(self):
        report = self.gc()
        self.assertFalse(report["applied"])
        self.assertIn("litter", report["removed"])
        self.assertTrue((self.data / "pr34599").exists())
        self.assertTrue((self.data / "runs/followup-1/attempts/free/cold-evidence").exists())

    def test_apply_removes_only_unreachable_quiet_work(self):
        self.gc("--apply")
        attempts = self.data / "runs" / "followup-1" / "attempts"
        # an unpinned quiet attempt keeps its records and loses its evidence
        self.assertEqual(sorted(p.name for p in (attempts / "free").iterdir()),
                         ["context.json", "job.json", "launch.json", "payload.log", "review.json", "status.json"])
        # a claim may carry this pass forward; promotion copies its evidence
        self.assertTrue((attempts / "claimed" / "cold-evidence").exists())
        self.assertTrue((attempts / "fresh" / "cold-evidence").exists())
        self.assertTrue((attempts / "worktree" / "cold-evidence").exists())
        self.assertTrue((attempts / "stray.txt").exists())
        self.assertTrue((self.data / "runs/all-2/attempts/busy/cold-evidence").exists())
        # store state is never lost: an old receipt moves to the ledger
        sys.path.insert(0, str(BIN))
        from review_store import Store
        self.assertTrue(Store(self.data).has_receipt("r1"))
        # litter and old in-store caches go once quiet; recent litter stays
        self.assertFalse((self.data / "pr34599").exists())
        self.assertFalse((self.data / "uv-cache").exists())
        self.assertTrue((self.data / "pr-today").exists())
        # the retired path's directories only with --legacy
        self.assertTrue((self.data / "fu_20260928_2037_EbmO").exists())
        self.assertFalse((self.data / "tmp" / "old-scratch").exists())
        self.assertFalse((self.cache / "venvs" / "stale").exists())
        self.assertTrue((self.cache / "venvs" / "used").exists())

    def test_nothing_shared_is_collected_while_a_run_is_live(self):
        sys.path.insert(0, str(BIN))
        from review_guardian import identity
        write(self.data / "runs" / "all-2" / "controller.json", identity(os.getpid()))
        report = self.gc("--apply")
        self.assertTrue((self.data / "pr34599").exists())
        self.assertTrue((self.cache / "venvs" / "stale").exists())
        self.assertIn("a run or guardian is live, or a launched attempt is unresolved", report["skipped"]["all rules"])

    def test_store_state_at_the_top_is_never_litter(self):
        for name in ("held", "handoff"):
            write(self.data / name / "x")
            age_tree(self.data / name)
        write(self.data / "legacy-facts.json", {})
        write(self.data / "something-new.json", {})
        self.gc("--apply")
        for name in ("held", "handoff", "legacy-facts.json", "something-new.json"):
            self.assertTrue((self.data / name).exists(), name)

    def test_a_symlinked_run_is_not_followed(self):
        outside = self.root / "elsewhere"
        write(outside / "attempts" / "x" / "cold-evidence" / "keep.o")
        age_tree(outside)
        (self.data / "runs" / "linked").symlink_to(outside)
        self.gc("--apply")
        self.assertTrue((outside / "attempts" / "x" / "cold-evidence" / "keep.o").exists())

    def test_an_owner_record_pins_its_attempt(self):
        attempt = self.data / "runs" / "followup-1" / "attempts" / "free"
        write(self.data / "owners" / "7.json", {"attempt": str(attempt)})
        self.gc("--apply")
        self.assertTrue((attempt / "cold-evidence").exists())

    def test_an_unreadable_claim_stops_the_collector(self):
        write(self.data / "results" / "o" / "r" / "2" / "claim.json", "{not json")
        r = self.gc("--apply", ok=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue((self.data / "pr34599").exists())

    def test_an_orphan_attempt_is_removed_and_its_worktree_registration_pruned(self):
        reference = self.data / "references" / "repo"
        subprocess.run(["git", "init", "-q", str(reference)], check=True)
        subprocess.run(["git", "-C", str(reference), "-c", "user.email=t@t", "-c", "user.name=t",
                        "commit", "-q", "--allow-empty", "-m", "base"], check=True)
        orphan = self.data / "runs" / "followup-1" / "attempts" / "orphan"
        subprocess.run(["git", "-C", str(reference), "worktree", "add", "-q", "--detach", str(orphan / "wt")], check=True)
        write(orphan / "inputs" / "README.md", "x")
        # a published job, however young or old, is never an orphan
        published = self.data / "runs" / "followup-1" / "attempts" / "free"
        age_tree(self.data / "runs" / "followup-1")
        self.gc("--apply")
        self.assertFalse(orphan.exists())
        self.assertTrue((published / "job.json").exists())
        listed = subprocess.run(["git", "-C", str(reference), "worktree", "list"], capture_output=True, text=True).stdout
        self.assertNotIn("orphan", listed)

    def test_only_a_checkout_nobody_has_borrowed_for_a_week_goes(self):
        base = self.data / "checkouts" / "o__r"
        leased = {"attempt": str(self.root / "gone"), "holder": identity()}
        for slot, lease, age in (("0", None, time.time()), ("1", leased, OLD), ("2", None, OLD)):
            write(base / slot / "wt" / "file")
            if lease:
                write(base / slot / "lease.json", lease)
            age_tree(base / slot, age)
        self.gc("--apply")
        self.assertEqual(sorted(p.name for p in base.iterdir()), ["0", "1"])

    def test_worktrees_are_pruned_in_configured_reference_clones_too(self):
        elsewhere = self.root / "clones" / "repo"
        subprocess.run(["git", "init", "-q", str(elsewhere)], check=True)
        subprocess.run(["git", "-C", str(elsewhere), "-c", "user.email=t@t", "-c", "user.name=t",
                        "commit", "-q", "--allow-empty", "-m", "base"], check=True)
        run = self.data / "runs" / "followup-1"
        write(run / "run.json", {"created": OLD, "configuration": {"reference_clones": {"o/r": str(elsewhere)}}})
        orphan = run / "attempts" / "orphan2"
        subprocess.run(["git", "-C", str(elsewhere), "worktree", "add", "-q", "--detach", str(orphan / "wt")], check=True)
        age_tree(run)
        self.gc("--apply")
        self.assertFalse(orphan.exists())
        listed = subprocess.run(["git", "-C", str(elsewhere), "worktree", "list"], capture_output=True, text=True).stdout
        self.assertNotIn("orphan2", listed)

    def test_run_index_invalidates_on_replacement_and_corruption(self):
        run = self.data / "runs/followup-1/run.json"
        index = self.data / "gc/run-metadata.json"
        write(run, {"created": OLD, "thin": True})
        self.gc("--apply")
        before = json.loads(index.read_text())["runs"]["followup-1"]
        self.assertEqual(before["created"], OLD)
        self.gc("--apply")
        self.assertEqual(json.loads(index.read_text())["runs"]["followup-1"], before)
        size = run.stat().st_size
        write(run.with_name("new"), {"created": OLD + 1, "thin": True})
        os.replace(run.with_name("new"), run)           # same size and time, another file
        self.assertEqual(run.stat().st_size, size)
        self.gc("--apply")
        good = json.loads(index.read_text())
        self.assertEqual(good["runs"]["followup-1"]["created"], OLD + 1)
        for created in (OLD - 1, float("inf")):         # a plausible entry whose digest is not its own
            bad = json.loads(json.dumps(good))
            bad["runs"]["followup-1"]["created"] = created
            write(index, bad)
            self.gc("--apply")
            self.assertEqual(json.loads(index.read_text()), good)

    def test_an_index_that_cannot_be_saved_does_not_stop_collection(self):
        (self.data / "gc/run-metadata.json").mkdir(parents=True)
        report = self.gc("--apply")
        self.assertIn("run-metadata.json", report["skipped"])
        self.assertFalse((self.data / "runs/followup-1/attempts/free/cold-evidence").exists())

    def test_pruning_stops_when_the_budget_is_spent(self):
        elsewhere = self.root / "clones" / "repo"
        subprocess.run(["git", "init", "-q", str(elsewhere)], check=True)
        write(self.data / "runs" / "followup-1" / "run.json",
              {"created": OLD, "configuration": {"reference_clones": {"o/r": str(elsewhere)}}})
        code = ("import runpy, sys; m = runpy.run_path(sys.argv[1]); g = m['GC'](sys.argv[2], True, False, sys.argv[2], 0); "
                "g.references = [sys.argv[3]]; m['subprocess'].run = lambda *a, **k: print('pruned'); "
                "g.prune_worktrees(); print(g.skipped)")
        r = subprocess.run([sys.executable, "-c", code, str(BIN / "review-gc.py"), str(self.data), str(elsewhere)],
                           capture_output=True, text=True, env=dict(os.environ, PYTHONPATH=str(BIN)))
        self.assertEqual(r.stdout.strip(), "{'orphan attempt': {'time budget spent': 1}}", r.stderr)

    def test_a_clone_is_remembered_after_the_last_run_naming_it_expires(self):
        elsewhere = self.root / "clones" / "kept"
        subprocess.run(["git", "init", "-q", str(elsewhere)], check=True)
        run = self.data / "runs" / "followup-1"
        write(run / "run.json", {"created": OLD, "configuration": {"reference_clones": {"o/r": str(elsewhere)}}})
        self.gc("--apply")
        known = json.loads((self.data / "gc" / "references.json").read_text())
        self.assertIn(str(elsewhere), known)
        import shutil
        shutil.rmtree(run)                              # the run naming it is gone
        self.gc("--apply")
        self.assertIn(str(elsewhere), json.loads((self.data / "gc" / "references.json").read_text()))

    def test_a_run_whose_record_cannot_be_read_is_kept_whole(self):
        old = time.time() - 100 * 86400
        for name, record in (("followup-0", '{"created": 1, "configuration": {"reference_cl'), ("followup-00", "[]"),
                             ("followup-000", {"created": old, "configuration": {"reference_clones": ["/x"]}}),
                             ("followup-0000", {"created": old, "configuration": []}),
                             ("followup-00000", '{"created": 1e999}'), ("followup-000000", '{"created": 1%s}' % ("0" * 320)),
                             ("followup-0000000", {"configuration": {"reference_clones": {"o/r": chr(0xd800)}}}),
                             ("followup-00000000", {"created": old, "configuration": None}),
                             ("followup-readable", {"created": old})):
            run = self.data / "runs" / name
            write(run / "run.json", record)
            write(run / "summary.json", {"state": "complete", "heartbeat": old})
            write(run / "attempts" / "a" / "status.json", {"state": "terminal"})
            write(run / "attempts" / "a" / "cold-evidence" / "x.o")
            age_tree(run, old)
        for _ in range(2):                              # with and without the index
            report = self.gc("--apply")
            self.assertEqual(report["skipped"]["attempt evidence"]["run record unreadable"], 8)
        for name in ("followup-0", "followup-00", "followup-000", "followup-0000", "followup-00000",
                     "followup-000000", "followup-0000000", "followup-00000000"):
            self.assertTrue((self.data / "runs" / name / "attempts/a/cold-evidence/x.o").exists())
        self.assertFalse((self.data / "runs" / "followup-readable").exists())

    def test_no_run_expires_when_the_clone_record_cannot_be_saved(self):
        run = self.data / "runs" / "followup-1"
        write(run / "run.json", {"created": time.time() - 100 * 86400})
        age_tree(run)
        (self.data / "gc").mkdir(parents=True, exist_ok=True)
        (self.data / "gc" / "references.json.tmp").mkdir()      # the durable write cannot happen
        report = self.gc("--apply")
        self.assertTrue(run.exists())
        self.assertIn("expired run", report["skipped"])

    def test_a_recent_orphan_is_left_alone(self):
        orphan = self.data / "runs" / "followup-1" / "attempts" / "young"
        write(orphan / "inputs" / "README.md", "x", age=time.time())
        self.gc("--apply")
        self.assertTrue(orphan.exists())

    def test_old_runs_keep_the_guardian_proofs(self):
        attempt = self.data / "runs" / "followup-1" / "attempts" / "free"
        write(attempt / "empty.json", {})
        write(attempt / "manager.json", {})
        old = time.time() - 40 * 86400
        write(self.data / "runs" / "followup-1" / "run.json", {"created": old})
        age_tree(self.data / "runs" / "followup-1")
        self.gc("--apply")
        self.assertEqual(sorted(p.name for p in attempt.iterdir()),
                         ["context.json", "empty.json", "job.json", "launch.json", "manager.json", "status.json"])

    def empty(self, name, finished, attempts=(), **summary):
        run = self.data / "runs" / name
        write(run / "run.json", {"created": finished - 300})
        write(run / "summary.json", dict({"state": "complete", "heartbeat": finished,
                                          "attempts": list(attempts)}, **summary))
        age_tree(run, finished)
        return run

    def test_an_old_empty_run_goes_but_the_newest_of_its_kind_stays(self):
        day = 86400
        old = self.empty("all-20261001_001301-aaaaaaaaaaaa", time.time() - 3 * day)
        older = self.empty("all-20260930_231301-bbbbbbbbbbbb", time.time() - 4 * day)
        newest = self.empty("all-20261002_001301-cccccccccccc", time.time() - 2 * day)
        recent = self.empty("rsync-20261001_001301-dddddddddddd", time.time() - 3600)
        recent_newer = self.empty("rsync-20261001_011301-eeeeeeeeeeee", time.time() - 600)
        report = self.gc("--apply")
        self.assertFalse(old.exists())
        self.assertFalse(older.exists())
        self.assertTrue(newest.exists())
        # within a day an empty run is kept, newest or not
        self.assertTrue(recent.exists())
        self.assertTrue(recent_newer.exists())
        self.assertEqual(report["removed"]["empty run"]["entries"], 2)

    def test_a_run_that_did_anything_is_not_empty(self):
        finished = time.time() - 3 * 86400
        launched = self.empty("all-20261001_001301-aaaaaaaaaaaa", finished, attempts=["a1"])
        prepared = self.empty("all-20261001_011301-bbbbbbbbbbbb", finished)
        write(prepared / "attempts" / "a2" / "job.json", {}, age=finished)
        damaged = self.empty("all-20261001_021301-cccccccccccc", finished, delivery_damaged=["op"])
        unfinished = self.empty("all-20261001_031301-dddddddddddd", finished, state="running")
        self.empty("all-20261002_001301-eeeeeeeeeeee", finished)
        self.gc("--apply")
        for run in (launched, prepared, damaged, unfinished):
            self.assertTrue(run.exists(), run.name)

    def test_a_report_keeps_empty_runs(self):
        old = self.empty("all-20261001_001301-aaaaaaaaaaaa", time.time() - 3 * 86400)
        self.empty("all-20261002_001301-bbbbbbbbbbbb", time.time() - 2 * 86400)
        report = self.gc()
        self.assertTrue(old.exists())
        self.assertEqual(report["removed"]["empty run"]["entries"], 1)

    def test_a_controller_holding_maintenance_stops_all_deletion(self):
        sys.path.insert(0, str(BIN))
        from review_lock import try_lock
        with try_lock(self.data / "locks", "maintenance", shared=True):
            report = self.gc("--apply", "--wait", "0.5")
        self.assertIn("a controller held the maintenance lock for the whole wait", report["skipped"]["all rules"])
        self.assertTrue((self.data / "pr34599").exists())
        self.assertTrue((self.data / "runs/followup-1/attempts/free/cold-evidence").exists())

    def test_gc_waits_for_a_gap_between_controllers(self):
        sys.path.insert(0, str(BIN))
        from review_lock import try_lock
        lock = try_lock(self.data / "locks", "maintenance", shared=True)
        threading.Timer(6, lock.close).start()          # longer than the old 5 s try
        report = self.gc("--apply", "--wait", "30")
        self.assertNotIn("all rules", report["skipped"])
        self.assertGreaterEqual(report["waited"], 5)
        self.assertFalse((self.data / "runs/followup-1/attempts/free/cold-evidence").exists())

    def test_the_deletion_budget_starts_when_the_fence_is_held(self):
        sys.path.insert(0, str(BIN))
        from review_lock import try_lock
        lock = try_lock(self.data / "locks", "maintenance", shared=True)
        threading.Timer(6, lock.close).start()
        report = self.gc("--apply", "--wait", "30", "--budget", "3")
        self.assertFalse(any("time budget spent" in why for why in report["skipped"].values()))
        self.assertFalse((self.data / "runs/followup-1/attempts/free/cold-evidence").exists())

    def test_a_symlinked_attempts_directory_is_not_followed(self):
        outside = self.root / "elsewhere2"
        write(outside / "x" / "cold-evidence" / "keep.o")
        write(outside / "x" / "status.json", {"state": "terminal"})
        age_tree(outside)
        run = self.data / "runs" / "rerouted"
        write(run / "run.json", {"created": OLD})
        write(run / "summary.json", {"state": "complete", "heartbeat": OLD})
        (run / "attempts").symlink_to(outside)
        age_tree(run)
        self.gc("--apply")
        self.assertTrue((outside / "x" / "cold-evidence" / "keep.o").exists())

    def test_an_attempt_whose_cleanup_is_unresolved_keeps_everything(self):
        attempt = self.data / "runs" / "followup-1" / "attempts" / "free"
        write(attempt / "status.json", {"state": "running"})
        old = time.time() - 100 * 86400
        write(self.data / "runs" / "followup-1" / "run.json", {"created": old})
        age_tree(self.data / "runs" / "followup-1")
        self.gc("--apply")
        self.assertTrue((attempt / "cold-evidence").exists())   # neither expired nor trimmed

    def test_old_receipts_move_into_the_ledger(self):
        sys.path.insert(0, str(BIN))
        from review_store import Store
        write(self.data / "receipts" / "old1.json", {"id": "old1", "state": "posted"}, age=time.time() - 30 * 86400)
        write(self.data / "receipts" / "new1.json", {"id": "new1", "state": "posted"}, age=time.time())
        self.gc("--apply")
        self.assertFalse((self.data / "receipts" / "old1.json").exists())
        self.assertTrue((self.data / "receipts" / "new1.json").exists())
        self.assertEqual(Store(self.data).receipt_of("old1"), {"id": "old1", "state": "posted"})
        self.assertTrue((self.data / "receipts.db").exists())

    def test_legacy_directories_need_their_own_flag(self):
        self.gc("--apply", "--legacy")
        self.assertFalse((self.data / "fu_20260928_2037_EbmO").exists())

    def test_nothing_is_collected_while_the_retired_path_holds_its_lock(self):
        import fcntl
        with open(self.root / "etc" / "reviewprs.lock", "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            report = self.gc("--apply", "--legacy")
        self.assertIn("the retired path's run lock is held", report["skipped"]["all rules"])
        self.assertTrue((self.data / "fu_20260928_2037_EbmO").exists())
        self.assertTrue((self.data / "pr34599").exists())

    def test_an_unresolved_launched_attempt_anywhere_stops_shared_cleanup(self):
        attempt = self.data / "runs" / "followup-1" / "attempts" / "free"
        write(attempt / "status.json", {"state": "cleanup_blocked"})
        report = self.gc("--apply")
        self.assertTrue((self.data / "pr34599").exists())
        self.assertTrue(report["unresolved"])

    def test_a_guardian_that_died_silently_does_not_stop_collection_for_good(self):
        from review_lock import boot_id
        attempt = self.data / "runs" / "followup-1" / "attempts" / "free"
        (attempt / "status.json").unlink()
        write(attempt / "launch.json", {"backend": "systemd", "boot": boot_id(), "unit": "review-attempt-x.service"})
        age_tree(self.data / "runs" / "followup-1")
        tools = self.root / "tools"
        # as cron runs it, with nothing to say where the user's systemd is
        env = {k: v for k, v in os.environ.items() if k not in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")}
        for state, collected in (("active", False), ("", False), ("inactive", True)):
            write(tools / "systemctl", '#!/bin/sh\n[ -n "$XDG_RUNTIME_DIR" ] && [ -n "$DBUS_SESSION_BUS_ADDRESS" ] || exit 1\n'
                                       'echo "$@" >> %s/asked\necho %s\n' % (tools, state))
            (tools / "systemctl").chmod(0o755)
            with patch.dict(os.environ, dict(env, PATH="%s:%s" % (tools, os.environ["PATH"])), clear=True):
                report = self.gc("--apply")
            self.assertEqual(bool(report["unresolved"]), not collected)
            self.assertEqual((attempt / "cold-evidence").exists(), not collected)
            self.assertEqual((self.data / "pr34599").exists(), not collected)
        for line in (tools / "asked").read_text().splitlines():
            self.assertIn(" show ", line)               # never stops anything

    def test_a_finished_run_loses_its_copies_of_the_review_inputs_once(self):
        run, live = self.data / "runs" / "followup-1", self.data / "runs" / "all-2"
        candidate = {"pr": "pr:o/r#1", "reason": "new", "diff": "d" * 5000, "thread": ["t"], "configuration": {"a": 1}}
        record = {"created": OLD, "configuration": {"reference_clones": {"o/r": "/clone"}}, "candidates": [candidate],
                  "phases": {"labels": {"state": "complete", "snapshots": {"AIReview": [candidate]},
                                        "outcomes": {"pr:o/r#1": {"review": "accepted", "candidate": candidate}}}}}
        states = {"pr:o/r#1": {"review": "accepted", "candidate": candidate}}
        for where in (run, live):
            write(where / "run.json", dict(record, created=time.time() if where == live else OLD))
            write(where / "state.json", states)
        (run / "state.json").write_text('{"pr:o/r#1": {"rev')         # damaged is not empty
        self.assertEqual(self.gc("--apply")["skipped"]["finished run record"], {"unreadable": 1})
        self.assertEqual((run / "state.json").read_text(), '{"pr:o/r#1": {"rev')
        self.assertIn("diff", (run / "run.json").read_text())
        write(run / "state.json", states)
        report = self.gc()
        self.assertEqual(report["removed"]["finished run record"]["entries"], 1)
        self.assertIn("diff", (run / "run.json").read_text())
        report = self.gc("--apply")
        self.assertGreater(report["removed"]["finished run record"]["bytes"], 14000)
        kept, states_kept = (json.loads((run / name).read_text()) for name in ("run.json", "state.json"))
        light = {"pr": "pr:o/r#1", "reason": "new"}
        self.assertEqual(kept, dict(record, candidates=[light], thin=True, phases={
            "labels": {"state": "complete", "snapshots": {"AIReview": [light]}, "outcomes": {"pr:o/r#1": {"review": "accepted"}}}}))
        self.assertEqual(states_kept, {"pr:o/r#1": {"review": "accepted", "candidate": light}})
        self.assertAlmostEqual((run / "run.json").stat().st_mtime, OLD, places=2)
        # one that may yet be resumed keeps them
        self.assertEqual(json.loads((live / "state.json").read_text()), states)
        inode = (run / "run.json").stat().st_ino
        self.assertNotIn("finished run record", self.gc("--apply")["removed"])
        self.assertEqual((run / "run.json").stat().st_ino, inode)

    def test_a_launch_in_an_earlier_boot_is_proof_enough(self):
        attempt = self.data / "runs" / "followup-1" / "attempts" / "free"
        (attempt / "status.json").unlink()
        write(attempt / "launch.json", {"backend": "systemd", "boot": "00000000-old-boot"})
        age_tree(self.data / "runs" / "followup-1")
        report = self.gc("--apply")
        self.assertFalse(report["unresolved"])
        self.assertFalse((attempt / "cold-evidence").exists())

    def test_a_store_root_swapped_for_a_link_is_refused(self):
        real = self.root / "realdata"
        self.data.rename(real)
        self.data.symlink_to(real)
        # GC resolves --data itself; what must not happen is following a link
        # in place of a component it verified
        sys.path.insert(0, str(BIN))
        import importlib.util
        spec = importlib.util.spec_from_file_location("gc", BIN / "review-gc.py")
        gc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gc)
        collector = gc.GC(str(self.data), True, False, str(self.cache))
        with self.assertRaises(OSError):
            collector.root_fd(str(self.data) + "/")

    def test_an_attempt_with_no_status_is_kept_whole(self):
        attempt = self.data / "runs" / "followup-1" / "attempts" / "free"
        (attempt / "status.json").unlink()
        age_tree(self.data / "runs" / "followup-1")
        self.gc("--apply")
        self.assertTrue((attempt / "cold-evidence").exists())

    def test_a_directory_a_process_is_using_is_kept(self):
        child = subprocess.Popen(["sleep", "30"], cwd=self.data / "pr34599")
        try:
            self.gc("--apply")
            self.assertTrue((self.data / "pr34599").exists())
        finally:
            child.kill()
            child.wait()


    def test_a_second_collector_leaves_it_to_the_first(self):
        import fcntl
        (self.data / "gc").mkdir(parents=True, exist_ok=True)
        with open(self.data / "gc" / "collector.lock", "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            r = self.gc("--apply", ok=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("another collector is running", r.stdout)
        self.assertFalse((self.data / "gc" / "last.json").exists())
        self.assertTrue((self.data / "runs/followup-1/attempts/free/cold-evidence").exists())

    def finished(self, name, status=None, result=None, run="all-2"):
        """An attempt in a live run whose payload is gone, with a build tree."""
        attempt = self.data / "runs" / run / "attempts" / name
        write(attempt / "job.json", {"kind": "cold", "pr": "pr:o/r#2"})
        write(attempt / "status.json", status or {"state": "terminal", "empty": True})
        write(attempt / "cold.json", result if result is not None else
              {"x": {"evidence": {"artifacts": ["scratch/logs/cited.txt", "evidence/e.txt"]}}})
        write(attempt / "evidence" / "e.txt")
        write(attempt / "scratch" / "build" / "big.o", age=time.time())
        write(attempt / "scratch" / "logs" / "cited.txt", age=time.time())
        write(attempt / "scratch" / "logs" / "other.log", age=time.time())
        return attempt

    def test_finished_scratch_goes_while_a_run_is_live_but_cited_files_stay(self):
        sys.path.insert(0, str(BIN))
        from review_lock import try_lock
        attempt = self.finished("done")
        with try_lock(self.data / "locks", "maintenance", shared=True):
            report = self.gc("--apply", "--wait", "0.2")
        self.assertIn("all rules", report["skipped"])          # the fenced rules still waited
        self.assertFalse((attempt / "scratch" / "build").exists())
        self.assertFalse((attempt / "scratch" / "logs" / "other.log").exists())
        self.assertTrue((attempt / "scratch" / "logs" / "cited.txt").exists())
        self.assertTrue((attempt / "evidence" / "e.txt").exists())
        self.assertEqual(report["removed"]["finished scratch"]["entries"], 2)

    def test_scratch_stays_until_the_payload_is_proved_gone(self):
        running = self.finished("running", status={"state": "running"})
        blocked = self.finished("blocked", status={"state": "cleanup_blocked", "empty": False})
        report = self.gc("--apply")
        for attempt in (running, blocked):
            self.assertTrue((attempt / "scratch" / "build" / "big.o").exists())
        self.assertIn("payload not proved gone", report["skipped"]["finished scratch"])

    def test_scratch_a_claim_names_stays(self):
        attempt = self.finished("claimed-scratch")
        write(self.data / "results" / "o" / "r" / "2" / "claim.json",
              {"attempts": [str(attempt)], "selected": {}})
        report = self.gc("--apply")
        self.assertTrue((attempt / "scratch" / "build" / "big.o").exists())
        self.assertIn("named by a claim", report["skipped"]["finished scratch"])

    def test_scratch_of_an_accepted_claim_goes_at_once(self):
        results = self.data / "results" / "o" / "r" / "2"
        attempt = self.finished("accepted")
        os.utime(attempt / "status.json")       # it ended just now
        # the claim stays active after promotion: the generation decides
        write(results / "claim.json", {"generation": 4, "status": "active",
                                       "attempts": [str(attempt)], "selected": {"cold": str(attempt)}})
        write(results / "current", {"generation": 3, "digest": "d"})
        self.gc("--apply")
        self.assertTrue((attempt / "scratch" / "build" / "big.o").exists())
        write(results / "current", {"generation": 4, "digest": "d"})
        self.gc("--apply")
        self.assertFalse((attempt / "scratch" / "build").exists())
        self.assertFalse((attempt / "scratch" / "logs" / "other.log").exists())
        # what a later claim carrying the pass reads
        for kept in ("scratch/logs/cited.txt", "evidence/e.txt", "job.json", "status.json", "cold.json"):
            self.assertTrue((attempt / kept).exists(), kept)

    def test_scratch_stays_when_acceptance_cannot_be_told(self):
        results = self.data / "results" / "o" / "r" / "2"
        attempt = self.finished("unknown")
        write(results / "claim.json", {"generation": 4, "attempts": [str(attempt)], "selected": {}})
        for current in (None, "{not json", "{}", "[]", '{"generation": null}'):
            if current is not None:
                (results / "current").write_text(current)
            report = self.gc("--apply")
            self.assertTrue((attempt / "scratch" / "build" / "big.o").exists(), current)
            self.assertIn("named by a claim", report["skipped"]["finished scratch"])

    def test_scratch_of_an_unpromoted_claim_stays(self):
        results = self.data / "results" / "o" / "r" / "2"
        attempt = self.finished("unpromoted")
        os.utime(attempt / "status.json", (time.time() - 30 * 86400,) * 2)
        write(results / "claim.json", {"generation": 5, "status": "deferred",
                                       "attempts": [str(attempt)], "selected": {}})
        write(results / "current", {"generation": 4, "digest": "d"})
        self.gc("--apply")
        self.assertTrue((attempt / "scratch" / "build" / "big.o").exists())
        # nor while the PR's owner record names it, whatever the claim says
        write(results / "current", {"generation": 5, "digest": "d"})
        sys.path.insert(0, str(BIN))
        from review_lock import region
        for key in ("pr:o/r#2", "permit:codex:0"):
            owner = self.data / "owners" / (str(region(key)) + ".json")
            write(owner, {"attempts": [str(attempt)]})
            self.gc("--apply")
            self.assertTrue((attempt / "scratch" / "build" / "big.o").exists())
            owner.unlink()
        self.gc("--apply")
        self.assertFalse((attempt / "scratch" / "build").exists())

    def test_receipts_older_than_two_days_move_to_the_ledger(self):
        sys.path.insert(0, str(BIN))
        from review_store import Store
        old, recent = time.time() - 3 * 86400, time.time() - 86400
        for ident, age in (("old", old), ("recent", recent)):
            write(self.data / "receipts" / (ident + ".json"), {"id": ident, "state": "posted"}, age=age)
        self.gc("--apply")
        self.assertFalse((self.data / "receipts" / "old.json").exists())
        self.assertTrue((self.data / "receipts" / "recent.json").exists())
        store = Store(self.data)
        self.assertEqual(store.receipt_of("old"), {"id": "old", "state": "posted"})
        # the followup window reads the posting time from the ledger
        self.assertAlmostEqual(store.receipt_time("old"), old, places=3)

    def test_scratch_of_a_busy_pr_waits(self):
        sys.path.insert(0, str(BIN))
        from review_lock import try_lock
        attempt = self.finished("busy-pr")
        with try_lock(self.data / "locks", "pr:o/r#2"):
            report = self.gc("--apply")
        self.assertTrue((attempt / "scratch" / "build" / "big.o").exists())
        self.assertIn("PR busy", report["skipped"]["finished scratch"])

    def test_scratch_stays_when_the_result_cannot_be_read(self):
        attempt = self.finished("garbled")
        (attempt / "cold.json").write_text("{not json")
        report = self.gc("--apply")
        self.assertTrue((attempt / "scratch" / "build" / "big.o").exists())
        self.assertIn("result unreadable", report["skipped"]["finished scratch"])

    def test_scratch_a_process_is_using_stays(self):
        attempt = self.finished("watched")
        child = subprocess.Popen(["sleep", "30"], cwd=attempt / "scratch" / "build")
        try:
            report = self.gc("--apply")
            self.assertTrue((attempt / "scratch" / "build" / "big.o").exists())
            self.assertIn("in use", report["skipped"]["finished scratch"])
        finally:
            child.kill()
            child.wait()

    def test_a_link_in_scratch_goes_but_not_what_it_points_at(self):
        outside = self.root / "outside"
        write(outside / "precious")
        attempt = self.finished("linked")
        (attempt / "scratch" / "out").symlink_to(outside)
        self.gc("--apply")
        self.assertFalse(os.path.lexists(attempt / "scratch" / "out"))
        self.assertTrue((outside / "precious").exists())

    def test_a_report_counts_finished_scratch_but_keeps_it(self):
        attempt = self.finished("counted")
        report = self.gc()
        self.assertTrue((attempt / "scratch" / "build" / "big.o").exists())
        self.assertEqual(report["removed"]["finished scratch"]["entries"], 2)


if __name__ == "__main__":
    unittest.main()
