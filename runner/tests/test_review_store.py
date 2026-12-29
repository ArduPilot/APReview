#!/usr/bin/env python3
"""Replay each durable boundary instead of inferring success from leftover JSON."""
import copy
import errno
import json
from pathlib import Path
import os
import subprocess
import sys
import time
import unittest
from unittest.mock import Mock, patch

from review_fixtures import BIN, PR, candidate, complete_claim, python, stop, workspace
from review_lock import region, try_lock
from review_store import REVIEW_FIELDS, Store, StubAdapter, atomic, delivery_id, digest, read, unlink


class Crash(BaseException):
    """A process dying at that point: nothing in the code under test may catch it."""
    pass


class ReviewStore(unittest.TestCase):
    def setUp(self):
        self.root = workspace(self)
        self.store = Store(self.root)
        self.lock = try_lock(self.store.locks, PR)
        self.addCleanup(self.lock.close)

    def intents(self):
        return [{"kind": "publish", "target": "page:end/a"},
                {"kind": "publish", "target": "page:end/b"},
                {"kind": "comment", "target": PR}]

    def accept(self):
        claim = complete_claim(self.store, self.lock)
        return self.store.accept(self.lock, PR, claim, self.intents())

    def test_each_acceptance_crash_boundary_recovers_all_intents(self):
        boundaries = ["prepared", "bundle_file", "bundle_rename", "bundle_fsync", "bundle_complete",
                      "bundle_directory_rename", "bundle_directory_fsync", "claim_checked",
                      "current_file", "current_rename", "current_fsync", "intent_file", "intent_rename", "intent_fsync"]
        self.lock.close()
        for boundary in boundaries:
            with self.subTest(boundary=boundary):
                store = Store(self.root / boundary)
                lock = try_lock(store.locks, PR)
                with lock:
                    claim = complete_claim(store, lock)
                    def crash(point):
                        if point == boundary:
                            raise Crash(point)
                    store.crash = crash
                    with self.assertRaises(Crash):
                        store.accept(lock, PR, claim, self.intents())
                    store.crash = lambda point: None
                    store.recover_pr(lock, PR)
                    self.assertEqual(store.current(PR)["generation"], 1)
                    self.assertEqual(len(list((store.root / "outbox").glob("*.json"))), 3)
                    self.assertEqual(len(list((store.pr_dir(PR) / "generations").glob(".bundle-*"))), 0)

    def test_promotion_is_the_commit_point_and_fenced_orphans_stay_unaccepted(self):
        claim = complete_claim(self.store, self.lock)
        def crash(point):
            if point == "bundle_directory_fsync":
                raise Crash()
        self.store.crash = crash
        with self.assertRaises(Crash):
            self.store.accept(self.lock, PR, claim, self.intents())
        self.assertIsNone(self.store.current(PR))
        self.assertFalse(list((self.root / "outbox").glob("*.json")))
        self.store.crash = lambda point: None
        newer = self.store.allocate(self.lock, PR, "other", "new", claim["inputs"])
        self.assertEqual(newer["generation"], 2)
        self.store.recover_pr(self.lock, PR)
        self.assertIsNone(self.store.current(PR))

    def test_acceptance_rechecks_terminal_exit_and_selected_identity(self):
        claim = complete_claim(self.store, self.lock)
        path = Path(claim["selected"]["primary"]) / "status.json"
        status = read(path)
        for changes in ({"exit": 9}, {"aborted": True}, {"timed_out": True}, {"attempt": "stale"}, {"empty": False}):
            atomic(path, dict(status, **changes))
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.store.accept(self.lock, PR, claim, self.intents())
        atomic(path, status)
        pointer = self.store.accept(self.lock, PR, claim, self.intents())
        self.assertEqual(pointer["generation"], 1)

    def test_predecessors_rebuild_and_supersede_unsent_comments(self):
        self.accept()
        for path in (self.root / "outbox").glob("*.json"):
            path.unlink()
        claim = complete_claim(self.store, self.lock, run="new", request="new")
        self.store.accept(self.lock, PR, claim, [{"kind": "comment", "target": PR}])
        self.assertEqual(len(self.store.bundle(PR)["intents"]), 3)
        self.assertEqual(len(list(self.store.chain(PR))), 2)
        old = delivery_id(PR, 1, "comment", PR)
        self.assertEqual(read(self.root / "receipts" / (old + ".json"))["state"], "superseded")
        self.assertEqual(len(list((self.root / "outbox").glob("*.json"))), 5)

    def test_a_publish_failed_five_times_is_retried_once_its_backoff_passes(self):
        # a full publishing disk failed every upload for hours; nothing reset
        # them by hand, and the comments waiting on them never went out
        self.accept()
        outbox = self.root / "outbox"
        comment = delivery_id(PR, 1, "comment", PR)
        ident = delivery_id(PR, 1, "publish", "page:end/a")
        entry = read(outbox / (ident + ".json"))
        entry.update(state="uncertain", failures=7, next_attempt=time.time() + 3600,
                     payload_digest=digest(entry.get("payload", {})),
                     error="rsync failed: No space left on device (28)")
        atomic(outbox / (ident + ".json"), entry)
        waiting = read(outbox / (comment + ".json"))
        waiting["dependencies"] = [ident]
        atomic(outbox / (comment + ".json"), waiting)
        self.lock.close()
        self.store.drain(StubAdapter(self.root))
        self.assertTrue((outbox / (ident + ".json")).exists())          # still backing off
        entry = read(outbox / (ident + ".json"))
        entry["next_attempt"] = time.time() - 1                           # the hour has passed
        atomic(outbox / (ident + ".json"), entry)
        self.store.drain(StubAdapter(self.root))
        self.store.drain(StubAdapter(self.root))
        self.assertFalse((outbox / (ident + ".json")).exists())
        self.assertFalse((outbox / (comment + ".json")).exists())         # and the comment went out
        self.assertTrue(self.store.has_receipt(comment))

    def test_only_page_and_board_deliveries_retry_past_five_failures(self):
        expected = dict(publish=False, annotation=False, board=False, comment=True, note=True, deprecate=True)
        for kind, stopped in expected.items():
            self.assertEqual(Store.given_up(dict(kind=kind, failures=5)), stopped, kind)
            self.assertFalse(Store.given_up(dict(kind=kind, failures=4)), kind)

    def test_an_ambiguous_comment_stays_stopped_for_a_human(self):
        self.accept()
        outbox = self.root / "outbox"
        comment = delivery_id(PR, 1, "comment", PR)
        for path in outbox.glob("*.json"):
            if path.stem != comment:
                path.unlink()
        entry = read(outbox / (comment + ".json"))
        # as Posting.reconcile leaves a duplicated marker or changed body
        entry.update(state="uncertain", failures=5, next_attempt=0, payload_digest=digest(entry.get("payload", {})),
                     error="delivery marker duplicated or body changed; inspect thread")
        atomic(outbox / (comment + ".json"), entry)
        self.lock.close()
        adapter = StubAdapter(self.root)
        for _ in range(3):
            self.store.drain(adapter)
        self.assertEqual(read(outbox / (comment + ".json")), entry)       # never touched again
        self.assertFalse(list(adapter.root.glob("*.json")))

    def test_a_retried_uncertain_comment_is_cancelled_and_frees_the_newer_one(self):
        # timed out five times mid-send; a newer review's comment waited behind it
        self.accept()
        outbox = self.root / "outbox"
        old = delivery_id(PR, 1, "comment", PR)
        entry = read(outbox / (old + ".json"))
        entry.update(state="uncertain", failures=5, next_attempt=0, error="delivery deadline",
                     payload_digest=digest(entry.get("payload", {})))
        atomic(outbox / (old + ".json"), entry)
        claim = complete_claim(self.store, self.lock, run="new", request="new")
        self.store.accept(self.lock, PR, claim, [{"kind": "comment", "target": PR}])
        new = delivery_id(PR, 2, "comment", PR)
        self.lock.close()
        adapter = StubAdapter(self.root)
        self.store.drain(adapter)
        self.assertEqual(read(outbox / (old + ".json")), entry)
        self.assertFalse(self.store.has_receipt(new))
        child = python((BIN / "review-retry.py").read_text(), "--data", self.root, old,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out, err = child.communicate(timeout=30)
        self.assertEqual(child.returncode, 0, err)
        self.assertEqual(read(outbox / (old + ".json"))["failures"], 0)
        self.store.drain(adapter)
        self.store.drain(adapter)
        self.assertEqual(read(self.root / "receipts" / (old + ".json"))["state"], "superseded")
        self.assertEqual(read(self.root / "receipts" / (new + ".json"))["state"], "posted")
        child = python((BIN / "review-retry.py").read_text(), "--data", self.root, old,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(child.wait(timeout=30), 1)          # nothing left to retry

    def test_retiring_a_page_supersedes_its_debts_and_frees_the_comment(self):
        self.accept()
        outbox = self.root / "outbox"
        comment = delivery_id(PR, 1, "comment", PR)
        ident = delivery_id(PR, 1, "publish", "page:end/a")
        entry = read(outbox / (ident + ".json"))
        # failing, and backed off: retire is how it ends before the next retry
        entry.update(state="uncertain", failures=5, next_attempt=time.time() + 3600,
                     error="rsync failed: Unknown module")
        atomic(outbox / (ident + ".json"), entry)
        # the comment waits on the page, and a run-journal republish of the
        # same page is keyed by operation rather than generation
        waiting = read(outbox / (comment + ".json"))
        waiting["dependencies"] = [ident]
        atomic(outbox / (comment + ".json"), waiting)
        op = dict(entry, id=delivery_id(PR, "op", "publish", "page:end/a"), generation="op", gate="page")
        atomic(outbox / (op["id"] + ".json"), op)
        self.lock.close()
        self.assertFalse(self.store.drain(StubAdapter(self.root)) == [])
        self.assertTrue((outbox / (comment + ".json")).exists())
        child = python((BIN / "review-retire.py").read_text(), "--data", self.root,
                       "--reason", "module gone", "page:end/a", PR,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out, err = child.communicate(timeout=30)
        self.assertEqual(child.returncode, 0, err)
        for retired in (ident, op["id"]):
            receipt = read(self.root / "receipts" / (retired + ".json"))
            self.assertEqual((receipt["state"], receipt["reason"]), ("superseded", "module gone"))
            self.assertFalse((outbox / (retired + ".json")).exists())
        rows = read(self.root / "membership" / (digest("page:end/a") + ".json"))
        self.assertTrue(rows[PR]["removed"])
        lock = try_lock(self.store.locks, PR)
        with lock:
            self.store.rebuild(lock, PR)
        self.assertFalse((outbox / (ident + ".json")).exists())
        self.store.drain(StubAdapter(self.root))
        self.assertEqual(read(self.root / "receipts" / (comment + ".json"))["state"], "posted")
        # the next generation inherits page b, a mutable destination, but not
        # the retired page a
        with try_lock(self.store.locks, PR) as lock:
            claim = complete_claim(self.store, lock, run="new", request="new")
            self.store.accept(lock, PR, claim, [{"kind": "comment", "target": PR}])
        targets = [i["target"] for i in self.store.bundle(PR)["intents"] if i["kind"] == "publish"]
        self.assertEqual(targets, ["page:end/b"])

    def test_one_page_publish_settles_every_owed_publish_of_that_page(self):
        # every progress step of every PR on a page journals a publish of it;
        # the page renders whole, so one delivery answers them all
        target = "page:end/shared"
        outbox = self.root / "outbox"
        entries = []
        for n in range(1, 4):
            projection = dict(id=f"proj{n}", pr=f"pr:owner/repo#{n}", generation=f"op{n}", kind="projection",
                              target=target, gate="page", patches={f"pr:owner/repo#{n}": {"ticket": n + 1, "removed": False}},
                              state="owed", failures=0, next_attempt=0)
            publish = dict(id=f"pub{n}", pr=f"pr:owner/repo#{n}", generation=f"op{n}", kind="publish",
                           target=target, gate="page", dependencies=[f"proj{n}"], state="owed", failures=0, next_attempt=0)
            for entry in (projection, publish):
                atomic(outbox / (entry["id"] + ".json"), entry)
            entries.append(publish)
        # a publish whose projection has not merged must wait
        atomic(outbox / "pub9.json", dict(id="pub9", pr="pr:owner/repo#9", generation="op9", kind="publish",
                                          target=target, gate="page", dependencies=["proj9"], state="owed",
                                          failures=0, next_attempt=0))
        self.lock.close()
        adapter = StubAdapter(self.root)
        self.store.drain(adapter)
        for entry in entries:
            self.assertEqual(self.store.receipt_of(entry["id"])["state"], "published")
        delivered = [read(p)["entry"]["id"] for p in adapter.root.glob("*.json") if read(p)["entry"]["kind"] == "publish"]
        self.assertEqual(len(delivered), 1)
        self.assertTrue((outbox / "pub9.json").exists())
        self.assertFalse((self.root / "receipts" / "pub9.json").exists())

    def test_a_page_renders_once_for_the_owed_publishes_of_several_prs(self):
        self.accept()
        self.lock.close()
        other = "pr:owner/repo#2"
        with try_lock(self.store.locks, other) as lock:
            self.store.accept(lock, other, complete_claim(self.store, lock, pr=other), self.intents())
        adapter = StubAdapter(self.root)
        self.store.drain(adapter)
        renders = [read(p)["entry"]["target"] for p in adapter.root.glob("*.json")
                   if read(p)["entry"]["kind"] == "publish"]
        self.assertEqual(sorted(renders), ["page:end/a", "page:end/b"])
        for pr in (PR, other):
            receipts = [read(p) for p in (self.root / "receipts").glob("*.json")]
            self.assertTrue([r for r in receipts if r.get("pr") == pr and r.get("kind") == "comment"
                             and r["state"] == "posted"], pr)

    def test_a_bounded_pass_takes_projections_before_the_publishes_that_wait_on_them(self):
        target = "page:end/shared"
        outbox = self.root / "outbox"
        # ids chosen so every publish sorts before every projection by id alone
        for n in range(1, 6):
            atomic(outbox / f"zzz-proj{n}.json", dict(id=f"zzz-proj{n}", pr=f"pr:owner/repo#{n}", generation=f"op{n}",
                                                     kind="projection", target=target, gate="page",
                                                     patches={f"pr:owner/repo#{n}": {"ticket": n, "removed": False}},
                                                     state="owed", failures=0, next_attempt=0))
            atomic(outbox / f"aaa-pub{n}.json", dict(id=f"aaa-pub{n}", pr=f"pr:owner/repo#{n}", generation=f"op{n}",
                                                    kind="publish", target=target, gate="page",
                                                    dependencies=[f"zzz-proj{n}"], state="owed", failures=0, next_attempt=0))
        self.lock.close()
        self.store.drain(StubAdapter(self.root), limit=6)
        self.assertEqual(list((self.root / "outbox").glob("*.json")), [])

    def test_an_entry_removed_by_a_concurrent_drain_does_not_end_this_one(self):
        # read() answers None for a file that vanished between glob and read;
        # a null body is the same thing to the snapshot
        (self.root / "outbox").mkdir(exist_ok=True)
        (self.root / "outbox" / "gone.json").write_text("null")
        self.assertEqual(self.store.delivery_snapshot(), [])
        self.lock.close()
        self.store.drain(StubAdapter(self.root))

    def test_a_journal_is_fanned_out_at_once_and_forgotten_when_delivered(self):
        ident = self.store.journal("run", "discovery", PR, [
            {"kind": "projection", "target": "page:end/q", "gate": "page",
             "patches": {PR: {"ticket": 1, "removed": False}}}])
        projection = delivery_id(PR, ident, "projection", "page:end/q")
        self.assertTrue((self.root / "outbox" / (projection + ".json")).exists())
        self.lock.close()
        self.store.drain(StubAdapter(self.root))
        self.assertTrue((self.root / "receipts" / (projection + ".json")).exists())
        self.store.recover_slice()
        self.assertFalse((self.root / "operations" / (ident + ".json")).exists())

    def test_a_journal_a_dead_controller_never_fanned_out_is_recovered_by_the_drain(self):
        # the controller journalled a page operation and died before the
        # outbox entries existed; a publish elsewhere waits on its projection
        # the page is busy at journal time, so nothing is fanned out then
        holder = python("import sys,time; from review_lock import try_lock; l = try_lock(sys.argv[1], sys.argv[2]); "
                        "print('held', flush=True); time.sleep(30)", self.store.locks, "page:end/p",
                        stdout=subprocess.PIPE, text=True)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        ident = self.store.journal("run", "discovery", PR, [
            {"kind": "projection", "target": "page:end/p", "gate": "page",
             "patches": {PR: {"ticket": 1, "removed": False}}}])
        stop(holder)
        projection = delivery_id(PR, ident, "projection", "page:end/p")
        self.assertFalse((self.root / "outbox" / (projection + ".json")).exists())
        waiting = dict(id="waiting", pr=PR, generation=1, kind="publish", target="page:end/p",
                       dependencies=[projection], state="owed", failures=0, next_attempt=0)
        atomic(self.root / "outbox" / "waiting.json", waiting)
        self.lock.close()
        self.store.drain(StubAdapter(self.root))
        self.assertTrue((self.root / "outbox" / "waiting.json").exists())
        pending = self.store.recover_slice()
        self.assertFalse(pending)
        self.store.drain(StubAdapter(self.root))
        self.assertEqual(read(self.root / "receipts" / (projection + ".json"))["state"], "published")
        self.assertFalse((self.root / "outbox" / "waiting.json").exists())

    def test_a_page_row_keeps_only_what_the_page_needs(self):
        # a row once held the whole discovery candidate, diff and thread
        # included, and every projection rewrote megabytes of it
        page = "page:end/rows"
        self.lock.close()
        self.store.merge_membership(page, {PR: {"ticket": 1, "removed": False, "ci": {"state": "passing"},
                                                "candidate": {"diff": "x" * 100000}}})
        row = read(self.root / "membership" / (digest(page) + ".json"))[PR]
        self.assertNotIn("candidate", row)
        self.assertEqual(row["ci"], {"state": "passing"})

    def finish_with_reconciliation(self, claim):
        from review_schema import FILES, canned
        from review_store import mkdir
        results = {k: read(Path(claim["selected"][k]) / FILES[k]) for k in ("primary", "cold", "validation")}
        path = self.root / "attempt-fixtures" / str(claim["generation"]) / "reconciliation"
        mkdir(path)
        inputs = claim["inputs"]
        job = {k: inputs[k] for k in ("repository", "number", "node_id", "head", "base", "merge_base")}
        job.update(schema=1, run=claim["run"], job="reconciliation", attempt=str(path),
                   generation=claim["generation"], kind="reconciliation", input_digest=digest(inputs),
                   primary_ids=[], finding_ids=[], results=results)
        atomic(path / "job.json", job)
        atomic(path / "final.json", canned(job))
        atomic(path / "status.json", dict(job, state="terminal", exit=0, timed_out=False,
                                          aborted=False, result_status="complete", empty=True))
        claim["attempts"].append(str(path))
        claim["selected"]["reconciliation"] = str(path)
        self.store.save_claim(self.lock, PR, claim)
        return claim

    def test_a_later_claim_over_the_same_inputs_keeps_the_earlier_passes(self):
        from review_fixtures import candidate
        first = complete_claim(self.store, self.lock, run="first")
        first["status"] = "deferred"
        del first["selected"]["reconciliation"]
        self.store.save_claim(self.lock, PR, first)
        # a later run, same review inputs; its observation ticket differs
        second = self.store.allocate(self.lock, PR, "second", "request", dict(candidate(), observation=9))
        self.assertEqual(sorted(second["carried"]), ["cold", "primary", "validation"])
        self.assertEqual(second["selected"]["primary"], first["selected"]["primary"])
        self.assertNotIn("reconciliation", second["selected"])
        # it only needs its reconciliation, and acceptance takes the carried passes
        second = self.finish_with_reconciliation(second)
        self.assertEqual(sorted(self.store.selected(PR, second)), ["cold", "primary", "reconciliation", "validation"])

    def test_a_pass_written_for_missing_submodules_never_carries(self):
        from review_fixtures import candidate
        from review_inference import missing_result
        from review_schema import FILES
        first = complete_claim(self.store, self.lock, run="first")
        primary = Path(first["selected"]["primary"])
        job = read(primary / "job.json")
        atomic(primary / FILES["primary"], missing_result(job, [("modules/sub", "a" * 40, "https://github.com/O/sub")]))
        first["status"] = "deferred"
        del first["selected"]["reconciliation"]
        self.store.save_claim(self.lock, PR, first)
        second = self.store.allocate(self.lock, PR, "second", "request", candidate())
        # validation was made against that primary, so it goes too
        self.assertEqual(sorted(second.get("carried", {})), ["cold"])

    def test_passes_carry_only_within_one_presentation(self):
        from review_fixtures import candidate
        files = {"inputs": "json", "prompts": "v2-schema", "renderer": 1}
        first = complete_claim(self.store, self.lock, run="first", inputs=dict(candidate(), presentation=files))
        for attempt in first["selected"].values():     # a job copies its claim's inputs
            job = read(Path(attempt) / "job.json")
            atomic(Path(attempt) / "job.json", dict(job, presentation=files))
        first["status"] = "deferred"
        del first["selected"]["reconciliation"]
        self.store.save_claim(self.lock, PR, first)
        # another presentation: nothing carries, by design
        other = self.store.allocate(self.lock, PR, "second", "request", candidate())
        self.assertNotIn("carried", other)
        other["status"] = "deferred"
        self.store.save_claim(self.lock, PR, dict(other, inputs=first["inputs"], selected=first["selected"]))
        # the same presentation: they carry
        same = self.store.allocate(self.lock, PR, "third", "request", dict(candidate(), presentation=files))
        self.assertEqual(sorted(same["carried"]), ["cold", "primary", "validation"])

    def test_a_legacy_reuse_key_is_unchanged(self):
        from review_fixtures import candidate
        from review_store import review_key
        inputs = candidate()
        previous = inputs.get("previous_comment") or {}
        self.assertEqual(review_key(inputs), digest([[inputs.get(k) for k in REVIEW_FIELDS], digest(inputs.get("thread")),
                                                    previous.get("id"), previous.get("told_head")]))

    def test_nothing_carries_when_the_review_inputs_changed(self):
        from review_fixtures import candidate
        first = complete_claim(self.store, self.lock, run="first")
        first["status"] = "deferred"
        self.store.save_claim(self.lock, PR, first)
        moved = self.store.allocate(self.lock, PR, "second", "request", dict(candidate(), head="d" * 40))
        self.assertEqual(moved["selected"], {})
        self.assertNotIn("carried", moved)

    def test_a_carried_pass_that_no_longer_checks_out_is_refused_at_acceptance(self):
        from review_fixtures import candidate
        first = complete_claim(self.store, self.lock, run="first")
        first["status"] = "deferred"
        self.store.save_claim(self.lock, PR, first)
        second = self.finish_with_reconciliation(
            self.store.allocate(self.lock, PR, "second", "request", candidate()))
        status = Path(second["carried"]["cold"]) / "status.json"
        atomic(status, dict(read(status), exit=1))
        with self.assertRaises(ValueError):
            self.store.selected(PR, second)

    def test_validation_is_not_carried_without_its_primary(self):
        from review_fixtures import candidate
        first = complete_claim(self.store, self.lock, run="first")
        first["status"] = "deferred"
        status = Path(first["selected"]["primary"]) / "status.json"
        atomic(status, dict(read(status), exit=1))
        self.store.save_claim(self.lock, PR, first)
        second = self.store.allocate(self.lock, PR, "second", "request", candidate())
        # cold is independent and carries; validation was made against the
        # primary that failed, so neither comes across
        self.assertEqual(sorted(second.get("carried", {})), ["cold"])

    def test_receipt_wins_at_each_receipt_boundary(self):
        self.accept()
        entry = read(next((self.root / "outbox").glob("*.json")))
        for boundary in ("receipt_file", "receipt_rename", "receipt_fsync", "outbox_removed"):
            with self.subTest(boundary=boundary):
                receipt_path = self.root / "receipts" / (entry["id"] + ".json")
                if receipt_path.exists():
                    receipt_path.unlink()
                atomic(self.root / "outbox" / (entry["id"] + ".json"), entry)
                def crash(point):
                    if point == boundary:
                        raise Crash()
                self.store.crash = crash
                with self.assertRaises(Crash):
                    self.store.receipt(entry, "published")
                self.store.crash = lambda point: None
                self.store.recover_pr(self.lock, PR)
                self.assertEqual((self.root / "outbox" / (entry["id"] + ".json")).exists(), boundary == "receipt_file")

    def test_lost_response_reconciles_instead_of_repeating_effect(self):
        self.accept()
        self.lock.close()
        adapter = StubAdapter(self.root)
        def crash(point):
            if point == "remote_effect":
                raise Crash()
        self.store.crash = crash
        with self.assertRaises(Crash):
            self.store.drain(adapter)
        effects = list(adapter.root.glob("*.json"))
        self.assertEqual(len(effects), 1)
        first = effects[0].stat().st_mtime_ns
        self.store.crash = lambda point: None
        self.store.drain(adapter)
        self.assertEqual(effects[0].stat().st_mtime_ns, first)
        self.assertFalse(list((self.root / "outbox").glob("*.json")))

    def test_an_older_observation_arriving_late_never_overrides_a_newer_one(self):
        page = "page:end/latest"
        self.store.merge_membership(page, {PR: {"ticket": 10, "removed": False}})
        self.store.merge_membership(page, {PR: {"ticket": 12, "removed": False}})
        rows = self.store.merge_membership(page, {PR: {"ticket": 11, "removed": True}})
        self.assertFalse(rows[PR]["removed"])
        self.assertEqual(rows[PR]["ticket"], 12)

    def test_an_outcome_replaces_its_own_discovery_in_either_order(self):
        page = "page:end/progress"
        merge = lambda **patch: self.store.merge_membership(page, {PR: dict(removed=False, **patch)})[PR]
        merge(ticket=5, progress="discovery")
        self.assertEqual(merge(ticket=5, progress="deferred")["progress"], "deferred")
        # discovery of the same observation merged late does not regress it
        self.assertEqual(merge(ticket=5, progress="discovery")["progress"], "deferred")
        # a refresh of the same observation is an earlier step than its outcome
        self.assertEqual(merge(ticket=5, progress="refresh-5")["progress"], "deferred")
        # an older observation still changes nothing, whatever its step
        row = merge(ticket=4, progress="dropped", ci={"state": "failure"})
        self.assertEqual((row["ticket"], row["progress"], row.get("ci")), (5, "deferred", None))
        # equal ticket moves progress only, never removal
        self.assertFalse(self.store.merge_membership(page, {PR: {"ticket": 5, "removed": True,
                                                                 "progress": "x"}})[PR]["removed"])

    def test_rediscovery_keeps_the_last_outcome_of_a_listed_row(self):
        page = "page:end/progress"
        merge = lambda **patch: self.store.merge_membership(page, {PR: patch})[PR]
        merge(ticket=1, removed=False, progress="deferred")
        row = merge(ticket=2, removed=False, progress="discovery", ci={"state": "success"})
        self.assertEqual((row["ticket"], row["progress"], row["ci"]["state"]), (2, "deferred", "success"))
        self.assertEqual(merge(ticket=3, removed=False, progress="refresh-3")["progress"], "refresh-3")
        # a different outcome of the new observation replaces the kept one,
        # merged after its discovery or before it
        for first, second in (("discovery", "reused"), ("reused", "discovery")):
            page = "page:end/order-" + first
            merge = lambda **patch: self.store.merge_membership(page, {PR: patch})[PR]
            merge(ticket=1, removed=False, progress="deferred")
            merge(ticket=2, removed=False, progress=first)
            self.assertEqual(merge(ticket=2, removed=False, progress=second)["progress"], "reused")
        # a row that was removed starts again from discovery
        merge(ticket=4, removed=True, progress="dropped")
        self.assertEqual(merge(ticket=5, removed=False, progress="discovery")["progress"], "discovery")

    def test_a_lost_comment_response_is_reconciled_not_reposted(self):
        self.accept()
        self.lock.close()
        adapter = StubAdapter(self.root)
        def crash(point, state={}):
            if point == "remote_effect" and state.get("kind") == "comment":
                raise Crash()
        real_deliver = adapter.deliver
        posts = []
        def deliver(entry, deadline):
            crash.__defaults__[0]["kind"] = entry["kind"]
            if entry["kind"] == "comment":
                posts.append(entry["id"])
            return real_deliver(entry, deadline)
        adapter.deliver = deliver
        self.store.crash = crash
        with self.assertRaises(Crash):
            self.store.drain(adapter)
        comments = lambda: [p for p in adapter.root.glob("*.json") if read(p)["entry"]["kind"] == "comment"]
        self.assertEqual(len(comments()), 1)
        self.store.crash = lambda point: None
        self.store.drain(adapter)
        self.assertEqual(len(comments()), 1)
        self.assertEqual(len(posts), 1)        # reconciled, never delivered again
        receipt = [read(p) for p in (self.root / "receipts").glob("*.json") if read(p)["kind"] == "comment"]
        self.assertEqual([r["state"] for r in receipt], ["posted"])

    def test_an_upload_whose_receipt_was_lost_reaches_one_receipt(self):
        # the stub reconciles from its record; the production adapter
        # re-renders and re-uploads a page, which is idempotent
        self.accept()
        self.lock.close()
        adapter = StubAdapter(self.root)
        def crash(point):
            if point == "receipt_file":
                raise Crash()
        self.store.crash = crash
        with self.assertRaises(Crash):
            self.store.drain(adapter, limit=1)
        effects = list(adapter.root.glob("*.json"))
        self.assertEqual(len(effects), 1)
        stamp = effects[0].stat().st_mtime_ns
        self.store.crash = lambda point: None
        self.store.drain(adapter)
        self.assertEqual(effects[0].stat().st_mtime_ns, stamp)
        self.assertFalse(list((self.root / "outbox").glob("*.json")))

    def test_a_landing_render_does_not_settle_a_publish_whose_receipt_it_never_read(self):
        # a landing page waits on label pages' publishes, which settle under
        # other page locks: a receipt can be renamed into place after the
        # landing render read the directory, with an mtime from before it
        landing = "page:end/2026_10_04/devcall_pr_reviews.html"
        outbox, receipts = self.root / "outbox", self.root / "receipts"
        self.store.receipt(dict(id="label1", pr="pr:o/r#1", generation="op1", kind="publish",
                                target="page:end/2026_10_04/A/devcall_pr_reviews.html"), "published")
        for n in (1, 2):
            atomic(outbox / f"land{n}.json", dict(id=f"land{n}", pr=f"pr:o/r#{n}", generation=f"op{n}",
                                                  kind="publish", target=landing, gate="page", landing=True,
                                                  dependencies=[f"label{n}"], state="owed", failures=0,
                                                  next_attempt=0))
        self.lock.close()
        adapter = StubAdapter(self.root)
        real = adapter.deliver
        def deliver(entry, deadline):
            seen = [p.stem for p in receipts.glob("*.json")]
            result = real(entry, deadline)
            if entry["id"] == "land1":
                self.store.receipt(dict(id="label2", pr="pr:o/r#2", generation="op2", kind="publish",
                                        target="page:end/2026_10_04/B/devcall_pr_reviews.html"), "published")
                old = time.time() - 3600
                os.utime(receipts / "label2.json", (old, old))
            return dict(result, consumed=seen)
        adapter.deliver = deliver
        self.store.drain(adapter)
        self.store.drain(adapter)
        delivered = sorted(read(p)["entry"]["id"] for p in adapter.root.glob("*.json"))
        self.assertEqual(delivered, ["land1", "land2"])

    def test_coalescing_settles_only_what_was_ready_before_its_render(self):
        landing = "page:end/2026_10_04/devcall_pr_reviews.html"
        outbox, receipts = self.root / "outbox", self.root / "receipts"
        self.store.receipt(dict(id="label1", pr="pr:o/r#1", generation="op1", kind="publish",
                                target="page:end/2026_10_04/A/devcall_pr_reviews.html"), "published")
        for n in (1, 2, 3):
            atomic(outbox / f"land{n}.json", dict(id=f"land{n}", pr=f"pr:o/r#{n}", generation=f"op{n}",
                                                  kind="publish", target=landing, gate="page", landing=True,
                                                  dependencies=["label1" if n < 3 else "label3"], state="owed",
                                                  failures=0, next_attempt=0))
        self.lock.close()
        adapter = StubAdapter(self.root)
        real = adapter.current
        def current(entry, calls=[]):
            calls.append(1)
            if len(calls) == 2:
                # land3's dependency settles after the batch was chosen and
                # before the render; the stub page does not change with it
                self.store.receipt(dict(id="label3", pr="pr:o/r#3", generation="op3", kind="publish",
                                        target="page:end/2026_10_04/A/devcall_pr_reviews.html"), "published")
            return {"page_digest": "same"}
        adapter.current = current
        real_deliver = adapter.deliver
        adapter.deliver = lambda entry, deadline: dict(real_deliver(entry, deadline), page_digest="same")
        self.store.drain(adapter, limit=1)
        settled = self.receipted("land")
        self.assertEqual(settled, ["land1", "land2"])

    def receipted(self, prefix):
        """The ids with a receipt, in a file or in the ledger."""
        names = {p.stem for p in (self.root / "receipts").glob("*.json")}
        if (self.root / "receipts.db").exists():
            names |= {row[0] for row in self.store.ledger().execute("SELECT id FROM receipt")}
        return sorted(x for x in names if x.startswith(prefix))

    def shared_render(self, extra=()):
        """Owed publishes of one page an earlier upload already shows, and
        a stub that counts its renders."""
        import review_metrics
        page, outbox = "page:end/shared", self.root / "outbox"
        self.store.merge_membership(page, {PR: dict(ticket=1, removed=False)})
        self.store.receipt(dict(id="proj", pr=PR, generation="op", kind="projection", target=page), "published")
        for n in range(1, 4):
            atomic(outbox / f"pub{n}.json", dict(id=f"pub{n}", pr=f"pr:o/r#{n}", generation=f"op{n}",
                                                 kind="publish", target=page, gate="page", dependencies=["proj"],
                                                 state="owed", failures=0, next_attempt=0))
        for ident, changes in extra:
            atomic(outbox / f"{ident}.json", dict(read(outbox / "pub3.json"), id=ident, **changes))
        self.lock.close()
        adapter = StubAdapter(self.root)
        atomic(adapter.root / "confirmed" / (digest(page) + ".json"),
               dict(adapter.current({"target": page}), state="published", views={PR: "shown"}))
        renders = []
        real = adapter.current
        adapter.current = lambda entry: renders.append(entry["id"]) or real(entry)
        adapter.deliver = Mock(side_effect=AssertionError("no upload"))
        review_metrics._counts.clear()
        return adapter, renders, lambda what: review_metrics._counts.get("local/" + what, [0])[0]

    def test_one_render_settles_every_owed_publish_of_the_page_it_shows(self):
        adapter, renders, count = self.shared_render()
        self.store.drain(adapter, limit=1)
        self.assertEqual(len(renders), 1)
        self.assertEqual(self.receipted("pub"), ["pub1", "pub2", "pub3"])
        self.assertFalse(list((self.root / "outbox").glob("pub*.json")))
        self.assertEqual((count("publish settled by a render"), count("publish settled by a shared render")), (1, 2))
        # recorded under the page lock, as an upload's own settle is
        row = read(self.root / "membership" / (digest("page:end/shared") + ".json"))[PR]
        self.assertEqual(row["published"]["view"], "shown")

    def test_a_shared_render_settles_nothing_it_does_not_prove(self):
        adapter, renders, count = self.shared_render([
            ("zretained", dict(retained=True)),
            ("zelsewhere", dict(dest="other")),
            ("zlate", dict(dependencies=["late-proj"])),
            ("zwaiting", dict(dependencies=["never"]))])
        # a file whose id names another entry: its receipt would remove that one
        atomic(self.root / "outbox" / "zmisnamed.json", dict(read(self.root / "outbox" / "pub3.json"), id="zother"))
        atomic(self.root / "outbox" / "zshape.json", dict(read(self.root / "outbox" / "pub3.json"), id="zshape",
                                                          dependencies={}))
        adapter.destination_of = lambda entry: entry.get("dest")
        real = adapter.current
        def current(entry):
            # settles after the batch was frozen: the render may not show it
            self.store.receipt(dict(id="late-proj", pr=PR, generation="op", kind="projection",
                                    target=entry["target"]), "published")
            return real(entry)
        adapter.current = current
        self.store.drain(adapter, limit=1)
        self.assertEqual([x for x in self.receipted("") if x != "proj"],
                         ["late-proj", "pub1", "pub2", "pub3"])
        self.assertEqual(sorted(p.stem for p in (self.root / "outbox").glob("*.json")),
                         ["zelsewhere", "zlate", "zmisnamed", "zretained", "zshape", "zwaiting"])

    def test_a_render_that_shows_a_change_settles_no_batch(self):
        adapter, renders, count = self.shared_render()
        self.store.merge_membership("page:end/shared", {"pr:o/r#9": dict(ticket=1, removed=False)})
        adapter.deliver = lambda entry, deadline: (_ for _ in ()).throw(OSError("down"))
        self.store.drain(adapter, limit=1)
        self.assertFalse(self.receipted("pub"))
        self.assertEqual(count("publish settled by a shared render"), 0)

    def test_a_crash_midway_through_a_shared_render_leaves_each_entry_whole(self):
        adapter, renders, count = self.shared_render()
        removed = []
        def crash(point):
            if point == "outbox_removed":
                removed.append(1)
                if len(removed) == 2:
                    raise Crash()
        self.store.crash = crash
        with self.assertRaises(Crash):
            self.store.drain(adapter, limit=1)
        # the batch is receipted whole; an entry left behind is dropped, not sent
        self.assertEqual(self.receipted("pub"), ["pub1", "pub2", "pub3"])
        self.assertEqual(len(list((self.root / "outbox").glob("pub*.json"))), 1)
        self.store.crash = lambda point: None
        self.store.drain(adapter)
        self.assertEqual(list((self.root / "outbox").glob("pub*.json")), [])

    def test_a_failed_batch_settle_is_not_charged_to_the_settled_entry(self):
        adapter, renders, count = self.shared_render()
        self.store.receipts = Mock(side_effect=OSError("disk full"))
        self.store.drain(adapter, limit=1)
        self.assertEqual(self.receipted("pub"), ["pub1"])
        outbox = self.root / "outbox"
        self.assertEqual(sorted(p.stem for p in outbox.glob("pub*.json")), ["pub2", "pub3"])
        self.assertEqual([read(outbox / f"pub{n}.json")["failures"] for n in (2, 3)], [0, 0])

    def test_a_slow_batch_scan_leaves_the_entry_its_deadline(self):
        adapter, renders, count = self.shared_render([("z%d" % n, {}) for n in range(10)])
        # the page changed: the entry must upload after the scan
        self.store.merge_membership("page:end/shared", {"pr:o/r#9": dict(ticket=1, removed=False)})
        adapter.deliver = StubAdapter(self.root).deliver
        clock, real = [time.monotonic()], self.store.settled
        def settled(entry):
            clock[0] += 10
            return real(entry)
        self.store.settled = settled
        with patch("review_store.time.monotonic", lambda: clock[0]):
            self.store.drain(adapter, limit=1)
        self.assertTrue(self.store.has_receipt("pub1"))
        self.assertFalse((self.root / "outbox" / "pub1.json").exists())

    def test_a_shared_render_stops_settling_at_the_entry_deadline(self):
        adapter, renders, count = self.shared_render()
        real, late = time.monotonic, []
        current = adapter.current
        adapter.current = lambda entry: late.append(1) or current(entry)
        with patch("review_store.time.monotonic", lambda: real() + (3600 if late else 0)):
            self.store.drain(adapter, limit=1)
        self.assertEqual(self.receipted("pub"), ["pub1"])
        self.assertEqual(count("publish settled by a shared render"), 0)

    def test_last_worked_is_the_newest_generation_or_its_posting(self):
        self.assertIsNone(self.store.last_worked(PR))
        self.accept()
        promoted = self.store.last_worked(PR)
        self.assertGreater(promoted, time.time() - 60)
        self.lock.close()
        self.store.drain(StubAdapter(self.root))
        self.assertGreaterEqual(self.store.last_worked(PR), promoted)

    def test_the_followup_window_keeps_anything_pending_or_unknown(self):
        cutoff = time.time() + 60                      # everything counts as old
        self.assertTrue(self.store.in_followup_window(PR, cutoff))     # no record: kept
        self.accept()
        self.lock.close()
        self.store.drain(StubAdapter(self.root))
        self.assertFalse(self.store.in_followup_window(PR, cutoff))    # done with and old
        # a newer claim still unfinished keeps it
        with try_lock(self.store.locks, PR) as lock:
            self.store.allocate(lock, PR, "run2", "request2", candidate())
        self.assertTrue(self.store.in_followup_window(PR, cutoff))

    def test_a_review_deferred_before_any_claim_stays_in_the_window(self):
        cutoff = time.time() + 60
        self.accept()
        self.lock.close()
        self.store.drain(StubAdapter(self.root))
        self.assertFalse(self.store.in_followup_window(PR, cutoff))
        self.store.mark_pending(PR, "diff unavailable")
        self.assertTrue(self.store.in_followup_window(PR, cutoff))
        self.store.clear_pending(PR)
        self.assertFalse(self.store.in_followup_window(PR, cutoff))
        # a held comment keeps it too: a human may post it at any time
        current = self.store.current(PR)
        receipt = self.root / "receipts" / (delivery_id(PR, current["generation"], "comment", PR) + ".json")
        atomic(receipt, dict(read(receipt), state="held"))
        self.assertTrue(self.store.in_followup_window(PR, cutoff))

    def test_pass_failures_are_counted_per_head_in_the_pending_marker(self):
        self.assertIsNone(self.store.failures(PR))
        self.store.mark_pending(PR, "quota paused")
        self.assertIsNone(self.store.failures(PR))                  # not a failure of its own
        self.store.mark_pending(PR, "pass failed after retry", failed_head="a" * 40)
        first = self.store.failures(PR)
        self.assertEqual((first["head"], first["failures"]), ("a" * 40, 1))
        self.store.mark_pending(PR, "pass failed after retry", failed_head="a" * 40)
        self.assertEqual(self.store.failures(PR)["failures"], 2)
        # another deferral keeps the count and keeps the PR in the window
        self.store.mark_pending(PR, "aborted")
        self.assertEqual(self.store.failures(PR)["failures"], 2)
        self.assertEqual(read(self.store.pr_dir(PR) / "pending.json")["reason"], "aborted")
        self.assertTrue(self.store.in_followup_window(PR, time.time() + 60))
        # a new head starts again
        self.store.mark_pending(PR, "payload cleanup blocked", failed_head="d" * 40)
        self.assertEqual((self.store.failures(PR)["head"], self.store.failures(PR)["failures"]), ("d" * 40, 1))
        self.store.clear_pending(PR)
        self.assertIsNone(self.store.failures(PR))
        # a damaged marker counts as none and is replaced
        (self.store.pr_dir(PR) / "pending.json").write_text("{")
        self.assertIsNone(self.store.failures(PR))
        self.store.mark_pending(PR, "pass failed after retry", failed_head="d" * 40)
        self.assertEqual(self.store.failures(PR)["failures"], 1)

    def test_a_concurrent_pending_write_cannot_erase_a_failure(self):
        import threading
        self.store.clear_pending(PR)                                 # no directory yet: nothing to do
        writer = threading.Thread(target=self.store.mark_pending, args=(PR, "discovery error"))
        with self.store.marker(PR, create=True):
            writer.start()
            writer.join(0.3)
            self.assertTrue(writer.is_alive())                       # waits for the marker
            atomic(self.store.pr_dir(PR) / "pending.json",
                   dict(at=0, reason="pass failed after retry", head="a" * 40, failures=3, failed_at=1.0))
        writer.join(5)
        self.assertEqual(self.store.failures(PR)["failures"], 3)
        self.assertEqual(read(self.store.pr_dir(PR) / "pending.json")["reason"], "discovery error")
        clearer = threading.Thread(target=self.store.clear_pending, args=(PR,))
        with self.store.marker(PR):
            clearer.start()
            clearer.join(0.3)
            self.assertTrue(clearer.is_alive())
        clearer.join(5)
        self.assertIsNone(self.store.failures(PR))

    def test_recovery_skips_a_pr_unchanged_since_it_was_recovered(self):
        self.accept()
        self.lock.close()
        calls = []
        real = self.store.recover_pr
        self.store.recover_pr = lambda lock, pr: calls.append(pr) or real(lock, pr)
        self.store.recover()
        self.store.recover()
        self.assertEqual(len(calls), 1)
        claim = self.store.pr_dir(PR) / "claim.json"
        later = time.time() + 5
        os.utime(claim, (later, later))
        self.store.recover()
        self.assertEqual(len(calls), 2)

    def test_every_pr_is_rebuilt_at_least_every_revisit_period(self):
        self.accept()
        self.lock.close()
        calls = []
        real = self.store.recover_pr
        self.store.recover_pr = lambda lock, pr: calls.append(pr) or real(lock, pr)
        self.store.recover()
        with patch.object(Store, "RECOVERY_REVISIT", 0):
            self.store.recover()
        self.assertEqual(len(calls), 2)

    def test_compacted_receipts_are_found_wherever_they_live(self):
        self.accept()
        self.lock.close()
        self.store.drain(StubAdapter(self.root))
        files = sorted(p.stem for p in (self.root / "receipts").glob("*.json"))
        self.assertTrue(files)
        before = {i: self.store.receipt_of(i) for i in files}
        moved = self.store.compact_receipts(time.time() + 60)
        self.assertEqual(moved, len(files))
        self.assertEqual(list((self.root / "receipts").glob("*.json")), [])
        for ident, record in before.items():
            self.assertEqual(self.store.receipt_of(ident), record)
            self.assertTrue(Store(self.root).has_receipt(ident))
        # the time each was written survives, for the followup window
        for ident in files:
            self.assertIsNotNone(self.store.receipt_time(ident))
        # nothing owed comes back: recovery sees the receipts in the ledger
        self.store.recover()
        self.assertEqual(list((self.root / "outbox").glob("*.json")), [])
        self.assertFalse(self.store.has_receipt("never-written"))

    def test_the_landing_migration_reads_the_ledger_in_batches(self):
        def label(name):
            return "page:end/DevCallReviews/2026_10_01/%s/devcall_pr_reviews.html" % name
        def body(n, name, revision):
            return json.dumps(dict(id="r%05d" % n, pr=PR, generation="op", kind="publish", target=label(name),
                                   state="published", revision=revision, anchors=["pr-%d" % n]))
        db = self.store.ledger()
        with db:
            db.executemany("INSERT INTO receipt (id, body, written) VALUES (?, ?, 0)",
                           [("r%05d" % n, '{"id": "r%05d"}' % n) for n in range(2500)
                            if n not in (5, 1500, 2400)])
            db.executemany("INSERT INTO receipt (id, body, written) VALUES (?, ?, ?)",
                           [("r00005", body(5, "A", 1), 0), ("r01500", body(1500, "A", 3), 0),
                            ("r02400", body(2400, "B", 1), 0)])
        # the file wins over its ledger row
        atomic(self.root / "receipts" / "r02400.json", json.loads(body(2400, "B", 2)))
        out = subprocess.run([sys.executable, str(BIN / "review-landing-migrate.py"), "--data", str(self.root)],
                             capture_output=True, text=True, check=True).stdout
        self.assertIn("candidates 3 label dates 1 (1 with no index) entries written 2", out)
        index = self.root / "landing" / "end" / "2026_10_01"
        self.assertEqual(read(index / "A.json")["anchors"], ["pr-1500"])
        self.assertEqual(read(index / "B.json")["revision"], 2)

    def test_a_receipt_keeps_no_copy_of_the_page(self):
        entry = dict(id="pub", pr=PR, generation=1, kind="publish", target="page:test/p.html")
        atomic(self.root / "outbox" / "pub.json", entry)
        self.store.receipt(entry, "published", page_digest="d", revision=3, anchors=["a"],
                           sections=[{"pr": PR}], views={PR: {}}, consumed=["x"])
        stored = read(self.root / "receipts" / "pub.json")
        self.assertEqual(stored["revision"], 3)
        self.assertFalse({"sections", "views", "consumed", "anchors"} & set(stored))

    def test_slimming_old_receipts_keeps_their_times(self):
        entry = dict(id="old", pr=PR, generation=1, kind="publish", target="page:test/p.html")
        fat = dict(entry, state="published", page_digest="d", anchors=["a"], sections=["x" * 200000], views={},
                   consumed=[])
        atomic(self.root / "receipts" / "old.json", fat)
        atomic(self.root / "receipts" / "old2.json", dict(fat, id="old2"))
        atomic(self.root / "receipts" / "lean.json", dict(entry, id="lean", state="published"))
        for ident in ("old", "old2"):
            os.utime(self.root / "receipts" / (ident + ".json"), (1000, 1000))
        self.store.compact_receipts(time.time() + 60)
        atomic(self.root / "receipts" / "new.json", dict(fat, id="new"))
        os.utime(self.root / "receipts" / "new.json", (2000, 2000))

        def slim(*args):
            # one row per ledger batch, so the batching is exercised
            return subprocess.run([sys.executable, str(BIN / "review-slim-receipts.py"), "--data", str(self.root),
                                   "--batch", "1", *args], capture_output=True, text=True, check=True).stdout
        self.assertIn("ledger 2 files 1", slim("--dry-run"))
        self.assertEqual(Store(self.root).receipt_of("old"), fat)
        self.assertEqual(read(self.root / "receipts" / "new.json"), dict(fat, id="new"))
        # an idle reader, as the drain keeps, must not stop the space coming back
        reader = Store(self.root)
        reader.receipt_of("old")
        self.assertIn("ledger 2 files 1", slim("--vacuum"))
        self.assertLess((self.root / "receipts.db").stat().st_size, 100000)
        self.assertEqual((self.root / "receipts.db-wal").stat().st_size, 0)
        self.assertEqual(reader.receipt_of("old")["id"], "old")
        store = Store(self.root)
        for ident, when in (("old", 1000), ("old2", 1000), ("new", 2000)):
            record = store.receipt_of(ident)
            self.assertEqual(record, dict(entry, id=ident, state="published", page_digest="d", anchors=["a"]))
            self.assertEqual(store.receipt_time(ident), when)
        self.assertEqual(store.receipt_of("lean")["id"], "lean")
        self.assertEqual(list((self.root / "receipts").glob(".*")), [])
        # a second pass finds nothing to do
        self.assertIn("ledger 0 files 0", slim())
        # anchors go once the landing index holds them
        atomic(self.root / "landing" / ".migrated", dict(at=1))
        self.assertIn("ledger 2 files 1", slim())
        store = Store(self.root)
        for ident, when in (("old", 1000), ("old2", 1000), ("new", 2000)):
            self.assertEqual(store.receipt_of(ident), dict(entry, id=ident, state="published", page_digest="d"))
            self.assertEqual(store.receipt_time(ident), when)
        self.assertIn("ledger 0 files 0", slim())

    def test_slimming_waits_for_the_collector(self):
        import fcntl
        (self.root / "gc").mkdir(exist_ok=True)
        with open(self.root / "gc" / "collector.lock", "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            child = subprocess.Popen([sys.executable, str(BIN / "review-slim-receipts.py"), "--data", str(self.root)],
                                     stdout=subprocess.PIPE, text=True)
            time.sleep(1)
            self.assertIsNone(child.poll())
        self.assertIn("ledger 0 files 0", child.communicate(timeout=30)[0])

    def test_a_ledger_from_before_write_times_is_migrated(self):
        import sqlite3
        db = sqlite3.connect(str(self.root / "receipts.db"))
        db.execute("CREATE TABLE receipt (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
        db.execute("INSERT INTO receipt (id, body) VALUES ('old', '{\"id\": \"old\"}')")
        db.commit()
        db.close()
        store = Store(self.root)
        self.assertEqual(store.receipt_of("old"), {"id": "old"})
        self.assertIsNone(store.receipt_time("old"))
        self.assertEqual(store.compact_receipts(time.time() + 60), 0)

    def test_a_posting_time_survives_compaction(self):
        self.accept()
        self.lock.close()
        self.store.drain(StubAdapter(self.root))
        comment = delivery_id(PR, self.store.current(PR)["generation"], "comment", PR)
        posted = time.time() - 22 * 86400
        os.utime(self.root / "receipts" / (comment + ".json"), (posted, posted))
        generation = self.store.pr_dir(PR) / "generations" / str(self.store.current(PR)["generation"])
        os.utime(generation, (posted - 18 * 86400,) * 2)
        before = self.store.last_worked(PR)
        self.store.compact_receipts(time.time() + 60)
        self.assertAlmostEqual(Store(self.root).last_worked(PR), before, places=3)

    def test_a_bundle_is_verified_once_per_process(self):
        self.accept()
        self.lock.close()
        self.store.bundle(PR)
        generation = self.store.pr_dir(PR) / "generations" / str(self.store.current(PR)["generation"])
        evidence = generation / "bundle.json"
        evidence.write_bytes(evidence.read_bytes() + b" ")
        self.store.bundle(PR)                          # this process verified it already
        with self.assertRaises(ValueError):
            Store(self.root).bundle(PR)                # a new one checks again

    def test_one_bad_entry_never_stops_the_others(self):
        self.accept()
        self.lock.close()
        outbox = self.root / "outbox"
        (outbox / "garbage.json").write_text("{not json")
        atomic(outbox / "shapeless.json", ["not", "an", "entry"])
        atomic(outbox / "nokind.json", {"id": "nokind", "next_attempt": 0})
        adapter = StubAdapter(self.root)
        real = adapter.deliver
        def deliver(entry, deadline):
            if entry["kind"] == "comment":
                raise AttributeError("a bug in one delivery")
            return real(entry, deadline)
        adapter.deliver = deliver
        self.store.drain(adapter)
        receipts = [read(p)["kind"] for p in (self.root / "receipts").glob("*.json")]
        self.assertIn("publish", receipts)                    # the others went
        self.assertTrue((outbox / "garbage.json").exists())    # an unreadable entry is left alone
        def comment():
            return [read(p) for p in outbox.glob("*.json")
                    if p.name not in ("garbage.json", "shapeless.json", "nokind.json")
                    and read(p)["kind"] == "comment"][0]
        self.assertNotIn("quarantined", comment())             # held: the damage might be an earlier comment
        for name in ("garbage.json", "shapeless.json", "nokind.json"):
            (outbox / name).unlink()
        self.store.drain(adapter)
        comment = [comment()]
        self.assertEqual(comment[0]["quarantined"], 1)         # recorded on the one that failed
        self.assertEqual(comment[0]["failures"], 0)            # the ordinary budget is untouched
        self.assertIn("a bug in one delivery", comment[0]["error"])

    def test_malformed_dependencies_or_keys_never_block_selection(self):
        self.accept()
        self.lock.close()
        outbox = self.root / "outbox"
        for n, bad in enumerate([{"dependencies": [{}]}, {"dependencies": [17]}, {"pr": None}, {"pr": []}]):
            atomic(outbox / ("bad%d.json" % n), dict({"id": "bad%d" % n, "kind": "publish", "pr": PR,
                                                      "target": "page:end/a", "next_attempt": 0, "failures": 0},
                                                     **bad))
        selected = self.store.delivery_snapshot(limit=1000)
        self.assertFalse([x for x in selected if x["id"].startswith("bad")])
        self.store.drain(StubAdapter(self.root))
        kinds = [read(p)["kind"] for p in (self.root / "receipts").glob("*.json")]
        self.assertIn("publish", kinds)

    def test_unexpected_failures_never_exhaust_an_entry(self):
        self.accept()
        self.lock.close()
        adapter = StubAdapter(self.root)
        adapter.deliver = Mock(side_effect=AttributeError("bug"))
        outbox = self.root / "outbox"
        for _ in range(8):
            for p in outbox.glob("*.json"):
                e = read(p); e["next_attempt"] = 0; atomic(p, e)
            self.store.drain(adapter)
        self.assertTrue(all(read(p)["failures"] == 0 and read(p)["quarantined"] == 8
                            for p in outbox.glob("*.json")))
        self.assertEqual(len(self.store.delivery_snapshot(limit=100)), 0)     # backing off
        for p in outbox.glob("*.json"):
            e = read(p); e["next_attempt"] = 0; atomic(p, e)
        self.assertTrue(self.store.delivery_snapshot(limit=100))              # but never given up

    def test_a_due_dependency_is_never_crowded_out_by_its_dependents(self):
        self.lock.close()
        outbox = self.root / "outbox"
        # a retried projection due now, behind a hundred publishes waiting on it
        atomic(outbox / "proj.json", dict(id="proj", pr=PR, generation="op", kind="projection",
                                          target="page:end/a", gate="page", patches={PR: {"ticket": 1, "removed": False}},
                                          state="owed", failures=1, next_attempt=time.time() - 1))
        for n in range(100):
            atomic(outbox / ("pub%d.json" % n), dict(id="pub%03d" % n, pr=PR, generation="op%d" % n, kind="publish",
                                                    target="page:end/a", gate="page", dependencies=["proj"],
                                                    state="owed", failures=0, next_attempt=0))
        self.assertIn("proj", [x["id"] for x in self.store.delivery_snapshot(limit=100)])

    def test_an_invalid_lock_key_never_enters_selection(self):
        self.lock.close()
        atomic(self.root / "outbox" / "bad.json", dict(id="bad", pr="", kind="comment", target="x",
                                                       next_attempt=0, failures=0))
        atomic(self.root / "outbox" / "bad2.json", dict(id="bad2", pr=PR, kind="publish", gate="page",
                                                        target="page:bad", next_attempt=0, failures=0))
        self.assertEqual(self.store.delivery_snapshot(limit=10), [])

    def test_an_entry_gated_on_the_wrong_kind_of_key_never_enters_selection(self):
        self.lock.close()
        atomic(self.root / "outbox" / "bad.json", dict(id="bad", pr="permit:claude:255", kind="comment",
                                                       next_attempt=0, failures=0))
        atomic(self.root / "outbox" / "bad2.json", dict(id="bad2", pr=PR, kind="publish", gate="page",
                                                        target=PR, next_attempt=0, failures=0))
        self.assertEqual(self.store.delivery_snapshot(limit=10), [])

    def test_an_entry_whose_id_is_not_its_filename_never_enters_selection(self):
        self.lock.close()
        atomic(self.root / "outbox" / "one.json", dict(id="other", pr=PR, kind="comment",
                                                       next_attempt=0, failures=0))
        self.assertEqual(self.store.delivery_snapshot(limit=10), [])

    def test_a_damaged_recovery_cursor_entry_is_skipped(self):
        self.accept()
        self.lock.close()
        atomic(self.root / "drain-recovery.json", [None, 17, str(self.store.pr_dir(PR) / "claim.json")])
        self.store.recover_slice()

    def test_a_comment_waits_when_an_earlier_one_cannot_be_ordered(self):
        self.accept()
        self.lock.close()
        outbox = self.root / "outbox"
        comment = [read(p) for p in outbox.glob("*.json") if read(p)["kind"] == "comment"][0]
        atomic(outbox / "older.json", dict(id="older", pr=PR, kind="comment", generation="1",
                                           state="uncertain", next_attempt=time.time() + 3600, failures=0))
        self.store.drain(StubAdapter(self.root))
        self.assertFalse(self.store.has_receipt(comment["id"]))
        kinds = [read(p)["kind"] for p in (self.root / "receipts").glob("*.json")]
        self.assertIn("publish", kinds)                       # everything else still went
        atomic(outbox / "older.json", dict(id="older", kind="comment", generation=1,     # no pr
                                           state="uncertain", next_attempt=time.time() + 3600, failures=0))
        self.store.drain(StubAdapter(self.root))
        self.assertFalse(self.store.has_receipt(comment["id"]))
        atomic(outbox / "older.json", dict(id="older", pr=PR, kind="comment",           # owed, no generation
                                           state="owed", next_attempt=time.time() + 3600, failures=0))
        self.store.drain(StubAdapter(self.root))
        self.assertFalse(self.store.has_receipt(comment["id"]))

    def test_a_damaged_recovery_cache_is_rebuilt_not_fatal(self):
        self.accept()
        self.lock.close()
        (self.root / "recovered.json").write_text("[1, 2")
        self.store.recover()
        atomic(self.root / "recovered.json", {"anything": "short"})
        self.store.recover()
        (self.root / "drain-recovery.json").write_text("{broken")
        self.store.recover_slice()

    def test_a_failed_projection_holds_every_publish_of_its_page(self):
        self.lock.close()
        outbox = self.root / "outbox"
        atomic(outbox / "projb.json", dict(id="projb", pr=PR, generation="op", kind="projection",
                                           target="page:end/a", gate="page", patches={PR: {"ticket": 2}},
                                           state="owed", failures=0, next_attempt=0))
        atomic(outbox / "puba.json", dict(id="puba", pr="pr:owner/repo#2", generation="op", kind="publish",
                                          target="page:end/a", gate="page", state="owed", failures=0,
                                          next_attempt=0))
        atomic(outbox / "pubc.json", dict(id="pubc", pr="pr:owner/repo#2", generation="op", kind="publish",
                                          target="page:end/c", gate="page", state="owed", failures=0,
                                          next_attempt=0))
        for _ in range(2):                                     # this pass and the next
            for p in outbox.glob("*.json"):
                e = read(p); e["next_attempt"] = 0; atomic(p, e)
            self.store.drain(StubAdapter(self.root))
            self.assertFalse(self.store.has_receipt("puba"))   # same page: waits with the failed merge
        self.assertTrue(self.store.has_receipt("pubc"))        # another page goes

    def test_inherited_intents_drop_dead_waits_and_follow_the_new_projection(self):
        old = [{"kind": "projection", "target": "page:end/old", "patches": {PR: {"generation": 1}},
                "dependencies": ["ghost", "queued"]},
               {"kind": "publish", "target": "page:end/old",
                "dependencies": [delivery_id(PR, 1, "projection", "page:end/old")]},
               {"kind": "comment", "target": PR}]
        atomic(self.root / "outbox" / "queued.json", {"id": "queued"})
        self.store.accept(self.lock, PR, complete_claim(self.store, self.lock, run="r1"), old)
        claim = complete_claim(self.store, self.lock, run="r2", request="q2")
        self.store.accept(self.lock, PR, claim, [{"kind": "comment", "target": PR}])
        bundle = self.store.bundle(PR)
        self.assertEqual(bundle["generation"], 2)
        projection = [i for i in bundle["intents"] if i["kind"] == "projection"][0]
        publish = [i for i in bundle["intents"] if i["kind"] == "publish"][0]
        self.assertEqual(projection["dependencies"], ["queued"])            # the dead wait is gone
        self.assertEqual(projection["patches"][PR]["generation"], 2)
        self.assertEqual(publish["dependencies"], [projection["id"]])       # waits on its own generation
        # the recipe recovery replays holds the inherited intents as accepted
        self.assertEqual(len(self.store.claim(PR)["prepared"]), 3)

    def test_a_missing_dependency_is_never_treated_as_met(self):
        self.lock.close()
        atomic(self.root / "outbox" / "proj.json", dict(id="proj", pr=PR, generation="op", kind="projection",
                                                        target="page:end/a", gate="page",
                                                        dependencies=["never-journalled"],
                                                        patches={PR: {"ticket": 3, "removed": False}},
                                                        state="owed", failures=0, next_attempt=0))
        self.store.drain(StubAdapter(self.root))
        self.assertFalse(self.store.has_receipt("proj"))

    def test_tombstones_and_accepted_generation_are_independent(self):
        self.accept()
        page = "page:end/latest"
        self.store.merge_membership(page, {PR: {"ticket": 2, "removed": False, "generation": 1}})
        self.store.merge_membership(page, {PR: {"ticket": 4, "removed": True}})
        rows = self.store.merge_membership(page, {PR: {"ticket": 3, "removed": False, "generation": 1},
                                                        "pr:other/repo#2": {"ticket": 1, "removed": False}})
        self.assertTrue(rows[PR]["removed"])
        self.assertIn("pr:other/repo#2", rows)
        rows = self.store.merge_membership(page, {PR: {"ticket": 5, "removed": False}})
        self.assertEqual(rows[PR]["generation"], 1)
        with self.assertRaises(ValueError):
            self.store.merge_membership(page, {PR: {"generation": 2}})

    def test_delivery_ids_and_receipts_are_retained(self):
        self.assertEqual(delivery_id("pr:OWNER/REPO#01", 2, "comment", PR), delivery_id(PR, 2, "comment", PR))
        self.accept()
        self.lock.close()
        self.store.drain(StubAdapter(self.root))
        self.assertEqual(len(list((self.root / "receipts").glob("*.json"))), 3)
        self.store.recover()
        self.assertFalse(list((self.root / "outbox").glob("*.json")))

    def test_operation_journal_recovers_without_an_acceptance(self):
        ident = self.store.journal("run", "discovery", PR, [{"kind": "publish", "target": "page:end/a", "gate": "page"}])
        # the controller died between the journal and its fan-out
        for path in (self.root / "outbox").glob("*.json"):
            path.unlink()
        self.lock.close()
        self.store.recover()
        self.assertEqual(read(next((self.root / "outbox").glob("*.json")))["generation"], ident)
        self.store.drain(StubAdapter(self.root))
        self.assertEqual(len(list((self.root / "receipts").glob("*.json"))), 1)

    def test_evidence_is_persisted_before_promotion_even_after_a_crash(self):
        claim = complete_claim(self.store, self.lock)
        source = Path(claim["selected"]["primary"])
        result = read(source / "review.json")
        result["findings"] = [{"id": "primary:F1", "kind": "NOTE", "severity": "informational",
                               "claim": "fixture", "location": {"non_line_specific": True},
                               "status": "VERIFIED", "evidence": {"commands": [], "artifacts": ["proof.txt"], "configuration": "fixture"}}]
        atomic(source / "review.json", result)
        (source / "proof.txt").write_text("retained evidence")
        validation = Path(claim["selected"]["validation"])
        validation_job = read(validation / "job.json")
        validation_job.update(primary_result=result, primary_ids=["primary:F1"])
        atomic(validation / "job.json", validation_job)
        validation_result = read(validation / "validate.json")
        validation_result["outcomes"] = [{"id": "primary:F1", "outcome": "CONFIRM", "evidence": {"commands": [], "artifacts": [], "configuration": "fixture"}}]
        atomic(validation / "validate.json", validation_result)
        reconciliation = Path(claim["selected"]["reconciliation"])
        reconciliation_job = read(reconciliation / "job.json")
        reconciliation_job["results"].update(primary=result, validation=validation_result)
        reconciliation_job["finding_ids"] = ["primary:F1"]
        atomic(reconciliation / "job.json", reconciliation_job)
        final = read(reconciliation / "final.json")
        final["outcomes"] = [{"id": "primary:F1", "blocking": False, "actionable": False, "disposition": "retained", "rationale": "", "evidence": {"commands": [], "artifacts": [], "configuration": "fixture"}}]
        atomic(reconciliation / "final.json", final)
        def crash(point):
            if point == "evidence_file":
                raise Crash()
        self.store.crash = crash
        with self.assertRaises(Crash):
            self.store.accept(self.lock, PR, claim, self.intents())
        self.assertIsNone(self.store.current(PR))
        def crash_directory(point):
            if point == "evidence_fsync":
                raise Crash()
        self.store.crash = crash_directory
        with self.assertRaises(Crash):
            self.store.recover_pr(self.lock, PR)
        self.store.crash = lambda point: None
        self.store.recover_pr(self.lock, PR)
        proof = self.store.pr_dir(PR) / "generations/1/evidence/primary/proof.txt"
        self.assertEqual(proof.read_text(), "retained evidence")

    def cite(self, claim, artifact):
        """Make a complete claim's reconciliation cite this artifact."""
        path = Path(claim["selected"]["reconciliation"])
        job = read(path / "job.json")
        job.update(finding_ids=["previous:1:0"], previous_ids=["previous:1:0"])
        atomic(path / "job.json", job)
        final = read(path / "final.json")
        final["outcomes"] = [{"id": "previous:1:0", "blocking": False, "actionable": False, "disposition": "refuted",
                              "rationale": "fixture", "evidence": {"commands": [], "artifacts": [artifact],
                                                                   "configuration": "fixture"}}]
        atomic(path / "final.json", final)

    def test_a_prepared_claim_whose_evidence_is_gone_does_not_hold_its_pr(self):
        # ardupilot#35354: an accepted result cited a file of its worktree,
        # which was gone by promotion, and every recovery failed on it
        inputs = candidate()
        for n, artifact in enumerate(("wt/gone.lua", "scratch/gone.txt")):
            with self.subTest(artifact=artifact):
                claim = complete_claim(self.store, self.lock, run="run%d" % n, inputs=dict(inputs, head=str(n) * 40))
                self.cite(claim, artifact)
                self.store.save_claim(self.lock, PR, dict(claim, prepared=self.intents()))
                self.store.recover_pr(self.lock, PR)
                self.assertIsNone(self.store.current(PR))
                self.assertFalse(list((self.root / "outbox").glob("*.json")))      # the old review is not delivered
                self.assertFalse(list((self.store.pr_dir(PR) / "generations").glob(".bundle-*")))
        # the file coming back does not bring the dropped review back
        self.assertEqual(self.store.claim(PR)["status"], "deferred")
        gone = Path(claim["selected"]["reconciliation"]) / "scratch/gone.txt"
        gone.parent.mkdir()
        gone.write_text("back")
        self.store.recover_pr(self.lock, PR)
        self.assertIsNone(self.store.current(PR))
        newer = complete_claim(self.store, self.lock, run="later", inputs=dict(inputs, head="d" * 40))
        self.assertEqual(self.store.accept(self.lock, PR, newer, self.intents())["generation"], 3)

    def carried_cold(self):
        """A second claim that carried a cold pass citing proof.txt, and that file."""
        first = complete_claim(self.store, self.lock)
        path = Path(first["selected"]["cold"])
        result = read(path / "cold.json")
        result["findings"] = [{"id": "cold:F1", "kind": "NOTE", "severity": "low", "claim": "fixture",
                               "location": {"non_line_specific": True}, "status": "VERIFIED",
                               "evidence": {"commands": [], "artifacts": ["proof.txt"], "configuration": "fixture"}}]
        atomic(path / "cold.json", result)
        return first, path / "proof.txt"

    def test_a_pass_whose_evidence_is_gone_is_not_carried(self):
        first, proof = self.carried_cold()
        self.assertNotIn("cold", self.store.allocate(self.lock, PR, "later", "request", first["inputs"])["selected"])
        atomic(self.store.pr_dir(PR) / "claim.json", first)
        proof.write_text("here")
        self.assertIn("cold", self.store.allocate(self.lock, PR, "later", "request", first["inputs"])["selected"])

    def test_a_carried_pass_stays_good_once_taken(self):
        # its evidence may already be in a finished bundle awaiting promotion
        first, proof = self.carried_cold()
        proof.write_text("here")
        claim = self.store.allocate(self.lock, PR, "later", "request", first["inputs"])
        proof.unlink()
        self.assertTrue(self.store.carryable(claim["selected"]["cold"], "cold", claim["inputs"]))

    def test_an_io_error_is_not_missing_evidence(self):
        # it may pass, so the prepared review is kept for the next recovery
        claim = complete_claim(self.store, self.lock)
        self.cite(claim, "proof.txt")
        proof = Path(claim["selected"]["reconciliation"]) / "proof.txt"
        proof.write_text("kept")
        self.store.save_claim(self.lock, PR, dict(claim, prepared=self.intents()))
        real = Path.stat
        def failing(path, *args, **kwargs):
            if path.name == "proof.txt":
                raise OSError(errno.EIO, "I/O error")
            return real(path, *args, **kwargs)
        with patch.object(Path, "stat", failing), self.assertRaises(OSError):
            self.store.recover_pr(self.lock, PR)
        self.assertEqual(self.store.claim(PR)["status"], "active")
        self.store.recover_pr(self.lock, PR)
        self.assertEqual(self.store.current(PR)["generation"], 1)

    def test_one_artifact_cited_two_ways_is_kept_once(self):
        claim = complete_claim(self.store, self.lock)
        self.cite(claim, "proof.txt")
        path = Path(claim["selected"]["reconciliation"])
        final = read(path / "final.json")
        final["outcomes"][0]["evidence"]["artifacts"].append("./proof.txt")
        atomic(path / "final.json", final)
        (path / "proof.txt").write_text("kept")
        self.store.accept(self.lock, PR, claim, self.intents())
        self.assertEqual((self.store.pr_dir(PR) / "generations/1/evidence/reconciliation/proof.txt").read_text(), "kept")

    def test_allocation_crash_never_reuses_a_generation(self):
        from review_fixtures import candidate
        def crash(point):
            if point == "allocated":
                raise Crash()
        self.store.crash = crash
        with self.assertRaises(Crash):
            self.store.allocate(self.lock, PR, "run", "request", candidate())
        self.store.crash = lambda point: None
        self.store.recover_pr(self.lock, PR)
        self.assertIsNone(self.store.current(PR))
        claim = complete_claim(self.store, self.lock)
        self.assertEqual(claim["generation"], 2)

    def test_membership_crashes_replay_the_journal_and_preserve_tombstones(self):
        self.lock.close()
        page = "page:end/label"
        for boundary in ("membership_file", "membership_rename", "membership_fsync"):
            with self.subTest(boundary=boundary):
                store = Store(self.root / boundary)
                store.journal("run", "discovery", PR, [{"kind": "projection", "target": page, "gate": "page",
                                                        "patches": {PR: {"ticket": 1, "removed": False}}}])
                store.recover()
                def crash(point):
                    if point == boundary:
                        raise Crash()
                store.crash = crash
                with self.assertRaises(Crash):
                    store.drain(StubAdapter(store.root))
                store.crash = lambda point: None
                store.merge_membership(page, {PR: {"ticket": 2, "removed": True}})
                store.recover()
                store.drain(StubAdapter(store.root))
                rows = store.merge_membership(page, {})
                self.assertTrue(rows[PR]["removed"])
                self.assertFalse(list((store.root / "outbox").glob("*.json")))

    def test_sending_old_comment_is_reconciled_before_newer_comment(self):
        self.accept()
        old_id = delivery_id(PR, 1, "comment", PR)
        path = self.root / "outbox" / (old_id + ".json")
        old = read(path)
        old.update(state="uncertain", payload_digest="fixture")
        atomic(path, old)
        claim = complete_claim(self.store, self.lock, run="new", request="new")
        self.store.accept(self.lock, PR, claim, self.intents())
        self.assertTrue(path.exists())
        self.assertFalse((self.root / "receipts" / (old_id + ".json")).exists())
        self.lock.close()
        adapter = StubAdapter(self.root)
        for _ in range(3):
            self.store.drain(adapter)
        self.assertEqual(read(self.root / "receipts" / (old_id + ".json"))["state"], "superseded")
        self.assertFalse((adapter.root / (old_id + ".json")).exists())

    def test_failed_delivery_backs_off_to_hourly_without_end_and_contention_costs_none(self):
        self.accept()
        class Failure:
            def deliver(self, entry, deadline):
                raise OSError("offline")
            reconcile = deliver
        adapter = Failure()
        self.store.drain(adapter)
        self.assertTrue(all(read(p)["failures"] == 0 for p in (self.root / "outbox").glob("*.json")))
        self.lock.close()
        for _ in range(6):
            for path in (self.root / "outbox").glob("*.json"):
                entry = read(path)
                entry["next_attempt"] = 0
                atomic(path, entry)
            self.store.drain(adapter)
        # past five failures pages and board rows are still retried, at most
        # hourly; GitHub writes stop for a human
        for path in (self.root / "outbox").glob("*.json"):
            entry = read(path)
            if entry["kind"] in Store.RETRY_WITHOUT_END:
                self.assertEqual(entry["failures"], 6, entry["kind"])
                self.assertLessEqual(entry["next_attempt"], time.time() + 3600)
            else:
                self.assertEqual(entry["failures"], 5, entry["kind"])
        self.assertTrue({read(p)["kind"] for p in (self.root / "outbox").glob("*.json")} - Store.RETRY_WITHOUT_END)

    def test_drain_uses_a_finite_snapshot_and_count_budget(self):
        self.accept()
        self.lock.close()
        adapter = StubAdapter(self.root)
        self.store.drain(adapter, limit=1)
        self.assertEqual(len(list(adapter.root.glob("*.json"))), 1)
        self.store.drain(adapter, seconds=0)
        self.assertEqual(len(list(adapter.root.glob("*.json"))), 1)

    def page_updates(self, pages, count):
        """count undelivered projections, each with its publish, on each page."""
        for page in pages:
            for n in range(count):
                name = "%s-%03d" % (page[-1], n)
                common = dict(pr="pr:o/r#%d" % (n % 10 + 1), generation="op" + name, gate="page", target=page,
                              state="owed", failures=0, next_attempt=0, configuration={"large": "x" * 1000})
                atomic(self.root / "outbox" / ("j%s.json" % name), dict(
                    common, id="j" + name, kind="projection",
                    patches={common["pr"]: dict(ticket=n + 1, removed=False, progress="deferred")}))
                atomic(self.root / "outbox" / ("p%s.json" % name), dict(
                    common, id="p" + name, kind="publish", dependencies=["j" + name]))

    def test_reading_a_large_outbox_does_not_use_up_the_pass(self):
        self.page_updates(["page:end/a"], 3)
        self.lock.close()
        late, real, reading = [0], time.monotonic, self.store.outbox
        def outbox():
            late[0] += 390              # what one read of 130,000 entries took
            return reading()
        self.store.outbox = outbox
        with patch("review_store.time.monotonic", lambda: real() + late[0]):
            self.store.drain(StubAdapter(self.root), limit=1)
        self.assertTrue(list((self.root / "receipts").glob("*.json")))

    def test_a_reviews_deliveries_and_every_page_go_before_a_pages_backlog(self):
        self.page_updates(["page:end/a", "page:end/b", "page:end/c"], 40)
        atomic(self.root / "outbox" / "zcomment.json", dict(
            id="zcomment", pr=PR, generation=1, kind="comment", target=PR, state="owed", failures=0, next_attempt=0))
        chosen = self.store.delivery_snapshot(limit=7)
        self.assertEqual([x["id"][:2] for x in chosen], ["zc", "ja", "jb", "jc", "pa", "pb", "pc"])

    def test_comments_behind_one_in_flight_do_not_fill_the_batch(self):
        self.page_updates(["page:end/a"], 1)
        for n in range(1, 21):
            for generation, state in ((1, "uncertain"), (2, "owed")):
                atomic(self.root / "outbox" / ("c%d-%d.json" % (n, generation)), dict(
                    id="c%d-%d" % (n, generation), pr="pr:o/r#%d" % n, generation=generation, kind="comment",
                    target="pr:o/r#%d" % n, state=state, failures=5 if state == "uncertain" else 0, next_attempt=0))
        self.assertEqual([x["id"] for x in self.store.delivery_snapshot(limit=10)], ["ja-000", "pa-000"])
        # nor can a hundred that fail for any other reason keep the pages out
        for path in (self.root / "outbox").glob("c*-1.json"):
            unlink(path)
        self.assertIn("ja-000", [x["id"] for x in self.store.delivery_snapshot(limit=10)])

    def test_folded_projections_merge_in_the_order_observed(self):
        for name, ticket, progress in (("a", 2, "discovery"), ("b", 1, "deferred"), ("c", 3, "discovery")):
            atomic(self.root / "outbox" / (name + ".json"), dict(
                id=name, pr=PR, generation="op", kind="projection", gate="page", target="page:end/a", state="owed",
                failures=0, next_attempt=0, patches={PR: dict(ticket=ticket, removed=False, progress=progress)}))
        self.lock.close()
        self.store.drain(StubAdapter(self.root), limit=1)
        row = self.store.merge_membership("page:end/a", {})[PR]
        self.assertEqual((row["ticket"], row["progress"]), (3, "deferred"))

    def test_a_scan_of_a_large_outbox_stops_at_its_deadline(self):
        self.page_updates(["page:end/b"], 5)
        atomic(self.root / "outbox" / "z.json", dict(
            id="z", pr=PR, generation="op", kind="publish", gate="page", target="page:end/a", state="owed",
            failures=0, next_attempt=0))
        seen, real = [], self.store.outbox
        self.store.outbox = lambda: (seen.append(1) or x for x in real())
        self.assertEqual(self.store.page_batch(read(self.root / "outbox" / "z.json"), StubAdapter(self.root),
                                               time.monotonic() - 1), [])
        self.assertEqual(len(seen), 1)

    def test_a_retired_pr_leaves_the_pages_waiting_publish_to_the_others(self):
        self.page_updates(["page:end/a"], 2)
        rows = {"pr:o/r#%d" % n: dict(ticket=0, removed=False) for n in (1, 2)}
        self.store.merge_membership("page:end/a", rows)
        self.lock.close()
        def retire(pr):
            child = python((BIN / "review-retire.py").read_text(), "--data", self.root, "--reason", "gone",
                           "page:end/a", pr)
            self.assertEqual(child.wait(), 0)
            return sorted(p.stem for p in (self.root / "outbox").glob("*.json"))
        self.assertEqual(retire("pr:o/r#1"), ["ja-001", "pa-000", "pa-001"])
        # one about to join the page counts as on it
        atomic(self.root / "outbox" / "join.json", dict(read(self.root / "outbox" / "ja-001.json"), id="join", pr=PR))
        self.assertEqual(retire("pr:o/r#2"), ["join", "pa-000", "pa-001"])
        unlink(self.root / "outbox" / "join.json")
        # as does one whose projection is journalled but not yet queued
        atomic(self.root / "outbox" / "pjoin.json", dict(read(self.root / "outbox" / "pa-001.json"), id="pjoin",
                                                          pr=PR, dependencies=["not-yet-queued"]))
        self.assertEqual(retire("pr:o/r#2"), ["pjoin"])
        unlink(self.root / "outbox" / "pjoin.json")
        self.assertEqual(retire("pr:o/r#2"), [])

    def test_a_pages_backlog_is_delivered_by_one_write_and_one_upload(self):
        self.page_updates(["page:end/a"], 60)
        # merged out of order: a later removal stands, and one bad entry is only its own trouble
        atomic(self.root / "outbox" / "a-last.json", dict(
            read(self.root / "outbox" / "ja-000.json"), id="a-last",
            patches={"pr:o/r#1": dict(ticket=99, removed=True)}))
        atomic(self.root / "outbox" / "jbad.json", dict(
            read(self.root / "outbox" / "ja-000.json"), id="jbad", patches={PR: dict(ticket=1, removed=False, generation=7)}))
        self.lock.close()
        writes, uploads, adapter = [], [], StubAdapter(self.root)
        real, deliver = self.store.write_membership, adapter.deliver
        self.store.write_membership = lambda *args: writes.append(1) or real(*args)
        adapter.deliver = lambda entry, deadline: uploads.append(entry["id"]) or deliver(entry, deadline)
        self.store.drain(adapter)
        self.assertEqual(uploads, [])       # never without the one that failed
        self.assertEqual([p.stem for p in (self.root / "outbox").glob("j*.json")], ["jbad"])
        self.assertEqual(read(self.root / "outbox" / "jbad.json")["quarantined"], 1)
        self.assertEqual(len(writes), 1)
        rows = self.store.merge_membership("page:end/a", {})
        self.assertEqual((rows["pr:o/r#1"]["ticket"], rows["pr:o/r#1"]["removed"]), (99, True))
        self.assertEqual(rows["pr:o/r#10"]["ticket"], 60)
        # its publishes wait for the repair, as before, then share one upload
        unlink(self.root / "outbox" / "jbad.json")
        self.store.drain(adapter)
        self.assertEqual(len(uploads), 1)
        self.assertEqual(list((self.root / "outbox").glob("*.json")), [])

    def test_a_slow_scan_leaves_a_fold_time_to_merge_what_it_found(self):
        self.page_updates(["page:end/a"], 20)
        self.lock.close()
        late, real, reading = [0], time.monotonic, self.store.outbox
        def outbox():
            for item in reading():
                yield item
            late[0] += 100
        self.store.outbox = outbox
        with patch("review_store.time.monotonic", lambda: real() + late[0]):
            self.store.BATCH_SECONDS = 50
            self.store.drain(StubAdapter(self.root), limit=1)
        self.assertEqual(self.receipted("j"), ["ja-%03d" % n for n in range(20)])

    def test_a_ledger_that_cannot_be_written_never_strands_a_projection(self):
        self.page_updates(["page:end/a"], 3)
        self.lock.close()
        receipts, self.store.receipts = self.store.receipts, Mock(side_effect=OSError("ledger busy"))
        for _ in range(8):
            for path in (self.root / "outbox").glob("j*.json"):
                atomic(path, dict(read(path), next_attempt=0))
            self.store.drain(StubAdapter(self.root), limit=1)
        self.store.receipts = receipts
        for path in (self.root / "outbox").glob("j*.json"):
            atomic(path, dict(read(path), next_attempt=0))
        self.assertGreater(max(read(p)["failures"] for p in (self.root / "outbox").glob("j*.json")), 5)
        self.store.drain(StubAdapter(self.root))
        self.assertEqual(list((self.root / "outbox").glob("*.json")), [])

    def test_a_fold_takes_the_oldest_even_before_the_entry_selected(self):
        for name, ticket, progress in (("a", 3, "discovery"), ("b", 2, "deferred"), ("c", 1, "discovery")):
            atomic(self.root / "outbox" / (name + ".json"), dict(
                id=name, pr=PR, generation="op", kind="projection", gate="page", target="page:end/a", state="owed",
                failures=0, next_attempt=0, created=ticket,
                patches={PR: dict(ticket=ticket, removed=False, progress=progress)}))
        self.lock.close()
        self.store.FOLD = 2
        self.store.drain(StubAdapter(self.root), limit=1)
        self.assertEqual(self.receipted(""), ["b", "c"])
        self.store.drain(StubAdapter(self.root), limit=1)
        row = self.store.merge_membership("page:end/a", {})[PR]
        self.assertEqual((row["ticket"], row["progress"]), (3, "deferred"))

    def test_a_projection_a_fold_cannot_read_holds_its_page(self):
        self.page_updates(["page:end/a"], 3)
        self.lock.close()
        real = self.store._merge_membership
        def merge(lock, page, patches, *args, **kw):
            if "pr:o/r#2" in patches:
                raise OSError("input/output error")
            return real(lock, page, patches, *args, **kw)
        self.store._merge_membership = merge
        adapter = StubAdapter(self.root)
        adapter.deliver = Mock(side_effect=AssertionError("no upload"))
        self.store.drain(adapter)
        self.assertEqual(self.receipted(""), ["ja-000", "ja-002"])

    def test_a_settled_projection_a_crash_brought_back_does_not_hold_its_page(self):
        self.page_updates(["page:end/a"], 1)
        path = self.root / "outbox" / "ja-000.json"
        entry = dict(read(path), quarantined=2, failures=9)
        self.store.receipt(entry, "superseded")
        atomic(path, entry)
        self.assertEqual([x["id"] for x in self.store.delivery_snapshot()], ["pa-000"])
        self.assertEqual((self.store.held_pages, path.exists()), (set(), False))

    def test_publishes_of_held_pages_do_not_crowd_out_their_repairs(self):
        for n in range(10):
            page = "page:end/%d" % n
            common = dict(pr=PR, generation="op", gate="page", target=page, state="owed", failures=0)
            atomic(self.root / "outbox" / ("j%d.json" % n), dict(
                common, id="j%d" % n, kind="projection", quarantined=1, next_attempt=1,
                patches={PR: dict(ticket=1, removed=False)}))
            atomic(self.root / "outbox" / ("p%d.json" % n), dict(common, id="p%d" % n, kind="publish", next_attempt=0))
        self.assertEqual([x["kind"] for x in self.store.delivery_snapshot(limit=10)], ["projection"] * 10)

    def test_a_malformed_neighbour_does_not_quarantine_the_projection_folding(self):
        self.page_updates(["page:end/a"], 2)
        atomic(self.root / "outbox" / "jbad.json", dict(read(self.root / "outbox" / "ja-000.json"), id="jbad",
                                                         dependencies=[17]))
        self.lock.close()
        self.store.drain(StubAdapter(self.root))
        self.assertEqual(self.receipted("j"), ["ja-000", "ja-001"])

    def test_a_comment_wrongly_gated_on_a_page_does_not_stop_the_drain(self):
        self.page_updates(["page:end/a"], 1)
        atomic(self.root / "outbox" / "bad.json", dict(id="bad", kind="comment", gate="page", target="page:end/a",
                                                       state="uncertain", generation=1, failures=0, next_attempt=0))
        self.assertIn("ja-000", [x["id"] for x in self.store.delivery_snapshot()])

    def test_a_crash_between_folded_receipts_loses_no_projection(self):
        self.page_updates(["page:end/a"], 5)
        self.lock.close()
        receipts = []
        def crash(point):
            if point == "outbox_removed":
                receipts.append(point)
                if len(receipts) == 2:
                    raise Crash(point)
        self.store.crash = crash
        with self.assertRaises(Crash):
            self.store.drain(StubAdapter(self.root), limit=1)
        self.store = Store(self.root)
        self.assertEqual(len(self.store.merge_membership("page:end/a", {})), 5)
        self.store.drain(StubAdapter(self.root))
        self.assertEqual(list((self.root / "outbox").glob("*.json")), [])

    def test_the_outbox_is_held_light_and_read_again_only_when_changed(self):
        import review_store
        self.page_updates(["page:end/a"], 2)
        reads = []
        with patch.object(review_store, "read", lambda path, *args: reads.append(Path(path).stem) or read(path, *args)):
            entries = lambda: {p.stem: x for p, x, _ in self.store.outbox()}
            self.assertEqual(len(entries()), 4)
            self.assertFalse([x for x in entries().values() if set(x) & set(Store.HEAVY)])
            self.assertEqual(len(reads), 4)
            path = self.root / "outbox" / "pa-000.json"
            atomic(path, dict(read(path), failures=3))
            unlink(self.root / "outbox" / "pa-001.json")
            self.assertEqual(entries()["pa-000"]["failures"], 3)
            self.assertEqual((sorted(entries()), len(reads)), (["ja-000", "ja-001", "pa-000"], 5))
            path.write_text("{")
            self.assertEqual([p.stem for p, _, error in self.store.outbox() if error], ["pa-000"])

    def test_blocked_entries_do_not_fill_the_drains_snapshot(self):
        self.accept()
        self.lock.close()
        outbox = self.root / "outbox"
        ready = sorted(read(p)["id"] for p in outbox.glob("*.json")
                       if not read(p).get("dependencies"))
        self.assertTrue(ready)
        for i in range(5):
            blocked = dict(read(outbox / (ready[0] + ".json")), id="blocked%d" % i,
                           next_attempt=0, dependencies=["never-settles"])
            atomic(outbox / ("blocked%d.json" % i), blocked)
        snapshot = self.store.delivery_snapshot(limit=len(ready))
        self.assertEqual(sorted(x["id"] for x in snapshot), ready)

    def test_a_started_delivery_gets_its_own_minute_not_the_budgets_remainder(self):
        self.accept()
        self.lock.close()
        adapter = StubAdapter(self.root)
        seen = []
        real = adapter.deliver
        adapter.deliver = lambda entry, deadline: seen.append(deadline - time.monotonic()) or real(entry, deadline)
        self.store.drain(adapter, limit=1, seconds=0.5)
        self.assertEqual(len(seen), 1)
        self.assertGreater(seen[0], self.store.ENTRY_SECONDS - 5)
        self.assertFalse([x for x in (read(p) for p in (self.root / "outbox").glob("*.json"))
                          if x and x["failures"]])

    def test_changed_selected_pass_cannot_reuse_its_old_validation(self):
        claim = complete_claim(self.store, self.lock)
        path = Path(claim["selected"]["primary"]) / "review.json"
        result = read(path)
        result["clean"] = ["changed after validation"]
        atomic(path, result)
        reconciliation = Path(claim["selected"]["reconciliation"]) / "job.json"
        job = read(reconciliation)
        job["results"]["primary"] = result
        atomic(reconciliation, job)
        with self.assertRaises(ValueError):
            self.store.accept(self.lock, PR, claim, self.intents())

    def test_destination_gate_is_held_through_the_receipt(self):
        claim = complete_claim(self.store, self.lock)
        page = "page:end/a"
        self.store.accept(self.lock, PR, claim, [{"kind": "publish", "target": page}])
        self.lock.close()
        checks = []
        def check():
            child = python("import sys; from review_lock import try_lock; print(try_lock(sys.argv[1],sys.argv[2]) is None)",
                           self.store.locks, page, stdout=subprocess.PIPE, text=True)
            output, _ = child.communicate(timeout=5)
            checks.append(output.strip())
        class Adapter(StubAdapter):
            def deliver(self, entry, deadline):
                check()
                return super().deliver(entry, deadline)
        def receipt_boundary(point):
            if point == "receipt_fsync":
                check()
        self.store.crash = receipt_boundary
        self.store.drain(Adapter(self.root))
        self.assertEqual(checks, ["True", "True"])


if __name__ == "__main__":
    unittest.main()
