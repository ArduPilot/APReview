#!/usr/bin/env python3
"""The pages that list PRs: state.db, its uploads, and the import into it."""
import datetime
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from review_fixtures import BIN, PR, complete_claim, workspace
from review_lock import try_lock
from review_pages import past
from review_store import Store, StubAdapter, atomic, delivery_id, digest, read

PAGE = "page:end/label"
OTHER = "pr:owner/repo#2"
SETTINGS = {"endpoints": {"end": {"publish": "/srv/", "url": "https://x/"}}}


class Crash(BaseException):
    pass


def dated(days=0, label="DevCallEU/"):
    day = datetime.date.today() + datetime.timedelta(days=days)
    return "page:end/DevCallReviews/%s/%sdevcall_pr_reviews.html" % (day.strftime("%Y_%m_%d"), label)


class PagesCase(unittest.TestCase):
    def setUp(self):
        self.root = workspace(self)
        self.store = Store(self.root)
        self.pages = self.store.pages
        self.adapter = StubAdapter(self.root)

    def see(self, page=PAGE, pr=PR, settings=SETTINGS, **patch):
        patch.setdefault("removed", False)
        self.assertEqual(self.pages.observe([(page, pr, patch, settings)]), [])
        return self.pages.rows(page)[pr]

    def accept(self, pr=PR, run="run", intents=()):
        with try_lock(self.store.locks, pr) as lock:
            claim = complete_claim(self.store, lock, run=run, request=run, pr=pr)
            return self.store.accept(lock, pr, claim, list(intents))["generation"]

    def owed(self):
        return [p["page"] for p in self.pages.owed()]

    def drain(self):
        return self.pages.drain(self.adapter, time.monotonic() + 60)

    def uploads(self):
        return sorted(read(p)["entry"]["target"] for p in self.adapter.root.glob("*.json"))


class Rows(PagesCase):
    def test_an_older_observation_arriving_late_never_overrides_a_newer_one(self):
        self.see(ticket=10)
        self.see(ticket=12)
        row = self.see(ticket=11, removed=True)
        self.assertEqual((row["removed"], row["ticket"]), (False, 12))

    def test_a_removed_pr_stays_removed(self):
        self.see(ticket=1)
        self.see(ticket=3, removed=True)
        self.assertTrue(self.see(ticket=2)["removed"])
        self.accept()
        self.assertTrue(self.pages.rows(PAGE)[PR]["removed"])
        self.assertFalse(self.see(ticket=4)["removed"])
        self.assertEqual(self.pages.rows(PAGE)[PR]["generation"], 1)

    def test_an_outcome_replaces_its_own_discovery_in_either_order(self):
        self.see(ticket=5, progress="discovery")
        self.assertEqual(self.see(ticket=5, progress="deferred")["progress"], "deferred")
        self.assertEqual(self.see(ticket=5, progress="discovery")["progress"], "deferred")
        self.assertEqual(self.see(ticket=5, progress="refresh-5")["progress"], "deferred")
        row = self.see(ticket=4, progress="dropped", ci={"state": "failure"})
        self.assertEqual((row["ticket"], row["progress"], row.get("ci")), (5, "deferred", None))
        # an equal ticket moves progress only, never removal
        self.assertFalse(self.see(ticket=5, removed=True, progress="x")["removed"])

    def test_rediscovery_keeps_the_last_outcome_of_a_listed_row(self):
        self.see(ticket=1, progress="deferred")
        row = self.see(ticket=2, progress="discovery", ci={"state": "success"})
        self.assertEqual((row["ticket"], row["progress"], row["ci"]["state"]), (2, "deferred", "success"))
        self.assertEqual(self.see(ticket=3, progress="refresh-3")["progress"], "refresh-3")
        for first, second in (("discovery", "reused"), ("reused", "discovery")):
            page = "page:end/order-" + first
            self.see(page, ticket=1, progress="deferred")
            self.see(page, ticket=2, progress=first)
            self.assertEqual(self.see(page, ticket=2, progress=second)["progress"], "reused")
        self.see(ticket=4, removed=True, progress="dropped")
        self.assertEqual(self.see(ticket=5, progress="discovery")["progress"], "discovery")

    def test_a_review_not_accepted_is_never_listed(self):
        failed = self.pages.observe([(PAGE, PR, dict(ticket=1, removed=False, generation=2), SETTINGS)])
        self.assertEqual([pr for pr, _ in failed], [PR])
        self.assertEqual(self.pages.rows(PAGE), {})

    def test_one_unreadable_pr_does_not_stop_the_others(self):
        self.accept()
        (self.store.pr_dir(PR) / "generations/1/bundle.json").write_text("{")
        patch = dict(ticket=1, removed=False)
        failed = self.pages.observe([(PAGE, PR, patch, SETTINGS), (PAGE, OTHER, patch, SETTINGS)])
        self.assertEqual([pr for pr, _ in failed], [PR])
        self.assertEqual(list(self.pages.rows(PAGE)), [OTHER])


