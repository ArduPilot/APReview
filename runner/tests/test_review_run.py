#!/usr/bin/env python3
"""A run's files hold its PRs' review inputs once, and only while it may need them."""
import copy
import json
import unittest

import review_fixtures  # noqa: F401  (the path to bin)
import review_run


class ReviewRun(unittest.TestCase):
    def config(self):
        own = {"repos": {"a": 1}}
        return {"configuration": own, "phases": {"labels": {"state": "admitted", "snapshots": {}}}, "candidates": [
            {"pr": "a", "diff": "x", "configuration": own}, {"pr": "b", "configuration": {"other": 1}}, {"pr": "c"}]}

    def test_what_is_read_back_is_what_was_written(self):
        config = self.config()
        before = copy.deepcopy(config)
        stored = json.loads(json.dumps(review_run.packed(config)))
        self.assertEqual(config, before)
        self.assertEqual(json.dumps(stored).count("repos"), 1)
        equal = {"configuration": {"wait": 120.0}, "candidates": [{"configuration": {"wait": 120}}]}
        self.assertEqual(repr(review_run.unpacked(review_run.packed(equal))), repr(equal | {"phases": {}}))
        self.assertEqual(review_run.unpacked(stored), before)
        # a record of the older kind, and none
        self.assertEqual(review_run.unpacked(copy.deepcopy(before)), before)
        self.assertIsNone(review_run.unpacked(None))

    def test_no_configuration_is_not_shared(self):
        config = {"configuration": {}, "candidates": [{"pr": "a", "configuration": {}}]}
        self.assertEqual(review_run.unpacked(review_run.packed(config))["candidates"], config["candidates"])


if __name__ == "__main__":
    unittest.main()
