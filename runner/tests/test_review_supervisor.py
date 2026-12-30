#!/usr/bin/env python3
"""Bounded subprocess runs cover admission, retries, recovery and overlap."""
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import Mock, patch

from review_fixtures import BIN, PR, candidate, complete_claim, python, stop, until, workspace
from review_lock import try_lock
from review_store import Store, StubAdapter, atomic, delivery_id, read

SPEC = importlib.util.spec_from_file_location("review_supervisor", BIN / "review-supervisor.py")
SUPERVISOR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SUPERVISOR)


class ReviewSupervisor(unittest.TestCase):
    def setUp(self):
        self.root = workspace(self)
        self.store = Store(self.root)
        self.env = dict(os.environ, REVIEW_AI_STUB="1", REVIEW_GUARDIAN_PLAIN="1", PYTHONDONTWRITEBYTECODE="1")

    def start(self, name, candidates=None, admission=4, mode="candidates", resume=False, extra=()):
        directory = self.root / "runs" / name
        args = [sys.executable, str(BIN / "review-supervisor.py"), mode, "--data", str(self.root)]
        if resume:
            args += ["--resume", str(directory)]
        else:
            path = self.root / (name + "-candidates.json")
            atomic(path, candidates)
            args += ["--run", str(directory), "--candidates", str(path), "--admission", str(admission),
                     "--wall", "3", "--permit-timeout", "2"]
        log = self.root / (name + ("-resume" if resume else "") + ".log")
        with open(log, "wb") as stream:
            child = subprocess.Popen(args + list(extra), env=self.env, stdout=stream, stderr=stream)
        def cleanup():
            from review_guardian import cleanup_attempt
            atomic(directory / "abort.json", {"requested": True})
            stop(child)
            for path in (directory / "attempts").glob("*/job.json"):
                cleanup_attempt(path.parent, time.monotonic() + 3)
        self.addCleanup(cleanup)
        return child, directory, log

    def finish(self, child, directory, log):
        self.assertEqual(child.wait(timeout=20), 0, log.read_text())
        summary = read(directory / "summary.json")
        self.assertIsNotNone(summary, log.read_text())
        return summary

    def running(self, directory, count=1):
        def active():
            records = [read(p) for p in (directory / "attempts").glob("*/status.json")]
            return records if sum(x["state"] == "running" for x in records) >= count else None
        return until(self, active)

    def test_frozen_quota_blocks_inference_but_drains_accepted_delivery(self):
        from review_fixtures import complete_claim
        with try_lock(self.store.locks, PR) as lock:
            claim = complete_claim(self.store, lock)
            self.store.accept(lock, PR, claim, [dict(kind="publish", target="page:test/index.html", retained=True)])
        cfg = self.root / "configuration.json"
        atomic(cfg, {"quota": {"paused": True}})
        child, directory, log = self.start("quota", [candidate(2)], extra=["--config", str(cfg)])
        summary = self.finish(child, directory, log)
        self.assertEqual(summary["prs"]["pr:owner/repo#2"].get("reason"), "quota paused")
        # the dashboard takes both from here rather than from run.json
        self.assertEqual(summary["mode"], "candidates")
        self.assertEqual(summary["created"], read(directory / "run.json")["created"])
        self.assertFalse(list((directory / "attempts").glob("*/job.json")))
        self.assertTrue(list((self.root / "receipts").glob("*.json")))
        self.assertFalse(list((self.root / "outbox").glob("*.json")))

    def test_routing_is_rechecked_before_a_new_claim(self):
        from review_routing import DEFAULT
        site = self.root / "site"
        atomic(site / "etc/routing.json", DEFAULT)
        cfg = self.root / "configuration.json"
        atomic(cfg, {"routing_root": str(site)})
        child, directory, log = self.start("transferred", [candidate(destinations=["page:test/index.html"])], extra=["--config", str(cfg)])
        summary = self.finish(child, directory, log)
        self.assertEqual(summary["prs"][PR].get("reason"), "ownership transferred")
        self.assertEqual(self.store.pages.rows("page:test/index.html"), {})
        self.assertFalse(list((directory / "attempts").glob("*/job.json")))

    def test_paused_discovery_cannot_create_delivery_debt(self):
        from review_routing import DEFAULT
        site = self.root / "site"
        atomic(site / "etc/routing.json", dict(DEFAULT, repositories=["owner/repo"]))
        cfg = self.root / "configuration.json"
        atomic(cfg, {"routing_root": str(site)})
        with try_lock(self.store.locks, "pause"):
            child, directory, log = self.start("pause-projection", [candidate(destinations=["page:test/index.html"])],
                                               admission=.3, extra=["--config", str(cfg)])
            summary = self.finish(child, directory, log)
        self.assertEqual(summary["prs"][PR].get("reason"), "paused")
        self.assertEqual(self.store.pages.rows("page:test/index.html"), {})

    def test_imported_generation_is_retained_and_next_review_updates_its_page(self):
        from review_handoff import import_manifest
        pr = "pr:rsyncproject/rsync#1"
        target = "page:review/RsyncReviews/index.html"
        import_manifest(self.store, "rsyncproject/rsync",
                        {pr: dict(head="a" * 10, section='<section id="pr1">previous section</section>')}, target, {})
        row = dict(candidate(), repository="rsyncproject/rsync", head="d" * 40)
        child, directory, log = self.start("after-import", [row])
        summary = self.finish(child, directory, log)
        self.assertEqual(summary["prs"][pr]["review"], "accepted")
        chain = list(self.store.chain(pr))
        self.assertEqual([b["generation"] for b in chain], [1, 0])
        self.assertTrue(chain[-1]["legacy"])
        self.assertEqual(self.store.pages.rows(target)[pr]["generation"], 1)

    def test_four_pass_order_and_independent_delivery_tracks(self):
        child, directory, log = self.start("one", [candidate(post=True, stub={"primary": {"sleep": 0.3}, "cold": {"sleep": 0.7}})])
        self.running(directory, 2)
        summary = self.finish(child, directory, log)
        self.assertEqual(summary["prs"][PR]["review"], "accepted")
        self.assertEqual(self.store.current(PR)["generation"], 1)
        jobs = {read(p)["kind"]: read(p) for p in (directory / "attempts").glob("*/job.json")}
        self.assertEqual(set(jobs), set(SUPERVISOR.KINDS))
        self.assertLess(jobs["cold"]["registered"], jobs["validation"]["registered"])
        self.assertLess(jobs["validation"]["registered"], jobs["reconciliation"]["registered"])
        self.assertNotIn("primary_result", jobs["cold"])
        self.assertIn("primary_result", jobs["validation"])
        self.assertEqual(set(jobs["reconciliation"]["results"]), {"primary", "cold", "validation"})
        self.assertIn(summary["prs"][PR]["comment"], ("owed", "posted"))
        self.assertIn("delivery_deferred", summary)

    def test_busy_pr_does_not_hold_up_another_candidate(self):
        lock = try_lock(self.store.locks, PR)
        self.addCleanup(lock.close)
        child, directory, log = self.start("busy", [candidate(), candidate(2)], admission=1.5)
        summary = self.finish(child, directory, log)
        self.assertEqual(summary["prs"][PR]["review"], "deferred")
        self.assertEqual(summary["prs"][PR]["reason"], "PR busy")
        self.assertEqual(summary["prs"]["pr:owner/repo#2"]["review"], "accepted")

    def test_retry_keeps_generation_and_preserves_other_passes(self):
        child, directory, log = self.start("retry", [candidate(stub={"primary": [{"exit": 4}, {}]})])
        summary = self.finish(child, directory, log)
        self.assertEqual(summary["prs"][PR]["review"], "accepted")
        jobs = [read(p) for p in (directory / "attempts").glob("*/job.json")]
        self.assertEqual(sum(j["kind"] == "primary" for j in jobs), 2)
        self.assertEqual(sum(j["kind"] == "cold" for j in jobs), 1)
        self.assertEqual({j["generation"] for j in jobs}, {1})

    def test_failed_passes_back_off_later_runs_until_the_interval_passes(self):
        failing = candidate(stub={"primary": {"exit": 4}})
        child, directory, log = self.start("fail1", [failing])
        summary = self.finish(child, directory, log)
        self.assertEqual(summary["prs"][PR]["reason"], "pass failed after retry")
        record = self.store.failures(PR)
        self.assertEqual((record["head"], record["failures"]), ("a" * 40, 1))
        generation = self.store.claim(PR)["generation"]
        # within the interval: deferred before any claim, no passes started
        child, directory, log = self.start("fail2", [failing])
        summary = self.finish(child, directory, log)
        self.assertTrue(summary["prs"][PR]["reason"].startswith("failure backoff until "), summary["prs"][PR])
        self.assertTrue(summary["prs"][PR]["reason"].endswith(", 1 failure"))
        self.assertFalse(list((directory / "attempts").glob("*/job.json")))
        self.assertEqual(self.store.claim(PR)["generation"], generation)
        self.assertEqual(self.store.failures(PR)["failures"], 1)                 # the backoff is not a failure
        self.assertTrue(self.store.in_followup_window(PR, time.time() + 60))
        # after it: admitted, and an accepted review clears the record
        pending = self.store.pr_dir(PR) / "pending.json"
        atomic(pending, dict(read(pending), failed_at=time.time() - 3700))
        child, directory, log = self.start("fail3", [candidate()])
        summary = self.finish(child, directory, log)
        self.assertEqual(summary["prs"][PR]["review"], "accepted", log.read_text())
        self.assertIsNone(self.store.failures(PR))
        self.assertFalse(pending.exists())

    def test_a_filtered_codex_pass_is_retried_on_the_fallback_model(self):
        child, directory, log = self.start("refuse", [candidate(stub={"cold": [{"refuse": True}, {}]})])
        summary = self.finish(child, directory, log)
        self.assertEqual(summary["prs"][PR]["review"], "accepted", log.read_text())
        colds = sorted((read(p) for p in (directory / "attempts").glob("*/job.json") if read(p)["kind"] == "cold"),
                       key=lambda j: j["registered"])
        self.assertEqual([j.get("refused_before", False) for j in colds], [False, True])

    def test_a_filtered_pass_on_a_login_without_its_hardware_key_is_retried_on_the_fallback_model(self):
        child, directory, log = self.start("refusekey", [candidate(stub={"cold": [{"refuse": "hardware-key"}, {}]})])
        summary = self.finish(child, directory, log)
        self.assertEqual(summary["prs"][PR]["review"], "accepted", log.read_text())
        colds = sorted((read(p) for p in (directory / "attempts").glob("*/job.json") if read(p)["kind"] == "cold"),
                       key=lambda j: j["registered"])
        self.assertEqual([j.get("refused_before", False) for j in colds], [False, True])

    def test_an_incomplete_pass_is_accepted_on_its_last_try(self):
        # a PR too large to cover in one pass still gets a review, gaps named
        child, directory, log = self.start("partial", [candidate(stub={"cold": {"incomplete": True}})])
        summary = self.finish(child, directory, log)
        self.assertEqual(summary["prs"][PR]["review"], "accepted", log.read_text())
        colds = [p for p in (directory / "attempts").glob("*/job.json") if read(p)["kind"] == "cold"]
        self.assertEqual(len(colds), 2)

    def test_an_incomplete_reconciliation_is_never_accepted(self):
        child, directory, log = self.start("partialfinal", [candidate(stub={"reconciliation": {"incomplete": True}})])
        summary = self.finish(child, directory, log)
        self.assertEqual(summary["prs"][PR]["review"], "deferred")
        self.assertIsNone(self.store.current(PR))

    def test_a_pass_gets_more_time_on_a_larger_diff(self):
        self.assertEqual(SUPERVISOR.scaled_wall(1800, "x\n" * 500), 1800)
        self.assertEqual(SUPERVISOR.scaled_wall(1800, "x\n" * 20000), 3600)
        self.assertEqual(SUPERVISOR.scaled_wall(1800, "x\n" * 90000), 5400)
        self.assertEqual(SUPERVISOR.scaled_wall(1800, None), 1800)

    def test_a_rerun_of_a_deferred_pr_pays_only_for_what_was_left(self):
        child, directory, log = self.start("first", [candidate(stub={"reconciliation": {"invalid": True}})])
        summary = self.finish(child, directory, log)
        self.assertEqual(summary["prs"][PR]["review"], "deferred")
        pending = self.store.pr_dir(PR) / "pending.json"
        atomic(pending, dict(read(pending), failed_at=time.time() - 3700))     # backoff over
        child, again, log = self.start("second", [candidate()])
        summary = self.finish(child, again, log)
        self.assertEqual(summary["prs"][PR]["review"], "accepted", log.read_text())
        kinds = sorted(read(p)["kind"] for p in (again / "attempts").glob("*/job.json"))
        self.assertEqual(kinds, ["reconciliation"])
        self.assertEqual(summary["prs"][PR].get("carried"), ["cold", "primary", "validation"])

    def test_two_failures_defer_without_acceptance(self):
        child, directory, log = self.start("fail", [candidate(stub={"primary": {"invalid": True}})])
        summary = self.finish(child, directory, log)
        self.assertEqual(summary["prs"][PR]["review"], "deferred")
        self.assertIsNone(self.store.current(PR))
        jobs = [read(p) for p in (directory / "attempts").glob("*/job.json")]
        self.assertEqual(sum(j["kind"] == "primary" for j in jobs), 2)
        self.assertFalse(any(j["kind"] == "reconciliation" for j in jobs))

    def test_a_guardian_that_cannot_start_defers_the_pr_not_the_run(self):
        # cron without the user bus: systemd-run fails for every attempt
        shim = self.root / "shim"
        shim.mkdir()
        (shim / "systemd-run").write_text("#!/bin/sh\necho 'Failed to connect to user scope bus' >&2\nexit 1\n")
        (shim / "systemd-run").chmod(0o755)
        self.env = dict(self.env, PATH=str(shim) + os.pathsep + self.env["PATH"])
        del self.env["REVIEW_GUARDIAN_PLAIN"]
        child, directory, log = self.start("nobus", [candidate(), candidate(2)])
        summary = self.finish(child, directory, log)
        self.assertEqual({v["review"] for v in summary["prs"].values()}, {"deferred"})
        self.assertNotIn("Traceback", log.read_text())

    def test_prs_share_an_account_up_to_its_slot_cap(self):
        # four slots per account: two PRs' primaries run at the same time
        slow = {"primary": {"sleep": 1.5}}
        child, directory, log = self.start("shared", [candidate(stub=slow), candidate(2, stub=slow)], admission=60)
        records = self.running(directory, 3)
        self.assertGreaterEqual(sum(r["kind"] == "primary" and r["state"] == "running" for r in records), 2)
        summary = self.finish(child, directory, log)
        self.assertEqual({v["review"] for v in summary["prs"].values()}, {"accepted"})
        slots = {read(p).get("account_slot") for p in (directory / "attempts").glob("*/status.json")
                 if read(p)["kind"] == "primary"}
        self.assertEqual(len(slots), 2, slots)

    def test_passes_never_outnumber_the_permits_left_for_them(self):
        # pool 3 keeps slot 0 for finishing passes: at most two primaries or
        # colds at once, so none is launched only to wait out a permit
        # each pass outlasts the two second permit wait, inside the wall
        slow = {kind: {"sleep": 2.5} for kind in ("primary", "cold")}
        rows = [candidate(n, stub=slow) for n in (1, 2, 3)]
        child, directory, log = self.start("pool", rows, admission=60, extra=["--pool-size", "3"])
        summary = self.finish(child, directory, log)
        statuses = [read(p) for p in (directory / "attempts").glob("*/status.json")]
        self.assertEqual([s.get("error") for s in statuses if s.get("error")], [])
        self.assertEqual({v["review"] for v in summary["prs"].values()}, {"accepted"},
                         {k: (v["review"], v.get("reason")) for k, v in summary["prs"].items()})

    def test_another_runs_passes_hold_the_permits_it_waits_for(self):
        # a second run's controller cannot see the first's passes in its own
        # state; it probes the pool instead of launching into a full one
        slow = {kind: {"sleep": 2.5} for kind in ("primary", "cold")}
        first, first_dir, first_log = self.start("first", [candidate(n, stub=slow) for n in (1, 2)],
                                                 admission=60, extra=["--pool-size", "3"])
        self.running(first_dir, 4)
        second, second_dir, second_log = self.start("second", [candidate(n, stub=slow) for n in (3, 4)],
                                                    admission=60, extra=["--pool-size", "3"])
        self.finish(first, first_dir, first_log)
        self.finish(second, second_dir, second_log)
        statuses = [read(p) for p in (second_dir / "attempts").glob("*/status.json")]
        self.assertEqual([s.get("error") for s in statuses if s.get("error")], [])

    def test_a_held_exclusive_account_waits_instead_of_spending_tries(self):
        # two PRs, one exclusive account per provider: the second PR must wait
        # for the lease, not burn its two tries on account deadlines
        self.env["REVIEW_STUB_EXCLUSIVE"] = "1"
        slow = {kind: {"sleep": 1.5} for kind in ("primary", "cold")}
        child, directory, log = self.start("exclusive", [candidate(stub=slow), candidate(2, stub=slow)],
                                           admission=60, extra=["--permit-timeout", "1"])
        summary = self.finish(child, directory, log)
        self.assertEqual({v["review"] for v in summary["prs"].values()}, {"accepted"}, log.read_text())
        statuses = [read(p) for p in (directory / "attempts").glob("*/status.json")]
        # the second PR waits unlaunched; it does not churn attempts that
        # wait out the lease and prepare a worktree each time
        self.assertEqual([s.get("error") for s in statuses if s.get("error")], [])

    def test_resume_monitors_surviving_guardians_and_reuses_completed_passes(self):
        child, directory, log = self.start("resume", [candidate(stub={"primary": {"sleep": 0.6}, "cold": {"sleep": 0.6}})], admission=8)
        self.running(directory, 2)
        child.kill()
        child.wait(timeout=5)
        config = read(directory / "run.json")
        config["admission_deadline"] = time.time() - 1
        atomic(directory / "run.json", config)
        self.assertIsNone(try_lock(self.store.locks, PR))
        resumed, directory, log = self.start("resume", resume=True)
        summary = self.finish(resumed, directory, log)
        self.assertEqual(summary["prs"][PR]["review"], "accepted")
        self.assertEqual(len(list((directory / "attempts").glob("*/job.json"))), 4)
        self.assertEqual(self.store.claim(PR)["counter"], 1)

    def test_two_runs_overlap_one_pr_without_duplicate_review(self):
        first, first_dir, first_log = self.start("first", [candidate(stub={"primary": {"sleep": 0.4}})])
        self.running(first_dir)
        second, second_dir, second_log = self.start("second", [candidate(), candidate(2)], admission=8)
        a = self.finish(first, first_dir, first_log)
        b = self.finish(second, second_dir, second_log)
        self.assertEqual(a["prs"][PR]["review"], "accepted")
        self.assertEqual(b["prs"][PR]["review"], "reused")
        self.assertEqual(b["prs"]["pr:owner/repo#2"]["review"], "accepted")
        self.assertEqual(self.store.claim(PR)["counter"], 1)

    def test_run_lock_and_pause_probe(self):
        pause = try_lock(self.store.locks, "pause")
        self.addCleanup(pause.close)
        child, directory, log = self.start("pause", [candidate()], admission=0.4)
        summary = self.finish(child, directory, log)
        self.assertEqual(summary["prs"][PR]["reason"], "paused")
        self.assertFalse(list((directory / "attempts").glob("*/job.json")))
        pause.close()
        lock = try_lock(self.store.locks, "run:" + str(directory))
        self.addCleanup(lock.close)
        child, _, log = self.start("pause", resume=True)
        self.assertEqual(child.wait(timeout=5), 75, log.read_text())

    def test_reread_uses_fresh_head_and_pr_requests_force_once(self):
        child, directory, log = self.start("fresh", [candidate(live={"head": "d" * 40})], mode="pr")
        self.finish(child, directory, log)
        self.assertEqual(self.store.bundle(PR)["inputs"]["head"], "d" * 40)
        resumed, directory, log = self.start("fresh", resume=True)
        self.finish(resumed, directory, log)
        self.assertEqual(self.store.claim(PR)["counter"], 1)
        child, directory, log = self.start("new-request", [candidate(live={"head": "d" * 40})], mode="pr")
        self.finish(child, directory, log)
        self.assertEqual(self.store.claim(PR)["counter"], 2)

    def test_oldest_first_with_canonical_tie_breaker(self):
        candidates = [candidate(3), candidate(2), candidate(1)]
        candidates[0]["created_at"] = "2019-01-01"
        child, directory, log = self.start("ordered", candidates)
        self.finish(child, directory, log)
        ordered = read(directory / "run.json")["candidates"]
        self.assertEqual([c["number"] for c in ordered], [3, 1, 2])
        jobs = sorted([read(p) for p in (directory / "attempts").glob("*/job.json") if read(p)["kind"] == "primary"], key=lambda x: x["registered"])
        self.assertEqual([j["number"] for j in jobs], [3, 1, 2])

    def test_admission_refreshes_are_prefetched_together_and_expire(self):
        supervisor = SUPERVISOR.Supervisor.__new__(SUPERVISOR.Supervisor)
        supervisor.config = {"configuration": {"discovery_workers": 4}}
        supervisor.store = self.store
        supervisor.discovery = Mock()
        supervisor.discovery.refresh.side_effect = lambda c: dict(c, fresh=True)
        rows = [dict(candidate(n), pr="pr:owner/repo#%d" % n) for n in (1, 2, 3)]
        supervisor.prefetch(rows)
        self.assertEqual(supervisor.discovery.refresh.call_count, 3)
        self.assertTrue(supervisor.prefetched_refresh(rows[0]["pr"])["fresh"])
        # taken once; a second claim refreshes for itself
        self.assertIsNone(supervisor.prefetched_refresh(rows[0]["pr"]))
        # a stale prefetch is not used
        supervisor.prefetched[rows[1]["pr"]] = (time.monotonic() - 120, {"stale": True})
        self.assertIsNone(supervisor.prefetched_refresh(rows[1]["pr"]))
        # a PR another pass holds is not fetched while it waits: doing so
        # every minute spent the hourly GitHub budget
        holder = python("import sys,time; from review_lock import try_lock; l = try_lock(sys.argv[1], sys.argv[2]); "
                        "print('held', flush=True); time.sleep(30)", self.store.locks, "pr:owner/repo#5",
                        stdout=subprocess.PIPE, text=True)
        self.addCleanup(stop, holder)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        supervisor.discovery.refresh.reset_mock()
        supervisor.prefetch([dict(candidate(5), pr="pr:owner/repo#5")])
        supervisor.discovery.refresh.assert_not_called()
        # a failed prefetch leaves the claim to refresh and report
        supervisor.discovery.refresh.side_effect = OSError("gone")
        supervisor.prefetch([dict(candidate(4), pr="pr:owner/repo#4")])
        self.assertIsNone(supervisor.prefetched_refresh("pr:owner/repo#4"))

    def _bare_supervisor(self, deadline):
        supervisor = SUPERVISOR.Supervisor.__new__(SUPERVISOR.Supervisor)
        supervisor.config = {"configuration": {}, "stub": False, "admission_deadline": deadline}
        supervisor.store = self.store
        supervisor.directory = self.root / "run"
        supervisor.directory.mkdir(exist_ok=True)
        supervisor.states = {PR: {"review": "pending", "candidate": dict(candidate(), pr=PR)}}
        supervisor.owned, supervisor.next_claim, supervisor.backoff = {}, {}, {}
        return supervisor

    def test_a_legacy_run_claims_unchanged_inputs(self):
        supervisor = self._bare_supervisor(time.time() + 3600)
        self.assertNotIn("presentation", supervisor.inputs(dict(candidate(), pr=PR, stub={})))
        supervisor.config["configuration"]["presentation"] = {"inputs": "json", "prompts": "v1", "renderer": None}
        self.assertNotIn("presentation", supervisor.inputs(dict(candidate(), pr=PR)))

    def test_a_new_presentation_is_carried_in_claim_inputs(self):
        schema = {"inputs": "json", "prompts": "v2-schema", "renderer": 1}
        supervisor = self._bare_supervisor(time.time() + 3600)
        supervisor.config["configuration"]["presentation"] = schema
        self.assertEqual(supervisor.inputs(dict(candidate(), pr=PR))["presentation"], schema)

    def test_files_jobs_name_where_upstream_results_live(self):
        from review_fixtures import complete_claim
        from review_lock import try_lock
        for preset, expected in (("v3-files", True), ("legacy", False)):
            supervisor = self._bare_supervisor(time.time() + 3600)
            supervisor.config.update(stub=True, wall=60, pool_size=2, permit_timeout=1,
                                     wall_timeouts=dict(SUPERVISOR.WALL))
            supervisor.config["configuration"]["presentation"] = preset
            supervisor.states[PR]["attempts"] = {}
            supervisor.save = Mock()
            supervisor.children = []
            supervisor.run_id = str(supervisor.directory)
            supervisor.discovery = None
            lock = try_lock(self.store.locks, PR)
            self.addCleanup(lock.close)
            supervisor.owned[PR] = lock
            claim = complete_claim(self.store, lock)
            with patch.object(SUPERVISOR, "launch", Mock(return_value=None)), \
                    patch.dict(os.environ, GIT_CONFIG_GLOBAL="/etc/review-gitconfig", NODE_PATH="/npm/lib"):
                supervisor.start_attempt(dict(candidate(), pr=PR), "validation", claim)
            job = read(Path(claim["attempts"][-1]) / "job.json")
            # what a pass needs from the review environment travels in the job
            self.assertEqual((job["env"]["GIT_CONFIG_GLOBAL"], job["env"]["NODE_PATH"]),
                             ("/etc/review-gitconfig", "/npm/lib"))
            if expected:
                self.assertEqual(job["result_sources"], {"primary": claim["selected"]["primary"]})
            else:
                self.assertNotIn("result_sources", job)               # a legacy job is unchanged
            lock.close()

    def test_a_run_with_a_presentation_this_code_cannot_run_is_refused(self):
        supervisor = self._bare_supervisor(time.time() + 3600)
        supervisor.config.update(schema=1, data=str(self.store.root))
        supervisor.config["configuration"]["presentation"] = {"inputs": "files", "prompts": "v9", "renderer": 7}
        with self.assertRaises(ValueError):
            supervisor.initialize()             # resuming it
        with self.assertRaises(ValueError):
            SUPERVISOR.Supervisor(self.store.root, self.root / "new-run",
                                  configuration={"presentation": {"inputs": "nope", "prompts": "v1", "renderer": None},
                                                 "repos": {}})

    def test_damage_found_during_admission_defers_only_that_pr(self):
        supervisor = self._bare_supervisor(time.time() + 3600)
        supervisor.claim_candidate = Mock(side_effect=KeyError("request"))
        supervisor.admit(dict(candidate(), pr=PR))
        self.assertEqual(supervisor.states[PR]["review"], "deferred")
        self.assertTrue((self.store.pr_dir(PR) / "pending.json").exists())

    def test_a_closing_run_never_completes_without_the_marker(self):
        supervisor = self._bare_supervisor(time.time() + 3600)
        supervisor.claim_candidate = Mock(side_effect=KeyError("request"))
        supervisor.store = Mock(wraps=self.store)
        supervisor.store.mark_pending.side_effect = OSError("disk")
        supervisor.states[PR]["review"] = "claimed"                     # damage after it was claimed
        supervisor.admit(dict(candidate(), pr=PR))
        self.assertEqual(supervisor.states[PR]["review"], "pending")      # retried later
        self.assertGreater(supervisor.next_claim[PR], time.time())
        supervisor.config["admission_deadline"] = time.time() - 1
        with self.assertRaises(OSError):                                  # never complete owing it
            supervisor.admit(dict(candidate(), pr=PR))
        self.assertNotEqual(supervisor.states[PR]["review"], "deferred")

    def test_an_unfinished_run_behind_many_completed_ones_is_recovered(self):
        supervisor = SUPERVISOR.Supervisor.__new__(SUPERVISOR.Supervisor)
        supervisor.store = self.store
        supervisor.directory = self.root / "runs" / "zzz-mine"
        supervisor.children = []
        runs = []
        for n in range(150):
            d = self.root / "runs" / ("done-%03d" % n)
            d.mkdir(parents=True)
            atomic(d / "summary.json", {"state": "complete"})
            runs.append(str(d))
        unfinished = self.root / "runs" / "unfinished"
        unfinished.mkdir()
        runs.append(str(unfinished))
        supervisor.startup_runs, supervisor.startup_budget = runs, 100
        supervisor.startup_deadline = time.monotonic() + 60
        with patch.object(SUPERVISOR.subprocess, "Popen") as popen:
            supervisor.recover_controllers()
        self.assertEqual(popen.call_count, 1)
        self.assertEqual(supervisor.startup_budget, 99)     # completed runs cost nothing

    def test_invalid_routing_still_ends_the_run(self):
        supervisor = self._bare_supervisor(time.time() + 3600)
        supervisor.config["configuration"]["routing_root"] = str(self.root / "routing")
        supervisor.config["mode"] = "pr"
        (self.root / "routing").mkdir()
        with patch("review_routing.load", side_effect=ValueError("bad routing")):
            with self.assertRaises(SUPERVISOR.RoutingFatal):
                supervisor.admit(dict(candidate(), pr=PR))

    def test_a_rate_limited_claim_waits_for_the_reset_instead_of_deferring(self):
        from review_github import RateLimited
        supervisor = SUPERVISOR.Supervisor.__new__(SUPERVISOR.Supervisor)
        supervisor.config = {"configuration": {}, "stub": False}
        supervisor.store = self.store
        supervisor.states = {PR: {"review": "pending", "candidate": dict(candidate(), pr=PR)}}
        supervisor.owned, supervisor.next_claim, supervisor.backoff = {}, {}, {}
        supervisor.discovery = Mock()
        reset = time.time() + 600
        supervisor.discovery.refresh.side_effect = RateLimited("API rate limit exceeded", reset)
        supervisor.finish = Mock()
        supervisor.claim_candidate(dict(candidate(), pr=PR))
        supervisor.finish.assert_not_called()
        self.assertGreaterEqual(supervisor.next_claim[PR], reset)
        self.assertNotIn(PR, supervisor.owned)
        # the PR's lock was given back for whoever needs it next
        lock = try_lock(self.store.locks, PR)
        self.assertIsNotNone(lock)
        lock.close()

    def test_a_failing_discovery_is_retried_then_left_empty_not_fatal(self):
        supervisor = SUPERVISOR.Supervisor.__new__(SUPERVISOR.Supervisor)
        supervisor.config = {"phases": {}, "mode": "followup"}
        supervisor.observed = []
        supervisor.discovery = Mock()
        supervisor.discovery.discover.side_effect = [OSError("network is unreachable"), [], ]
        with patch.object(SUPERVISOR, "DISCOVERY_RETRY", 0):
            try:
                supervisor.discover_phase("initial")
            except (AttributeError, KeyError, TypeError):
                pass   # the bare supervisor lacks the rest of a phase's state
        self.assertEqual(supervisor.discovery.discover.call_count, 2)
        supervisor.config["phases"] = {}
        supervisor.discovery.discover.reset_mock()
        supervisor.discovery.discover.side_effect = OSError("network is unreachable")
        with patch.object(SUPERVISOR, "DISCOVERY_RETRY", 0):
            try:
                supervisor.discover_phase("initial")
            except (AttributeError, KeyError, TypeError):
                pass
        self.assertEqual(supervisor.discovery.discover.call_count, 3)

    def test_queued_settings_without_an_endpoint_never_use_the_drainers(self):
        from review_delivery import Delivery, delivery_settings
        drainer = Delivery(Store(self.root / "data"), None, {"endpoints": {"end": {"publish": "A", "url": "http://a"}}})
        entry = dict(id="x", pr=PR, generation="op", kind="publish", target="page:end/a.html",
                     configuration=delivery_settings({"repos": {}}))
        with self.assertRaises(OSError):
            drainer.deliver(entry, time.monotonic() + 5)

    def quiet_supervisor(self):
        supervisor = SUPERVISOR.Supervisor.__new__(SUPERVISOR.Supervisor)
        supervisor.store = Store(self.root / "data")
        supervisor.run_id = str(self.root / "run0")
        supervisor.owned, supervisor.observed = {}, []
        supervisor.config = {"stub": True, "mode": "followup", "phases": {}, "observation": 0,
                             "configuration": {"endpoints": {"end": {"publish": "A", "url": "http://a"}}}}
        return supervisor

    def sweep(self, supervisor, c, n, outcome, generation=None):
        """One run's discovery and outcome of a PR, then a drain; what was uploaded."""
        supervisor.run_id = str(self.root / ("run%d" % n))
        supervisor.project(dict(c, observation=n), "discovery")
        supervisor.project(dict(c, observation=n), outcome, generation)
        supervisor.record()
        pages = [p["page"] for p in supervisor.store.pages.owed()]
        supervisor.store.drain(StubAdapter(supervisor.store.root))
        return pages

    def test_only_what_changes_a_page_uploads_it(self):
        supervisor = self.quiet_supervisor()
        page, other = "page:end/a.html", "page:end/b.html"
        c = dict(candidate(), pr=PR, destinations=[page], ci={"state": "success", "at": "2026-10-04T01:00"})
        self.assertEqual(self.sweep(supervisor, c, 1, "deferred"), [page])
        # neither rediscovery, nor when CI was looked at, nor the same outcome
        c["ci"] = {"state": "success", "at": "2026-10-04T09:00"}
        self.assertEqual(self.sweep(supervisor, c, 2, "deferred"), [])
        self.assertEqual(supervisor.store.pages.rows(page)[PR]["ticket"], 2)
        self.assertEqual(self.sweep(supervisor, dict(c, ci={"state": "failure"}), 3, "deferred"), [page])
        self.assertEqual(self.sweep(supervisor, dict(c, ci={"state": "failure"}, destinations=[page, other]), 4, "deferred"),
                         [other])
        # a claim, then its review: each shown once
        with try_lock(supervisor.store.locks, PR) as lock:
            claim = complete_claim(supervisor.store, lock)
            self.assertEqual(self.sweep(supervisor, c, 5, "refresh-5"), [page])
            supervisor.store.accept(lock, PR, claim, [])
        self.assertEqual(self.sweep(supervisor, c, 6, "accepted", 1), [page, other])
        self.assertEqual(self.sweep(supervisor, c, 7, "accepted", 1), [])

    def test_a_new_outcome_after_rediscovery_is_shown(self):
        # through finish(): reused, then rediscovered and deferred without a
        # claim; then deferred by this run's own claim
        supervisor = self.quiet_supervisor()
        page = "page:end/a.html"
        def run(n, review, reason=None, claim=False):
            supervisor.run_id = str(self.root / ("run%d" % n))
            c = dict(candidate(), pr=PR, observation=n, destinations=[page])
            supervisor.config["candidates"] = [c]
            supervisor.states = {PR: {"candidate": c}}
            supervisor.project(c, "discovery")
            if claim:
                lock = try_lock(supervisor.store.locks, PR)
                supervisor.store.allocate(lock, PR, supervisor.run_id, "request", c)
                supervisor.owned[PR] = lock
                supervisor.project(c, "refresh-%d" % n)
            supervisor.finish(PR, review, reason)
            supervisor.record()
            if claim:
                lock.close()
            return supervisor.store.pages.rows(page)[PR]["progress"]
        self.assertEqual(run(1, "reused"), "reused")
        self.assertEqual(run(2, "deferred", "quota paused"), "deferred")
        self.assertEqual(run(3, "reused"), "reused")
        self.assertEqual(run(4, "deferred", "aborted", claim=True), "deferred")

    def test_notes_wait_out_a_short_pause_and_a_long_one_does_not_hold_the_run(self):
        from review_routing import DEFAULT
        supervisor = self.quiet_supervisor()
        atomic(self.root / "site/etc/routing.json", dict(DEFAULT, repositories=["owner/repo"]))
        supervisor.config["configuration"]["routing_root"] = str(self.root / "site")
        c = dict(candidate(), pr=PR, destinations=["page:end/a.html"])
        supervisor.project(c, "discovery")
        with patch.object(SUPERVISOR, "try_lock", return_value=None):
            supervisor.record()
            self.assertEqual(len(supervisor.observed), 1)
        supervisor.record()
        self.assertEqual((supervisor.observed, list(supervisor.store.pages.rows("page:end/a.html"))), ([], [PR]))
        supervisor.project(c, "deferred")
        with patch.object(SUPERVISOR, "acquire", return_value=None):
            supervisor.record(final=True)
        self.assertEqual(supervisor.observed, [])

    def test_a_review_queues_its_report_and_nothing_for_the_pages_listing_it(self):
        supervisor = self.quiet_supervisor()
        c = dict(candidate(), pr=PR, destinations=["page:end/a.html"], post=True)
        intents = supervisor.intents(c, 1)
        self.assertEqual([i["kind"] for i in intents if i.get("retained")], ["publish"])
        self.assertFalse([i for i in intents if i["kind"] in ("projection", "annotation")
                          or i["kind"] == "publish" and not i.get("retained")])
        comment = next(i for i in intents if i["kind"] == "comment")
        self.assertEqual(comment["dependencies"], [delivery_id(PR, 1, "publish", intents[0]["target"])])

    def test_a_controller_that_does_not_deliver_still_recovers(self):
        supervisor = SUPERVISOR.Supervisor.__new__(SUPERVISOR.Supervisor)
        supervisor.directory = self.root
        supervisor.store = Mock()
        supervisor.store.recover.return_value = None
        supervisor.store.last_recovered = 0
        supervisor.adapter = None
        supervisor.states = {}
        supervisor.config = {"configuration": {"controller_delivers": False}}
        supervisor.bounded_drain()
        supervisor.store.recover.assert_called_once()
        supervisor.store.drain.assert_not_called()
        supervisor.config = {"configuration": {}}       # older frozen runs still deliver
        supervisor.bounded_drain()
        supervisor.store.drain.assert_called_once()

    def test_a_pr_discovery_just_settled_is_not_read_again_at_admission(self):
        supervisor = SUPERVISOR.Supervisor.__new__(SUPERVISOR.Supervisor)
        fresh = dict(classification="REUSE", discovered_at=time.time())
        self.assertTrue(supervisor.settled_at_discovery(fresh))
        self.assertTrue(supervisor.settled_at_discovery(dict(fresh, classification="DROPPED")))
        # a PR going to review is always read again before its first pass
        self.assertFalse(supervisor.settled_at_discovery(dict(fresh, classification="REVIEW")))
        # and an old discovery read is not trusted
        self.assertFalse(supervisor.settled_at_discovery(dict(fresh, discovered_at=time.time() - 7200)))

    def test_finishing_marks_and_clears_pending_work(self):
        supervisor = SUPERVISOR.Supervisor.__new__(SUPERVISOR.Supervisor)
        supervisor.store = Mock()
        supervisor.states = {PR: {"review": "pending"}}
        supervisor.config = {"candidates": [], "configuration": {}}
        supervisor.owned = {}
        supervisor.finish(PR, "deferred", "quota paused")
        supervisor.store.mark_pending.assert_called_once_with(PR, "quota paused")
        supervisor.finish(PR, "dropped", "label removed")
        supervisor.store.clear_pending.assert_not_called()
        supervisor.finish(PR, "reused")
        supervisor.store.clear_pending.assert_called_once_with(PR)

    def test_save_reads_only_the_receipts_a_generation_names(self):
        supervisor = SUPERVISOR.Supervisor.__new__(SUPERVISOR.Supervisor)
        supervisor.store = Store(self.root / "data")
        generation = supervisor.store.pr_dir(PR) / "generations" / "1"
        atomic(generation / "bundle.json", {"intents": [{"id": "c1", "kind": "comment", "target": PR},
                                                        {"id": "a1", "kind": "annotation", "target": "x"}]})
        self.assertEqual(supervisor.generation_receipts(PR, 2), [])      # claimed, no bundle yet
        atomic(supervisor.store.pr_dir(PR) / "generations" / "2" / "bundle.json",
               {"intents": [{"id": "c2", "kind": "comment", "target": PR}]})
        atomic(supervisor.store.root / "receipts" / "c2.json", {"kind": "comment", "state": "held"})
        self.assertEqual(supervisor.generation_receipts(PR, 2), [{"kind": "comment", "state": "held"}])
        self.assertEqual(supervisor.generation_receipts(PR, 1), [])
        atomic(supervisor.store.root / "receipts" / "c1.json", {"kind": "comment", "state": "posted"})
        atomic(supervisor.store.root / "receipts" / "other.json", {"kind": "comment", "state": "posted"})
        self.assertEqual(supervisor.generation_receipts(PR, 1), [{"kind": "comment", "state": "posted"}])
        self.assertEqual(supervisor.generation_receipts(PR, None), [])

    def test_a_pr_reviewed_recently_waits_unless_named_or_due_at_a_call(self):
        import datetime
        supervisor = SUPERVISOR.Supervisor.__new__(SUPERVISOR.Supervisor)
        supervisor.store = Store(self.root / "data")
        supervisor.config = {"mode": "followup", "configuration": {"rereview_hours": 12}}
        c = dict(candidate(), pr=PR, destinations=[])
        self.assertFalse(supervisor.too_soon(PR, c))                   # never reviewed
        generation = supervisor.store.pr_dir(PR) / "generations" / "1"
        atomic(generation / "bundle.json", {"intents": []})
        atomic(supervisor.store.pr_dir(PR) / "current", {"generation": 1, "digest": "x"})
        self.assertFalse(supervisor.too_soon(PR, c))                   # no posted comment yet
        from review_store import delivery_id
        atomic(supervisor.store.root / "receipts" / (delivery_id(PR, 1, "comment", PR) + ".json"),
               {"state": "posted"})
        self.assertFalse(supervisor.too_soon(PR, c))                   # posted, board row not synced
        atomic(supervisor.store.root / "receipts" / (delivery_id(PR, 1, "board", "stub-board") + ".json"),
               {"state": "synced"})
        self.assertTrue(supervisor.too_soon(PR, c))                    # reviewed, posted and on the board
        self.assertFalse(supervisor.too_soon(PR, dict(c, mode="pr")))  # asked for by name
        self.assertFalse(supervisor.too_soon(PR, dict(c, mode="@someone")))  # an author review
        self.assertTrue(supervisor.too_soon(PR, dict(c, mode="AIReview")))   # a label sweep
        from zoneinfo import ZoneInfo
        today = datetime.datetime.now(ZoneInfo("Australia/Canberra")).date()
        tomorrow = (today + datetime.timedelta(days=1)).strftime("%Y_%m_%d")
        call = dict(c, destinations=["page:review/DevCallReviews/%s/DevCallEU/devcall_pr_reviews.html" % tomorrow])
        self.assertFalse(supervisor.too_soon(PR, call))                # due at a call
        later = (today + datetime.timedelta(days=5)).strftime("%Y_%m_%d")
        self.assertTrue(supervisor.too_soon(PR, dict(c, destinations=[
            "page:review/DevCallReviews/%s/DevCallEU/devcall_pr_reviews.html" % later])))
        old = time.time() - 13 * 3600
        os.utime(generation, (old, old))
        self.assertFalse(supervisor.too_soon(PR, c))                   # interval passed
        atomic(generation / "bundle.json", {"intents": [], "legacy": True})
        os.utime(generation, None)
        self.assertFalse(supervisor.too_soon(PR, c))                   # an imported review
        supervisor.config["configuration"]["rereview_hours"] = 0
        self.assertFalse(supervisor.too_soon(PR, c))

    def test_the_failure_backoff_doubles_caps_and_resets(self):
        import datetime
        from zoneinfo import ZoneInfo
        supervisor = SUPERVISOR.Supervisor.__new__(SUPERVISOR.Supervisor)
        supervisor.store = self.store
        supervisor.config = {"mode": "all", "configuration": {}}
        c = dict(candidate(), pr=PR, destinations=[])
        pending = self.store.pr_dir(PR) / "pending.json"
        def failed(count, ago):
            atomic(pending, dict(at=0, reason="x", head="a" * 40, failures=count, failed_at=time.time() - ago))
        self.assertIsNone(supervisor.backing_off(PR, c))                  # never failed
        for count, wait in ((1, 3600), (2, 7200), (3, 14400), (5, 57600), (6, 86400), (40, 86400)):
            failed(count, wait - 60)
            self.assertEqual(supervisor.backing_off(PR, c)[1], count)
            self.assertAlmostEqual(supervisor.backing_off(PR, c)[0], time.time() + 60, delta=5)
            failed(count, wait + 60)
            self.assertIsNone(supervisor.backing_off(PR, c), count)    # interval passed
        failed(3, 600)
        self.assertIsNotNone(supervisor.backing_off(PR, c))
        self.assertIsNone(supervisor.backing_off(PR, dict(c, head="d" * 40)))    # a new head
        self.assertIsNone(supervisor.backing_off(PR, dict(c, mode="pr")))        # asked for by name
        self.assertIsNotNone(supervisor.backing_off(PR, dict(c, mode="AIReview")))
        # due at a call today or tomorrow: an hour at most
        today = datetime.datetime.now(ZoneInfo("Australia/Canberra")).date()
        call = dict(c, destinations=["page:review/DevCallReviews/%s/DevCallTopic/devcall_pr_reviews.html"
                                     % (today + datetime.timedelta(days=1)).strftime("%Y_%m_%d")])
        failed(6, 1800)
        self.assertAlmostEqual(supervisor.backing_off(PR, call)[0], time.time() + 1800, delta=5)
        failed(6, 3700)
        self.assertIsNone(supervisor.backing_off(PR, call))
        self.assertIsNotNone(supervisor.backing_off(PR, c))
        # a new head's failure starts the count again
        supervisor.owned, supervisor.states = {}, {PR: {"review": "claimed", "candidate": dict(c, head="d" * 40)}}
        supervisor.config["candidates"] = []
        supervisor.project = Mock()
        supervisor.finish(PR, "deferred", "pass failed after retry")
        self.assertEqual((self.store.failures(PR)["head"], self.store.failures(PR)["failures"]), ("d" * 40, 1))
        supervisor.finish(PR, "deferred", "payload cleanup blocked")
        self.assertEqual(self.store.failures(PR)["failures"], 2)

    def test_only_a_prs_own_failures_count_towards_its_backoff(self):
        supervisor = SUPERVISOR.Supervisor.__new__(SUPERVISOR.Supervisor)
        supervisor.store = self.store
        supervisor.config = {"mode": "all", "configuration": {}, "candidates": []}
        supervisor.owned = {}
        supervisor.states = {PR: {"review": "claimed", "candidate": dict(candidate(), pr=PR)}}
        supervisor.project = Mock()
        for reason in ("quota paused", "aborted", "re-review interval", "ownership transferred",
                       "node id changed", "stored node id changed", "previous payload not empty"):
            supervisor.finish(PR, "deferred", reason)
            self.assertIsNone(self.store.failures(PR), reason)
        supervisor.finish(PR, "deferred", "pass failed after retry")
        self.assertEqual(self.store.failures(PR)["failures"], 1)
        supervisor.finish(PR, "deferred", "quota paused")                 # kept, not counted
        self.assertEqual(self.store.failures(PR)["failures"], 1)
        supervisor.finish(PR, "accepted")
        self.assertIsNone(self.store.failures(PR))

    def test_a_starved_pass_is_not_a_failure(self):
        supervisor = self._bare_supervisor(time.time() + 3600)
        supervisor.config["candidates"] = []
        supervisor.project = Mock()
        attempts = []
        for n in range(2):
            path = self.root / "starved" / str(n)
            atomic(path / "status.json", dict(state="terminal", empty=True, error=SUPERVISOR.STARVED[n]))
            attempts.append(str(path))
        lock = try_lock(self.store.locks, PR)
        self.addCleanup(lock.close)
        self.store.allocate(lock, PR, "run", "request", candidate())
        supervisor.owned[PR] = lock
        supervisor.states[PR].update(review="claimed", attempts={"primary": attempts})
        supervisor.account_free = Mock(return_value=False)              # launch nothing
        supervisor.advance(PR)
        self.assertEqual(supervisor.states[PR]["review"], "claimed")
        self.assertIsNone(self.store.failures(PR))

    def test_a_review_that_cannot_be_stored_defers_its_pr_alone(self):
        supervisor = self._bare_supervisor(time.time() + 3600)
        supervisor.project = Mock()
        lock = try_lock(self.store.locks, PR)
        self.addCleanup(lock.close)
        claim = complete_claim(self.store, lock)
        supervisor.owned[PR] = lock
        supervisor.states[PR].update(review="reconciling", attempts={}, candidate=dict(candidate(), pr=PR))
        supervisor.intents = Mock(return_value=[])
        with patch.object(self.store, "_promote", side_effect=ValueError("missing or external evidence")):
            supervisor.advance(PR)
        self.assertEqual(supervisor.states[PR]["review"], "deferred")
        self.assertIn("missing or external evidence", supervisor.states[PR]["reason"])
        self.assertNotIn(PR, supervisor.owned)
        self.assertTrue(lock.closed)
        self.assertIn("acceptance failed", read(self.store.pr_dir(PR) / "pending.json")["reason"])
        # the prepared claim is left for recovery to finish
        with try_lock(self.store.locks, PR) as again:
            self.assertEqual(self.store.claim(PR), dict(claim, prepared=[]))
            self.store.recover_pr(again, PR)
        self.assertEqual(self.store.current(PR)["generation"], 1)

    def test_an_unreadable_pointer_defers_its_pr_alone(self):
        for damage in ("{", '{"digest": "abc"}', "[1]", '{"generation": %d}'):
            with self.subTest(damage=damage):
                supervisor = self._bare_supervisor(time.time() + 3600)
                with try_lock(self.store.locks, PR) as lock:
                    claim = complete_claim(self.store, lock)
                    (self.store.pr_dir(PR) / "current").write_text(damage.replace("%d", str(claim["generation"])))
                    supervisor.owned[PR] = lock
                    supervisor.states[PR].update(review="reconciling", attempts={}, candidate=dict(candidate(), pr=PR))
                    supervisor.intents = Mock(return_value=[])
                    supervisor.advance(PR)
                self.assertEqual(supervisor.states[PR]["review"], "deferred")

    def test_a_review_stored_before_its_deliveries_failed_is_accepted(self):
        supervisor = self._bare_supervisor(time.time() + 3600)
        supervisor.project = Mock()
        lock = try_lock(self.store.locks, PR)
        self.addCleanup(lock.close)
        complete_claim(self.store, lock)
        supervisor.owned[PR] = lock
        supervisor.states[PR].update(review="reconciling", attempts={}, publish={}, candidate=dict(candidate(), pr=PR))
        supervisor.intents = Mock(return_value=[dict(kind="publish", target="page:end/a", retained=True)])
        with patch.object(self.store, "rebuild", side_effect=OSError("disk full")):
            supervisor.advance(PR)
        self.assertEqual(supervisor.states[PR]["review"], "accepted")
        self.assertEqual(supervisor.states[PR]["generation"], 1)
        self.assertFalse((self.store.pr_dir(PR) / "pending.json").exists())
        self.assertFalse(list((self.root / "outbox").glob("*.json")))
        self.store.recover()
        self.assertEqual(len(list((self.root / "outbox").glob("*.json"))), 1)

    def test_a_backed_off_pr_is_deferred_before_any_claim(self):
        supervisor = self._bare_supervisor(time.time() + 3600)
        supervisor.config.update(mode="all", request="request2", candidates=[])
        supervisor.project = Mock()
        supervisor.run_id = str(self.root / "run")
        c = dict(candidate(), pr=PR, destinations=[])
        supervisor.discovery = Mock()
        supervisor.discovery.refresh.side_effect = lambda x: dict(x)
        self.store.mark_pending(PR, "pass failed after retry", failed_head="a" * 40)
        self.store.mark_pending(PR, "pass failed after retry", failed_head="a" * 40)
        supervisor.claim_candidate(c)
        reason = supervisor.states[PR]["reason"]
        self.assertEqual(supervisor.states[PR]["review"], "deferred")
        self.assertRegex(reason, r"^failure backoff until (\w{3} )?\d\d:\d\d, 2 failures$")
        self.assertIsNone(self.store.claim(PR))                          # no claim, no attempts
        self.assertNotIn(PR, supervisor.owned)
        self.assertEqual(self.store.failures(PR)["failures"], 2)
        # asked for by name, it is claimed
        supervisor.states[PR] = {"review": "pending"}
        supervisor.claim_candidate(dict(c, mode="pr"))
        self.assertEqual(supervisor.states[PR]["review"], "claimed")
        self.assertIsNotNone(self.store.claim(PR))
        supervisor.owned.pop(PR).close()

    def test_the_loops_own_drain_is_short_while_prs_wait(self):
        supervisor = SUPERVISOR.Supervisor.__new__(SUPERVISOR.Supervisor)
        supervisor.directory = self.root
        supervisor.store = Mock()
        supervisor.store.recover.return_value = None
        supervisor.store.last_recovered = 0
        supervisor.adapter = None
        supervisor.states = {PR: {"review": "pending"}}
        supervisor.bounded_drain()
        self.assertLessEqual(supervisor.store.drain.call_args.kwargs["seconds"], supervisor.DRAIN_BUSY)
        supervisor.states = {PR: {"review": "accepted"}}
        supervisor.bounded_drain()
        self.assertGreater(supervisor.store.drain.call_args.kwargs["seconds"], supervisor.DRAIN_BUSY)

    def test_terminal_transition_between_poll_and_schedule_does_not_retry(self):
        supervisor = SUPERVISOR.Supervisor.__new__(SUPERVISOR.Supervisor)
        supervisor.directory = self.root
        supervisor.states = {PR: {"candidate": candidate(), "attempts": {"cold": ["unused"]}}}
        supervisor.store = Mock()
        supervisor.store.claim.return_value = {"selected": {"primary": "done"}}
        supervisor.attempt_state = Mock(side_effect=["live", "done"])
        supervisor.start_attempt = Mock()
        supervisor.advance(PR)
        self.assertEqual([call.args[1] for call in supervisor.start_attempt.call_args_list], ["validation"])


if __name__ == "__main__":
    unittest.main()
