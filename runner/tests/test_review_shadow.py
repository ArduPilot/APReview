import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))
spec = importlib.util.spec_from_file_location("review_shadow", BIN / "review-shadow.py")
shadow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(shadow)

BASE = os.path.join(os.environ.get("REVIEW_TEST_DIR", "/data/review"), "supervisor-tests")
os.makedirs(BASE, exist_ok=True)


class Candidates(unittest.TestCase):
    def setUp(self):
        self.data = Path(tempfile.mkdtemp(dir=BASE))
        patches = dict(DATA=self.data, SHADOW=self.data / "shadow", LEDGER=self.data / "shadow" / "ledger.jsonl")
        for name, value in patches.items():
            p = mock.patch.object(shadow, name, value)
            p.start()
            self.addCleanup(p.stop)
        (self.data / "shadow").mkdir()
        # a stand-in validator: a cold.json saying "bad" is invalid
        def read_result(path, job):
            value = json.loads(Path(path).read_text())
            if value == "bad":
                raise ValueError("invalid")
            return value
        p = mock.patch.object(shadow.review_schema, "read_result", read_result)
        p.start()
        self.addCleanup(p.stop)

    def attempt(self, name, age=0, result=None, state="terminal", **job):
        path = self.data / "runs" / "r" / "attempts" / name
        path.mkdir(parents=True)
        job = dict(dict(kind="cold", mode="AIReview", repository="ardupilot/ardupilot", pr="pr:ardupilot/ardupilot#" + name,
                        head="h" + name, reference_clone="/ref"), **job)
        (path / "job.json").write_text(json.dumps(job))
        (path / "status.json").write_text(json.dumps(dict(state=state)))
        (path / "cold.json").write_text(json.dumps(result if result is not None else {"findings": []}))
        then = time.time() - age
        os.utime(path / "job.json", (then, then))
        return path

    def names(self):
        return [a.name for a, _ in shadow.candidates()]

    def test_only_finished_valid_public_cold_passes_newest_first(self):
        self.attempt("1", age=600)
        self.attempt("2", age=60)
        self.attempt("primary", kind="primary")
        self.attempt("rsync", mode="rsync")
        self.attempt("rsyncpr", mode="pr", repository="RsyncProject/rsync")
        self.attempt("running", state="running")
        self.attempt("invalid", result="bad")
        self.attempt("old", age=shadow.HOURS * 3600 + 600)
        self.assertEqual(self.names(), ["2", "1"])

    def test_a_pr_head_already_shadowed_is_not_run_again(self):
        self.attempt("1")
        shadow.record(dict(pr="pr:ardupilot/ardupilot#1", head="h1"))
        self.assertEqual(self.names(), [])

    def test_a_chosen_attempt_runs_whatever_its_age_but_must_be_eligible(self):
        old = self.attempt("old", age=shadow.HOURS * 3600 + 600)
        shadow.record(dict(pr="pr:ardupilot/ardupilot#old", head="hold"))
        primary = self.attempt("primary", kind="primary")
        with mock.patch.object(shadow, "shadow", return_value={}) as run:
            self.assertEqual(shadow.run(str(primary)), 1)
            run.assert_not_called()
            self.assertEqual(shadow.run(str(old)), 0)
            self.assertEqual(run.call_args[0][0], old)

    def test_an_exhausted_quota_pauses_passes_until_its_reset(self):
        log = self.data / "payload.log"
        log.write_text('AGY_ERROR: {"status":"RESOURCE_EXHAUSTED"} Individual quota reached. Resets in 2h30m5s.\n')
        self.assertAlmostEqual(shadow.quota_reset(log), time.time() + 9005, delta=5)
        log.write_text('{"event":"result","result":{"status":"DONE"}}\n')
        self.assertIsNone(shadow.quota_reset(log))
        p = mock.patch.object(shadow, "PAUSE", self.data / "shadow" / "paused.json")
        p.start()
        self.addCleanup(p.stop)
        shadow.atomic(shadow.PAUSE, dict(until=time.time() + 600))
        self.attempt("1")
        with mock.patch.object(shadow, "shadow") as run:
            self.assertEqual(shadow.run(), 0)
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