class Uploads(PagesCase):
    def test_many_changes_are_one_upload(self):
        for n in range(1, 9):
            self.see(pr="pr:o/r#%d" % n, ticket=n, progress="deferred")
        self.assertEqual(self.drain(), 1)
        self.assertEqual((self.uploads(), self.owed()), ([PAGE], []))

    def test_a_page_that_keeps_failing_takes_its_turn(self):
        pages = ["page:end/%s" % n for n in "abc"]
        for page in pages:
            self.see(page, ticket=1)
        self.pages.deliver, tried = lambda adapter, page, deadline: tried.append(page) or self.fails(), []
        clock, real = [0], time.time
        with patch("review_pages.time.time", lambda: real() + clock[0]):
            for _ in range(4):              # each pass has time for one
                self.pages.drain(self.adapter, time.monotonic())
                clock[0] += 7200            # and by the next, all are due
            self.assertEqual(tried, pages + pages[:1])
            for n in range(3):              # nor do new ones go before it for ever
                self.see("page:end/new%d" % n, ticket=1)
                self.pages.drain(self.adapter, time.monotonic())
                clock[0] += 7200
        self.assertEqual(tried[4:], ["page:end/b", "page:end/c", "page:end/a"])

    @staticmethod
    def fails():
        raise OSError("delivery deadline")

    def test_seeing_the_same_again_owes_nothing_and_adds_nothing(self):
        def count():
            with self.pages.reading() as db:
                return [db.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] for t in ("page", "listing")]
        self.adapter.deliver = lambda *a: (_ for _ in ()).throw(OSError("disk full"))
        for sweep in range(1, 11):          # with every upload failing
            for n in range(1, 21):
                self.see(pr="pr:o/r#%d" % n, ticket=sweep, progress="discovery")
                self.see(pr="pr:o/r#%d" % n, ticket=sweep, progress="deferred")
            self.drain()
            self.assertEqual(count(), [1, 20])
        self.assertEqual(self.pages.rows(PAGE)["pr:o/r#1"]["ticket"], 10)
        self.assertEqual(list((self.root / "outbox").iterdir()), [])
        self.adapter = StubAdapter(self.root)
        with self.pages.write() as db:
            db.execute("UPDATE page SET due = 0")
        self.drain()
        self.see(pr="pr:o/r#1", ticket=11, progress="deferred")
        self.assertEqual(self.owed(), [])

    def test_a_change_during_an_upload_leaves_the_page_owed(self):
        self.see(ticket=1)
        deliver = self.adapter.deliver
        def change(entry, deadline):
            result = deliver(entry, deadline)
            self.see(pr=OTHER, ticket=2)
            return result
        self.adapter.deliver = change
        self.drain()
        self.assertEqual(self.owed(), [PAGE])

    def test_a_crash_at_any_write_loses_no_change(self):
        for boundary in ("pages_before_commit", "pages_committed", "page_uploaded"):
            for step in ("see", "drain"):
                with self.subTest(boundary=boundary, step=step):
                    page = "page:end/%s-%s" % (boundary, step)
                    if step == "drain":
                        self.see(page, ticket=1)
                    def crash(point):
                        if point == boundary:
                            raise Crash(point)
                    self.store.crash = crash
                    try:
                        self.drain() if step == "drain" else self.see(page, ticket=1)
                    except Crash:
                        pass
                    # a new process, and the observer looking again
                    self.store = Store(self.root)
                    self.pages = self.store.pages
                    self.see(page, ticket=1)
                    self.drain()
                    self.assertEqual((self.owed(), page in self.uploads()), ([], True))

    def test_a_failed_page_waits_and_the_others_go(self):
        self.see(ticket=1)
        self.see("page:end/other", ticket=1)
        deliver = self.adapter.deliver
        def fail(entry, deadline):
            if entry["target"] == PAGE:
                raise OSError("no such module")
            return deliver(entry, deadline)
        self.adapter.deliver = fail
        self.drain()
        page = self.pages.owed()
        self.assertEqual([(p["page"], p["failures"], p["error"]) for p in page], [(PAGE, 1, "no such module")])
        self.assertGreater(page[0]["due"], time.time() + 30)
        self.assertEqual(self.uploads(), ["page:end/other"])

    def test_a_busy_page_is_passed_over(self):
        self.see(ticket=1)
        with try_lock(self.store.locks, PAGE):
            child = subprocess.run([sys.executable, "-c", "import sys, time; from review_store import *; s = Store(sys.argv[1]); "
                                    "print(s.pages.drain(StubAdapter(s.root), time.monotonic() + 5))", str(self.root)],
                                   env=dict(os.environ, PYTHONPATH=str(BIN)), capture_output=True, text=True, timeout=30)
        self.assertEqual((child.stdout.strip(), self.owed()), ("0", [PAGE]))

    def test_an_upload_already_there_is_not_repeated(self):
        self.see(ticket=1)
        self.drain()
        with self.pages.write() as db:
            self.pages.mark(db, PAGE)
        self.adapter.deliver = lambda *a: self.fail("uploaded again")
        self.drain()
        self.assertEqual(self.owed(), [])

    def test_an_upload_to_one_server_proves_nothing_of_another(self):
        self.see(ticket=1)
        self.drain()
        self.see(ticket=2, settings={"endpoints": {"end": {"publish": "/elsewhere/", "url": "https://y/"}}})
        self.assertEqual(self.owed(), [PAGE])

    def test_a_page_no_run_has_sent_anywhere_waits_for_one(self):
        self.see(ticket=1, settings=None)
        self.assertEqual(self.owed(), [])
        self.see(ticket=2)
        self.assertEqual(self.owed(), [PAGE])

    def test_a_label_page_makes_its_landing_page_owed(self):
        label, landing = dated(), dated(label="")
        self.see(label, ticket=1)
        self.assertEqual(self.owed(), [label])
        self.drain()                        # both, the label first
        self.assertEqual((self.uploads(), self.owed()), (sorted([label, landing]), []))
        self.see(label, pr=OTHER, ticket=2)
        with patch.object(StubAdapter, "deliver", side_effect=OSError("down")):
            self.drain()
        self.assertEqual(self.owed(), [label])      # nothing new to link to yet

    def test_the_landing_page_gains_the_followup_link(self):
        followup = "page:end/DevCallReviews/followups/devcall_pr_reviews.html"
        self.see(dated(), ticket=1)
        self.drain()
        self.see(followup, ticket=1)
        self.pages.deliver(self.adapter, followup, time.monotonic() + 9)
        self.assertEqual(self.owed(), [dated(label="")])

    def test_an_older_run_does_not_send_a_page_back(self):
        old = {"endpoints": {"end": {"publish": "/old/", "url": "https://old/"}}}
        self.see(ticket=1)
        self.see(ticket=5)
        self.see(pr=OTHER, ticket=4, settings=old)
        self.assertEqual(json.loads(self.pages.owed()[0]["settings"]), SETTINGS)

    def test_a_page_shown_with_a_passing_claim_is_uploaded_again(self):
        # the claim changed between the observation and the render, and back
        self.see(ticket=1, progress="deferred")
        shown = digest("active")
        deliver = self.adapter.deliver
        self.adapter.deliver = lambda *a: dict(deliver(*a), views={PR: shown})
        self.drain()
        self.assertEqual(self.owed(), [])
        self.see(ticket=2, progress="deferred")
        self.assertEqual(self.owed(), [PAGE])

    def test_a_pr_removed_during_an_upload_can_come_back(self):
        self.see(ticket=1)
        self.see(pr=OTHER, ticket=1)
        shown = self.pages.reading
        def views():
            with shown() as db:
                return {r["pr"]: r["view"] for r in db.execute("SELECT pr, view FROM listing") if r["view"] != digest(None)}
        deliver = self.adapter.deliver
        def remove(entry, deadline):
            before = views()
            if not self.pages.rows(PAGE)[PR]["removed"]:
                self.see(ticket=2, removed=True)
            return dict(deliver(entry, deadline), views=before)
        self.adapter.deliver = remove
        for _ in range(2):
            self.drain()
            with self.pages.write() as db:
                db.execute("UPDATE page SET due = 0")
        self.assertEqual(self.owed(), [])
        self.see(ticket=3)
        self.assertEqual(self.owed(), [PAGE])

    def test_a_review_promoted_meanwhile_is_not_read_in_the_transaction(self):
        self.accept()
        self.see(ticket=1)
        facts = __import__("review_pages").Facts(self.store, PR)
        facts.load(1)
        self.accept(run="two")
        tried = []
        def change(db):
            tried.append(db.in_transaction)
            facts.view(PAGE, {"generation": 2})
        load = facts.load
        def loads(generation):
            if generation not in facts.shown:
                self.assertFalse(self.pages.connection.in_transaction)
            return load(generation)
        facts.load = loads
        self.pages.update([facts], change)
        self.assertEqual(tried, [True, True])

    def test_a_past_page_is_forgotten_once_its_landing_page_is_up(self):
        label, landing = dated(), dated(label="")
        self.see(label, ticket=1)
        later = datetime.date.today() + datetime.timedelta(days=4)
        class Later(datetime.date):
            today = classmethod(lambda cls: later)
        with patch("review_pages.datetime.date", Later):
            self.assertTrue(past(label))
            self.assertEqual(self.pages.expire(), [])       # the label is not up
        self.pages.deliver(self.adapter, label, time.monotonic() + 9)
        with patch("review_pages.datetime.date", Later):
            self.assertEqual(self.pages.expire(), [])       # nor its landing page
        self.drain()
        with patch("review_pages.datetime.date", Later):
            self.assertEqual(sorted(self.pages.expire()), sorted([label, landing]))
            self.pages.observe([(label, OTHER, dict(ticket=9, removed=False), SETTINGS)])
        self.assertEqual(self.pages.rows(label), {})


