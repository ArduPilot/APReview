"""Offline tests of the local skill, with temporary Git objects and no model calls."""
from argparse import Namespace
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "skills/localapreview/scripts"))
import review as local  # noqa: E402


class LocalAPReview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_local_diff_is_pinned_at_merge_base_and_ignores_edits(self):
        def git(*args):
            return subprocess.check_output(["git", "-C", self.root, *args], text=True).strip()

        git("init", "-q", "-b", "main")
        git("config", "user.name", "Tester")
        git("config", "user.email", "test@example.org")
        (self.root / "a").write_text("base\n")
        git("add", "a")
        git("commit", "-qm", "base")
        ancestor = git("rev-parse", "HEAD")
        git("switch", "-qc", "feature")
        (self.root / "a").write_text("change\n")
        git("commit", "-qam", "feature")
        git("switch", "-q", "main")
        (self.root / "a").write_text("upstream\n")
        git("commit", "-qam", "upstream")
        (self.root / "a").write_text("dirty\n")
        args = Namespace(pr=None, base="main", head="feature", title=None)
        with patch.object(local, "SUPER", self.root), patch.object(local.GitHub, "request",
                                                                  side_effect=AssertionError):
            facts, fresh = local.local_inputs(args)
            local.check_snapshot(facts, fresh())
            self.assertEqual(facts["merge_base"], ancestor)
            self.assertIn("+change", facts["diff"])
            self.assertNotIn("upstream", facts["diff"])
            self.assertEqual(facts["ci"]["state"], "unknown")
            self.assertEqual((self.root / "a").read_text(), "dirty\n")
            leaked = dict(login="AP-Review", body=f"head `{facts['head'][:10]}`")
            with self.assertRaisesRegex(ValueError, "verdict for this head"):
                local.check_snapshot(facts, {"thread": [leaked]})
            facts["diff"] += "wrong"
            with self.assertRaisesRegex(ValueError, "snapshot"):
                local.check_snapshot(facts, fresh())

    def test_blind_thread(self):
        comments = [dict(login="AP-Review", at="1", body="head `1111111111`"),
                    dict(login="author", at="2", body="fixed"),
                    dict(login="AP-Review", at="3", body="head `2222222222`"),
                    dict(login="author", at="4", body="response")]
        with patch.object(local.GitHub, "thread", return_value=comments):
            self.assertEqual(local.Context("2" * 40).thread(), comments[:2])
            self.assertEqual(local.Context("3" * 40).thread(), comments)

    def test_pr_context_with_unpublished_followup(self):
        old, new, target = "1" * 40, "2" * 40, "3" * 40
        meta = dict(base=dict(repo=dict(full_name=local.REPO), sha=target), head=dict(sha=old),
                    node_id="test", title="Original PR", user=dict(login="author"),
                    created_at="2026-01-01", draft=False, state="open")
        comments = [dict(kind="comment", login="AP-Review", id=10, at="1",
                         body=local.discovery.POST.MARKER + "\nhead `1111111111`\nverdict\nold bug")]
        args = Namespace(pr=123, head="feature", base=None, title=None)
        with patch.object(local, "resolve", side_effect=[new, "4" * 40]), \
             patch.object(local, "git", return_value="test"), \
             patch.object(local.discovery, "has_commit", return_value=True), \
             patch.object(local.GitHub, "request", return_value=meta), \
             patch.object(local.GitHub, "thread", return_value=comments), \
             patch.object(local.LocalDiscovery, "ci", return_value=dict(head=old, state="passing")):
            facts, fresh = local.local_inputs(args)
            self.assertEqual(facts["head"], new)
            self.assertEqual(facts["base"], target)
            self.assertEqual(facts["ci"], dict(head=new, state="unknown"))
            self.assertEqual(facts["previous_comment"]["findings"][0]["claim"], "old bug")
            self.assertEqual(fresh()["head"], "4" * 40)

    def test_one_slot_across_run_directories(self):
        def check_lock(*args):
            path = self.root / f".localapreview-{os.getuid()}" / "review.lock"
            with path.open("a") as other:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

        with patch.object(local, "passes", check_lock):
            for name in ("one", "two"):
                local.review(self.root / name, {}, None, {}, None)

    def test_interrupt_stops_service_before_cleanup(self):
        with patch.object(local.subprocess, "run", side_effect=[KeyboardInterrupt, None]) as run:
            with self.assertRaises(KeyboardInterrupt):
                local.run_limited(["codex"], self.root, {}, 30)
        start, stop = [call.args[0] for call in run.call_args_list]
        self.assertEqual(stop, ["systemctl", "--user", "stop", start[start.index("--unit") + 1]])

    def test_failed_cli_cannot_supply_a_result(self):
        def failed(cmd, path, env, timeout):
            job = json.loads((path / "job.json").read_text())
            local.save(path / "cold.json", local.schema.canned(job))
            return 1

        facts = dict(pr="local", number=0, node_id="test", repository=local.REPO, head="h",
                     base="b", merge_base="m", diff="patch", rules="rules")
        with patch.object(local, "checkout"), patch.object(local, "run_limited", failed):
            with self.assertRaisesRegex(RuntimeError, "cold exited 1"):
                local.passes(self.root, facts, lambda: {}, local.DEFAULTS, 30)
        self.assertFalse((self.root / "primary").exists())

    def test_reject_missing_or_ephemeral_evidence(self):
        job = dict.fromkeys(local.schema.IDENTITY, "test")
        job.update(kind="reconciliation", finding_ids=["previous:1:0"])
        result = local.schema.canned(job)
        (self.root / "wt").mkdir()
        (self.root / "wt" / "test").touch()
        (self.root / "alias").symlink_to("wt/test")
        for name in ("missing", "alias", "wt/test"):
            result["outcomes"][0]["evidence"]["artifacts"] = [name]
            local.save(self.root / "final.json", result)
            with self.assertRaisesRegex(ValueError, "missing or temporary|in the worktree"):
                local.checked_result(self.root, job)

    def test_independent_worktrees_coverage_and_retry(self):
        jobs = {}

        def execute(command, *, cwd, env, **kwargs):
            path = Path(env["REVIEW_JOB_DIR"])
            self.assertEqual(cwd, path / "wt")
            self.assertEqual(env["REVIEW_SCRATCH"], str(path / "scratch"))
            self.assertEqual(env["BUILDLOGS"], str(path / "buildlogs"))
            self.assertEqual(env["JOBS"], "2")
            self.assertEqual(env["REVIEW_HEAVY_SIZE"], "1")
            self.assertIn("Nice=19", command)
            self.assertIn("CPUQuota=180%", command)
            self.assertIn("RuntimeMaxSec=30", command)
            self.assertIn("--expand-environment=no", command)
            job = json.loads((path / "job.json").read_text())
            kind = job["kind"]
            self.assertIn(job["provider"], command)
            result = local.schema.canned(job)
            if kind == "primary" and kind not in jobs:
                result.update(status="incomplete", gaps=["interrupted"])
            jobs[kind] = job
            local.save(path / local.schema.FILES[kind], result)
            return subprocess.CompletedProcess(command, 0)

        facts = dict(pr="local", number=0, node_id="test", repository=local.REPO, head="h",
                     base="b", merge_base="m", diff="patch", rules="rules",
                     previous_comment={"findings": [{"id": "previous:11:0"}]})
        run = self.root / "run"
        run.mkdir()
        with patch.object(local, "checkout"), patch.object(local.subprocess, "run", execute):
            results = local.review(run, facts, lambda: {"head": "new"}, local.DEFAULTS, 30)
        self.assertTrue((run / "primary-first").is_dir())
        self.assertEqual(len({job["worktree"] for job in jobs.values()}), 4)
        self.assertNotIn("primary_result", jobs["cold"])
        self.assertEqual(jobs["validation"]["primary_result"], results["primary"])
        self.assertEqual(jobs["reconciliation"]["finding_ids"], ["previous:11:0"])
        self.assertEqual(jobs["reconciliation"]["fresh_snapshot"]["head"], "new")
        self.assertEqual(set(jobs["reconciliation"]["results"]), {"primary", "cold", "validation"})
        self.assertEqual(list(jobs), ["cold", "primary", "validation", "reconciliation"])


if __name__ == "__main__":
    unittest.main()