class Reviews(PagesCase):
    def test_a_new_review_shows_wherever_the_pr_is_listed(self):
        self.see(ticket=1)
        self.see("page:end/other", ticket=1)
        self.see("page:end/gone", ticket=1, removed=True)
        self.drain()
        self.accept()
        self.assertEqual(self.owed(), ["page:end/label", "page:end/other"])
        self.assertEqual(self.pages.rows(PAGE)[PR]["generation"], 1)

    def test_a_review_accepted_as_a_controller_died_shows_after_recovery(self):
        self.see(ticket=1)
        self.drain()
        def crash(point):
            if point == "current_fsync":
                raise Crash(point)
        self.store.crash = crash
        with self.assertRaises(Crash):
            self.accept()
        self.store = Store(self.root)
        self.pages = self.store.pages
        self.store.recover_slice(seconds=5)
        self.assertEqual(self.owed(), [PAGE])

    def render(self, page=PAGE):
        from review_render import Renderer
        return Renderer(self.store).render(page)

    def kept(self, table="review"):
        with self.pages.reading() as db:
            return [tuple(r) for r in db.execute("SELECT * FROM %s ORDER BY 1, 2" % table)]

    def test_a_review_is_read_from_its_bundle_once(self):
        self.see(ticket=1)
        self.accept()
        with patch("review_render.part", lambda bundle: bundle):
            whole = self.render()
        with self.pages.write() as db:
            db.execute("DELETE FROM review")
        first = self.render()
        self.assertEqual(first, whole)
        reads = []
        with patch.object(Store, "bundle", lambda *a: reads.append(a)), \
                patch.object(Store, "claim", lambda *a: reads.append(a)):
            self.assertEqual(self.render(), first)
        self.assertEqual(reads, [])
        with self.pages.write() as db:
            db.execute("UPDATE review SET version = 0, part = '{}'")
        self.assertEqual(self.render(), first)      # what another version kept is not used

    def test_a_damaged_review_is_neither_shown_nor_kept(self):
        self.see(ticket=1)
        self.accept()
        path = self.store.pr_dir(PR) / "generations/1/bundle.json"
        good = path.read_text()
        self.store.bundle(PR)               # this process has checked it once
        path.write_text(good + " ")
        self.pages.refresh(PR)
        with self.assertRaisesRegex(ValueError, "digest"):
            self.render()
        self.assertEqual(self.kept(), [])
        path.write_text(good)
        self.render()
        self.assertEqual(len(self.kept()), 1)

    def test_a_comment_and_a_new_claim_show_on_a_kept_review(self):
        self.see(ticket=1)
        self.accept(intents=[dict(kind="comment", target=PR)])
        self.assertNotIn(b"https://c/1", self.render())
        self.assertIsNone(self.kept()[0][4])
        ident = delivery_id(PR, 1, "comment", PR)
        self.store.receipt(dict(id=ident, kind="comment", target=PR, pr=PR, generation=1), "posted", url="https://c/1")
        self.assertIn(b"https://c/1", self.render())
        self.assertIsNotNone(self.kept()[0][4])
        self.assertNotIn(b"Review active", self.render())
        with try_lock(self.store.locks, PR) as lock:
            complete_claim(self.store, lock, run="two", request="two", pr=PR)
        self.assertIn(b"Review active", self.render())

    def test_only_reviews_still_listed_are_kept(self):
        self.see(ticket=1)
        self.see(pr=OTHER, ticket=1)
        self.accept()
        self.accept(OTHER)
        self.render()
        self.pages.expire()
        self.assertEqual([r[:2] for r in self.kept()], [(PR, 1), (OTHER, 1)])
        self.accept(run="two")
        self.render()
        self.see(pr=OTHER, ticket=2, removed=True)
        self.pages.expire()
        self.assertEqual([r[:2] for r in self.kept()], [(PR, 2)])
        self.assertEqual([r[0] for r in self.kept("claim")], [PR])

    def test_a_posted_comment_updates_the_pages_and_waits_only_for_its_report(self):
        report = "page:end/PRReviews/1/index.html"
        self.see(ticket=1)
        self.accept(intents=[dict(kind="publish", target=report, retained=True),
                             dict(kind="comment", target=PR, dependencies=[delivery_id(PR, 1, "publish", report)])])
        self.drain()
        self.assertEqual(self.owed(), [])
        real = self.adapter.deliver
        # label pages cannot be uploaded; the report and comment still go
        def deliver(entry, deadline):
            if not entry.get("retained") and entry["kind"] == "publish":
                raise OSError("down")
            return dict(real(entry, deadline), comment_id=7, url="https://c/7") if entry["kind"] == "comment" else real(entry, deadline)
        self.adapter.deliver = deliver
        self.adapter.confirmed = lambda entry: None     # the stub's page does not show comments
        for _ in range(3):
            self.store.drain(self.adapter)
        self.assertEqual(self.store.receipt_of(delivery_id(PR, 1, "comment", PR))["state"], "posted")
        self.assertEqual(self.owed(), [PAGE])

    def test_a_comment_after_midnight_reaches_the_days_page(self):
        page = dated(-1)
        self.accept(intents=[dict(kind="comment", target=PR)])
        self.see(page, ticket=1, generation=1)
        self.drain()
        entry = dict(id=delivery_id(PR, 1, "comment", PR), pr=PR, generation=1, kind="comment", target=PR)
        later = datetime.date.today() + datetime.timedelta(days=2)
        class Later(datetime.date):
            today = classmethod(lambda cls: later)
        with patch("review_pages.datetime.date", Later):
            self.assertTrue(past(page))
            self.assertEqual(self.pages.expire(), [])       # its comment is still to come
        # the process dies before the pages hear of it; recovery tells them
        with patch.object(self.store, "refresh"):
            self.store.receipt(entry, "held", manual_command="gh pr comment")
        self.assertEqual(self.owed(), [])
        with try_lock(self.store.locks, PR) as lock:
            self.store.rebuild(lock, PR)
        self.assertEqual(self.owed(), [page])
        self.adapter.confirmed = lambda entry: None
        with self.pages.write() as db:
            db.execute("UPDATE page SET due = 0")
        self.drain()
        self.accept(run="later")                    # a later review leaves it alone
        self.assertEqual((self.owed(), self.pages.rows(page)[PR]["generation"]), ([], 1))

    def test_a_later_review_does_not_change_an_earlier_days_page(self):
        page = dated(-1)
        self.accept()
        self.see(page, ticket=1, generation=1)
        self.see(page, pr=OTHER, ticket=1, progress="deferred")
        self.drain()
        for pr in (PR, OTHER):
            self.accept(pr, run="later")
        for pr in (PR, OTHER):
            self.see(page, pr=pr, ticket=2, progress="discovery")       # a run from yesterday, late
        rows = self.pages.rows(page)
        self.assertEqual((self.owed(), rows[PR]["generation"], rows[OTHER].get("generation")), ([], 1, None))
        self.assertNotIn("generation", self.see(page, pr=OTHER, ticket=3, progress="reuse", generation=1))
        self.accept(run="its own")
        self.see(page, ticket=2, progress="accepted", generation=3)
        self.assertEqual(self.pages.rows(page)[PR]["generation"], 3)

    def test_a_deferral_is_still_told_the_day_after(self):
        from review_render import progress_note
        bundle, claim = dict(generation=1), dict(generation=2, status="deferred")
        row = dict(generation=1, progress="deferred")
        self.assertEqual([progress_note(row, bundle, claim, over) for over in (False, True)], ["deferred"] * 2)
        self.assertEqual(progress_note(dict(row, progress="discovery"), bundle, claim, True), "accepted")
        # only a later look was put off: the review stands
        self.assertEqual(progress_note(row, bundle, dict(generation=1, status="active"), True), "accepted")

    def test_ci_seen_before_the_review_is_not_shown_over_the_reviews_own(self):
        from review_render import row_ci
        def seen(minute, state):
            return dict(state=state, at="2026-12-30T00:%02d:00+00:00" % minute, head="h")
        bundle = dict(inputs=dict(ci=seen(5, "passing")))
        self.assertIsNone(row_ci(dict(ci=seen(4, "failing")), bundle))
        for minute in (5, 6):
            self.assertEqual(row_ci(dict(ci=seen(minute, "failing")), bundle)["state"], "failing")
        self.assertEqual(row_ci(dict(ci=seen(4, "failing")), None)["state"], "failing")

    def test_one_look_at_a_pr_is_one_transaction(self):
        self.pages.BATCH = 2
        def crash(point):
            if point == "pages_committed":
                raise Crash(point)
        gone = dict(ticket=1, removed=True)
        self.store.crash = crash
        with self.assertRaises(Crash):
            self.pages.observe([("page:end/x", OTHER, gone, None), ("page:end/a", PR, gone, None), ("page:end/b", PR, gone, None)])
        self.assertEqual([PR in self.pages.rows("page:end/" + p) for p in "ab"], [True, True])

    def test_a_claim_the_old_code_prepared_is_accepted_and_its_comment_freed(self):
        report = delivery_id(PR, 1, "publish", "page:end/report")
        prepared = [dict(kind="publish", target=PAGE), dict(kind="publish", target="page:end/report", retained=True),
                    dict(kind="comment", target=PR, dependencies=[delivery_id(PR, 1, "publish", PAGE), report])]
        for renamed in (False, True):
            with self.subTest(renamed=renamed):
                store = Store(self.root / str(renamed))
                with try_lock(store.locks, PR) as lock:
                    claim = complete_claim(store, lock)
                    claim["prepared"] = prepared
                    store.save_claim(lock, PR, claim)
                    if renamed:
                        # it died after renaming the generation, before current
                        store.recover_pr(lock, PR)
                        path = store.pr_dir(PR) / "generations/1/bundle.json"
                        bundle = read(path)
                        bundle["intents"] = [dict(i, id=delivery_id(PR, 1, i["kind"], i["target"])) for i in prepared]
                        atomic(path, bundle)
                        for old in [store.pr_dir(PR) / "current", *(store.root / "outbox").glob("*.json")]:
                            old.unlink()
                    store.recover_pr(lock, PR)
                [comment] = [e for e in map(read, (store.root / "outbox").glob("*.json")) if e["kind"] == "comment"]
                self.assertEqual(comment["dependencies"], [report])

    def test_a_comment_from_before_does_not_wait_for_pages(self):
        listing, report = delivery_id(PR, 1, "publish", PAGE), delivery_id(PR, 1, "publish", "page:end/report")
        with try_lock(self.store.locks, PR) as lock:
            claim = complete_claim(self.store, lock)
            claim["prepared"] = [dict(kind="publish", target=PAGE), dict(kind="publish", target="page:end/report", retained=True),
                                 dict(kind="annotation", target=PAGE, dependencies=["x"]),
                                 dict(kind="comment", target=PR, dependencies=[report])]
            self.store.save_claim(lock, PR, claim)
            self.store.recover_pr(lock, PR)
        self.assertEqual([i["kind"] for i in self.store.bundle(PR)["intents"]], ["publish", "comment"])
        # and a bundle promoted by the old code
        path = self.store.pr_dir(PR) / "generations/1/bundle.json"
        bundle = read(path)
        bundle["intents"].insert(0, dict(kind="publish", target=PAGE, id=listing))
        bundle["intents"][-1]["dependencies"].append(listing)
        atomic(path, bundle)
        from review_store import bundle_digest
        atomic(self.store.pr_dir(PR) / "current", dict(generation=1, digest=bundle_digest(path.parent)))
        for old in (self.root / "outbox").glob("*.json"):
            old.unlink()
        with try_lock(self.store.locks, PR) as lock:
            self.store.rebuild(lock, PR)
        entries = {read(p)["kind"]: read(p) for p in (self.root / "outbox").glob("*.json")}
        self.assertEqual(sorted(entries), ["comment", "publish"])
        self.assertEqual(entries["comment"]["dependencies"], [report])


class Database(PagesCase):
    def test_a_lost_database_stops_the_store_and_a_copy_restores_it(self):
        self.see(ticket=1)
        self.pages.backup()
        for name in ("state.db", "state.db-wal", "state.db-shm"):
            (self.root / name).unlink(missing_ok=True)
        with self.assertRaisesRegex(OSError, "restore"):
            Store(self.root).pages.rows(PAGE)
        os.replace(self.root / "state.db.daily", self.root / "state.db")
        self.assertIn(PR, Store(self.root).pages.rows(PAGE))

    def test_an_old_store_is_refused_until_imported(self):
        atomic(self.root / "membership/x.json", {})
        with self.assertRaisesRegex(OSError, "import"):
            self.pages.owed()

    def test_retiring_a_page_ends_its_retries(self):
        self.accept(intents=[dict(kind="publish", target=PAGE, retained=True),
                             dict(kind="comment", target=PR, dependencies=[delivery_id(PR, 1, "publish", PAGE)])])
        self.see(ticket=0)
        self.see(pr=OTHER, ticket=0)
        def retire(pr):
            child = subprocess.run([sys.executable, str(BIN / "review-retire.py"), "--data", str(self.root), "--reason",
                                    "module gone", PAGE, pr], capture_output=True, text=True, timeout=30)
            self.assertEqual(child.returncode, 0, child.stderr)
        retire(PR)
        self.assertEqual(self.owed(), [PAGE])
        self.assertEqual(self.store.receipt_of(delivery_id(PR, 1, "publish", PAGE))["state"], "superseded")
        retire(OTHER)
        self.assertEqual(self.owed(), [])
        self.assertEqual(self.pages.rows(PAGE)[OTHER]["unreachable"], "module gone")


class Importing(PagesCase):
    def run_import(self, *args, code=0):
        child = subprocess.run([sys.executable, str(BIN / "review-pages-import.py"), "--data", str(self.root), *args],
                               capture_output=True, text=True, timeout=60)
        self.assertEqual(child.returncode, code, child.stderr)
        return child.stdout + child.stderr

    def old_store(self):
        """What the old code left: a page's rows, changes to it not yet merged
        in each place they were kept, and a comment waiting on the page."""
        report = delivery_id(PR, 1, "publish", "page:end/report")
        listing = delivery_id(PR, 1, "publish", PAGE)
        self.accept(intents=[dict(kind="publish", target="page:end/report", retained=True),
                             dict(kind="comment", target=PR, dependencies=[report])])
        path = next(p for p in (self.root / "outbox").glob("*.json") if read(p)["kind"] == "comment")
        atomic(path, dict(read(path), dependencies=[report, listing]))
        bundle_path = self.store.pr_dir(PR) / "generations/1/bundle.json"
        bundle = read(bundle_path)
        bundle["inputs"]["configuration"] = dict(SETTINGS, endpoint="end")
        bundle["intents"].append(dict(kind="publish", target=PAGE, id=listing))
        atomic(bundle_path, bundle)
        from review_store import bundle_digest
        atomic(self.store.pr_dir(PR) / "current", dict(generation=1, digest=bundle_digest(bundle_path.parent)))
        atomic(self.root / "membership" / (digest(PAGE) + ".json"), {
            PR: dict(ticket=1, removed=False, published={"view": "v"}),     # not told of its review
            OTHER: dict(ticket=1, removed=False, progress="deferred"),
            "pr:owner/repo#3": dict(ticket=8, removed=True)})
        def projection(ident, pr, **patch):
            return dict(id=ident, kind="projection", target=PAGE, gate="page", patches={pr: patch},
                        configuration=SETTINGS)
        # lost its label, still in the outbox; seen before that, still in a journal
        atomic(self.root / "outbox/late.json", dict(projection("late", OTHER, ticket=5, removed=True), pr=OTHER,
                                                    generation="op", state="owed", failures=0, next_attempt=0))
        atomic(self.root / "operations/op.json", dict(pr=OTHER, intents=[
            projection("early", OTHER, ticket=4, removed=False, progress="discovery"),
            projection("new", "pr:owner/repo#4", ticket=4, removed=False, progress="discovery"),
            projection("done", PR, ticket=9, removed=True)]))
        self.store.receipt(dict(id="done", pr=PR, generation="op", kind="projection", target=PAGE), "published")
        atomic(self.root / "runs/r/run.json", dict(configuration=dict(SETTINGS, endpoint="end")))
        (self.root / "gc").mkdir()
        for path in self.root.glob("state*"):           # made by the setup above
            path.unlink()
        self.store = Store(self.root)
        self.pages = self.store.pages
        return report

    def test_outstanding_changes_are_applied_and_the_comment_freed(self):
        report = self.old_store()
        before = sorted(p.name for p in self.root.rglob("*.json"))
        self.assertIn('"rows": 4', self.run_import())
        self.assertEqual(sorted(p.name for p in self.root.rglob("*.json")), before)     # a dry run
        self.run_import("--apply")
        rows = self.pages.rows(PAGE)
        self.assertEqual({pr: row["removed"] for pr, row in rows.items()},
                         {PR: False, OTHER: True, "pr:owner/repo#3": True, "pr:owner/repo#4": False})
        self.assertNotIn("published", rows[PR])
        self.assertEqual(rows[PR]["generation"], 1)
        self.assertEqual(self.owed(), [PAGE])
        outbox = {read(p)["kind"]: read(p) for p in (self.root / "outbox").glob("*.json")}
        self.assertEqual((sorted(outbox), outbox["comment"]["dependencies"]), (["comment", "publish"], [report]))
        self.assertTrue((self.root / "retired/membership").is_dir() and (self.root / "retired/operations").is_dir())
        self.assertFalse((self.root / "membership").exists())
        self.assertIn("already imported", self.run_import(code=1))
        for _ in range(3):
            self.store.drain(self.adapter)
        self.assertEqual((self.owed(), list((self.root / "outbox").glob("*.json"))), ([], []))

    def test_an_interrupted_import_is_refused_and_can_be_finished(self):
        code = ("import runpy, sys, os; real = os.%s; n = [0]\n"
                "def die(*a, **k):\n"
                "    n[0] += str(a[0]).startswith(sys.argv[2]) and '%s' in str(a)\n"
                "    if n[0] == 1 and '%s' in str(a): os._exit(9)\n"
                "    return real(*a, **k)\n"
                "os.%s = die; sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')")
        for call, where in (("unlink", "outbox/late"), ("rename", "operations"), ("replace", "state.db.import"),
                            ("rename", "membership")):
            with self.subTest(where=where):
                self.root = workspace(self)
                self.store = Store(self.root)
                self.pages, self.adapter = self.store.pages, StubAdapter(self.root)
                report = self.old_store()
                script = code % (call, where, where, call)
                child = subprocess.run([sys.executable, "-c", script, str(BIN / "review-pages-import.py"), "--data",
                                        str(self.root), "--apply"], capture_output=True, text=True, timeout=60,
                                       env=dict(os.environ, PYTHONPATH=str(BIN)))
                self.assertEqual(child.returncode, 9, child.stderr)
                if where != "membership":
                    with self.assertRaisesRegex(OSError, "import"):
                        Store(self.root).pages.owed()
                self.run_import("--apply")
                self.assertTrue(Store(self.root).pages.rows(PAGE)[OTHER]["removed"])
                outbox = {read(p)["kind"]: read(p) for p in (self.root / "outbox").glob("*.json")}
                self.assertEqual((sorted(outbox), outbox["comment"]["dependencies"]), (["comment", "publish"], [report]))
                self.assertIn("already imported", self.run_import("--apply", code=1))

    def test_an_old_date_is_left_as_served_unless_it_is_owed(self):
        self.old_store()
        left, owed, gone = dated(-9), dated(-10), "page:end/gone"
        for page in (left, owed, gone):
            atomic(self.root / "membership" / (digest(page) + ".json"), {PR: dict(ticket=1, removed=page == gone, generation=1)})
        atomic(self.root / "operations/z.json", dict(pr=PR, intents=[
            dict(id="z", kind="publish", target=owed, gate="page", configuration=SETTINGS),
            dict(id="y", kind="publish", target=left), dict(id="x", kind="publish", target=gone)]))
        for ident in "xy":
            self.store.receipt(dict(id=ident, pr=PR, generation="op", kind="publish", target="page:end/x"), "published")
        self.run_import("--apply")
        self.assertEqual(sorted(self.owed()), sorted([PAGE, owed]))
        self.assertEqual((self.pages.rows(left), list(self.pages.rows(gone))), ({}, [PR]))
        self.drain()
        self.assertEqual(self.owed(), [])
        self.assertIn(owed, self.uploads())

    def test_an_earlier_day_gets_its_own_review_and_a_page_its_latest_address(self):
        page, moved = dated(-1), json.loads(json.dumps(SETTINGS))
        moved["endpoints"]["end"]["publish"] = "elsewhere"
        for run in ("that day", "since"):
            self.accept(OTHER, run=run)
        self.old_store()
        def projection(ident, target, configuration=SETTINGS, **patch):
            return dict(id=ident, kind="projection", target=target, gate="page", configuration=configuration,
                        patches={OTHER: dict(patch, removed=False)})
        atomic(self.root / "operations/z.json", dict(pr=OTHER, intents=[
            projection("a", page, ticket=4, progress="discovery"),
            projection("b", page, ticket=4, progress="accepted", generation=1),
            projection("d", dated(-2), ticket=4, progress="discovery"),
            projection("e", dated(-2), ticket=4, progress="reused", generation=1),
            projection("c", PAGE, moved, ticket=50, progress="discovery")]))
        self.run_import("--apply")
        for day in (page, dated(-2)):
            self.assertEqual(self.pages.rows(day)[OTHER]["generation"], 1)
        self.assertEqual(self.pages.rows(PAGE)[OTHER]["generation"], 2)
        with self.pages.reading() as db:
            settings = db.execute("SELECT settings FROM page WHERE page = ?", (PAGE,)).fetchone()[0]
        self.assertEqual(json.loads(settings)["endpoints"]["end"]["publish"], "elsewhere")

    def test_a_page_with_prs_that_nothing_names_stops_it(self):
        self.old_store()
        atomic(self.root / "membership/feed.json", {PR: dict(ticket=1, removed=True)})
        self.assertIn("cannot be named", self.run_import("--apply", code=1))
        self.assertFalse((self.root / "state-made.json").exists())
        self.run_import("--apply", "--leave-unnamed")

    def test_an_unreadable_record_stops_it(self):
        self.old_store()
        (self.root / "operations/bad.json").write_text("{")
        self.assertIn("unreadable", self.run_import("--apply", code=1))
        self.assertFalse((self.root / "state.db").exists())

    def test_an_empty_page_database_made_first_is_not_taken_for_an_import(self):
        self.old_store()
        for path in (self.root / "membership").glob("*.json"):
            path.unlink()
        with self.assertRaisesRegex(OSError, "import"):
            self.pages.owed()                   # journals alone are enough
        sqlite3.connect(self.root / "state.db").close()
        self.assertIn("without the old records", self.run_import("--apply", code=1))

    def test_a_live_run_stops_it(self):
        self.old_store()
        with try_lock(self.store.locks, "maintenance", shared=True):
            self.assertIn("live", self.run_import("--apply", code=1))


if __name__ == "__main__":
    unittest.main()
