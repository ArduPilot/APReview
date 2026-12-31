"""Checkouts kept from one pass to the next (review_checkout.py)."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import review_checkout  # noqa: E402
from review_checkout import checkout, finish, idle, populate, release, take  # noqa: E402
from review_fixtures import workspace  # noqa: E402
import review_guardian  # noqa: E402
from review_guardian import identity  # noqa: E402
from review_lock import boot_id  # noqa: E402
from review_store import Store, atomic, read  # noqa: E402

REPO = "Owner/Repo"
GONE = {"boot": "an-earlier-boot", "pid": 1, "start": 1}


class Checkouts(unittest.TestCase):
    def setUp(self):
        self.root = workspace(self)
        # submodules here are cloned from local paths
        for key, value in dict(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="protocol.file.allow",
                               GIT_CONFIG_VALUE_0="always").items():
            patcher = patch.dict(os.environ, {key: value})
            patcher.start()
            self.addCleanup(patcher.stop)
        self.store = Store(self.root / "data")
        self.child, self.reference = self.root / "child", self.root / "reference"
        self.child_old = self.commit(self.child, "code", "one")
        self.commit(self.reference, "same", "never changes")
        self.commit(self.reference, "text", "one")
        self.git(self.reference, "submodule", "add", "-q", str(self.child), "modules/child")
        self.git(self.reference, "commit", "-qm", "submodule")
        self.old = self.git(self.reference, "rev-parse", "HEAD")
        child_new = self.commit(self.child, "code", "two")
        self.git(self.reference / "modules/child", "pull", "-q", "origin", "HEAD")
        self.git(self.reference / "modules/child", "checkout", "-q", child_new)
        self.git(self.reference, "add", "modules/child")
        self.new = self.commit(self.reference, "text", "two")
        self.count = 0

    def git(self, directory, *args):
        return subprocess.run(["git", "-C", str(directory), *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def commit(self, directory, name, text):
        if not directory.exists():
            directory.mkdir()
            self.git(directory, "init", "-q")
            self.git(directory, "config", "user.email", "test@example.test")
            self.git(directory, "config", "user.name", "Test")
        (directory / name).write_text(text)
        self.git(directory, "add", name)
        self.git(directory, "commit", "-qm", name)
        return self.git(directory, "rev-parse", "HEAD")

    def commit_in(self, clone, name, text):
        self.git(clone, "config", "user.email", "test@example.test")
        self.git(clone, "config", "user.name", "Test")
        return self.commit(clone, name, text)

    def attempt(self, **records):
        self.count += 1
        path = self.root / "attempts" / str(self.count)
        path.mkdir(parents=True)
        for name, value in records.items():
            atomic(path / (name + ".json"), value)
        return path

    def borrow(self, head):
        attempt = self.attempt()
        deadline = time.monotonic() + 30
        slot, lock = take(self.store, REPO, head, attempt, deadline)
        with lock:
            reused = checkout(slot, self.reference, head, deadline)
        job = dict(worktree=str(slot / "wt"), reference_clone=str(self.reference), head=head,
                   checkout=dict(slot=str(slot), attempt=str(attempt), reused=reused))
        populate(job)
        return job

    def assertClean(self, job, text, code):
        wt = Path(job["worktree"])
        self.assertEqual(self.git(wt, "rev-parse", "HEAD"), job["head"])
        self.assertEqual((wt / "text").read_text(), text)
        self.assertEqual((wt / "same").read_text(), "never changes")
        self.assertEqual((wt / "modules/child/code").read_text(), code)
        self.assertEqual(self.git(wt, "status", "--porcelain", "--ignored", "--ignore-submodules=none"), "")
        self.assertEqual(self.git(wt / "modules/child", "status", "--porcelain", "--ignored"), "")
        self.assertRegex(self.git(wt, "submodule", "status", "--recursive"), r"^[0-9a-f]{40} modules/child")

    def test_the_next_pass_reuses_the_checkout_and_rewrites_only_what_differs(self):
        first = self.borrow(self.old)
        self.assertFalse(first["checkout"]["reused"])
        self.assertClean(first, "one", "one")
        wt = Path(first["worktree"])
        same = (wt / "same").stat()
        finish(first)
        second = self.borrow(self.new)
        self.assertEqual(second["worktree"], first["worktree"])
        self.assertTrue(second["checkout"]["reused"])
        self.assertClean(second, "two", "two")
        self.assertEqual(((wt / "same").stat().st_ino, (wt / "same").stat().st_ctime_ns), (same.st_ino, same.st_ctime_ns))

    def test_nothing_a_pass_leaves_behind_reaches_the_next(self):
        first = self.borrow(self.old)
        wt, child = Path(first["worktree"]), Path(first["worktree"]) / "modules/child"
        for top in (wt, child):
            (top / ".gitignore").write_text("build\n")
            (top / "build").mkdir()
            (top / "build/out").write_text("x")
            self.git(top, "add", ".gitignore")
        # an edit that keeps the size and time
        before = (wt / "same").stat()
        (wt / "same").write_text("NEVER CHANGES")
        os.utime(wt / "same", ns=(before.st_atime_ns, before.st_mtime_ns))
        (child / "code").write_text("own")
        self.git(child, "checkout", "-q", "--detach", "--force", self.child_old)
        (wt / "text").unlink()
        finish(first)
        second = self.borrow(self.old)
        self.assertTrue(second["checkout"]["reused"])
        self.assertClean(second, "one", "one")

    def test_whatever_a_pass_does_to_git_itself_is_undone(self):
        def gitdir(wt):
            return Path(self.git(wt, "rev-parse", "--absolute-git-dir"))

        def hide(wt):
            self.git(wt, "update-index", "--assume-unchanged", self.name(wt))
            (wt / self.name(wt)).write_text("hidden")

        def skip(wt):
            self.git(wt, "update-index", "--skip-worktree", self.name(wt))
            (wt / self.name(wt)).write_text("hidden")

        def configure(wt):
            for setting in ("core.ignoreStat", "core.autocrlf", "core.sparseCheckout", "extensions.worktreeConfig"):
                self.git(wt, "config", setting, "true")
            (wt / self.name(wt)).write_text("changed")

        def hook(wt):
            path = gitdir(wt) / "hooks/post-checkout"
            path.parent.mkdir(exist_ok=True)
            path.write_text("#!/bin/sh\necho hooked > %s\n" % self.name(wt))
            path.chmod(0o755)

        def lock(wt):
            (gitdir(wt) / "index.lock").touch()
            (gitdir(wt) / "config.lock").touch()

        def corrupt(wt):
            (gitdir(wt) / "index").write_text("damaged")

        def unlinked(wt):
            (wt / ".git").unlink()

        def commit(wt):
            (wt / "own").write_text("own")
            self.git(wt, "add", "own")
            self.git(wt, "-c", "user.name=T", "-c", "user.email=t@t", "commit", "-qm", "own")
            self.git(wt, "branch", "mine")
            self.git(wt, "remote", "set-url", "origin", "/nowhere")

        def permissions(wt):
            (wt / "locked").mkdir()
            (wt / "locked/build").write_text("x")
            (wt / "locked").chmod(0o500)
            (wt / self.name(wt)).chmod(0o444)

        for damage in (hide, skip, configure, hook, lock, corrupt, unlinked, commit, permissions):
            for where in (".", "modules/child"):
                with self.subTest(damage.__name__, where=where):
                    job = self.borrow(self.old)
                    damage(Path(job["worktree"], where))
                    finish(job)
                    after = self.borrow(self.old)
                    self.assertEqual(after["worktree"], job["worktree"])
                    self.assertClean(after, "one", "one")
                    wt = Path(after["worktree"], where)
                    self.assertTrue((wt / self.name(wt)).stat().st_mode & 0o200)
                    self.assertEqual(self.git(wt, "branch", "--list", "mine"), "")
                    self.assertNotEqual(self.git(wt, "remote", "get-url", "origin"), "/nowhere")
                    finish(after)
                    self.assertEqual(list(Path(job["checkout"]["slot"]).glob("old-*")), [])

    @staticmethod
    def name(wt):
        return "code" if wt.name == "child" else "same"

    def test_an_old_undeletable_checkout_goes_after_the_next_pass(self):
        job = self.borrow(self.old)
        old = Path(job["checkout"]["slot"]) / "old-1"
        (old / "a/b").mkdir(parents=True)
        (old / "a/b/file").write_text("x")
        (old / "a/b").chmod(0)
        (old / "a").chmod(0o500)
        finish(job)
        self.assertFalse(old.exists())

    def test_a_submodule_that_became_ordinary_files_keeps_no_git(self):
        self.git(self.reference, "rm", "-qf", "modules/child")
        (self.reference / "modules/child").mkdir(parents=True)
        plain = self.commit(self.reference, "modules/child/code", "plain")
        finish(self.borrow(self.old))
        job = self.borrow(plain)
        child = Path(job["worktree"]) / "modules/child"
        self.assertEqual((child / "code").read_text(), "plain")
        self.assertFalse((child / ".git").exists())
        self.assertEqual(self.git(child, "rev-parse", "HEAD"), plain)
        finish(job)
        self.assertClean(self.borrow(self.old), "one", "one")

    def test_objects_are_shared_and_settings_are_not(self):
        from concurrent.futures import ThreadPoolExecutor
        jobs = [self.borrow(head) for head in (self.old, self.new) * 3]
        before = (self.reference / ".git/modules/modules/child/config").read_text()
        for job in jobs:
            self.assertFalse(list((Path(job["checkout"]["slot"]) / "git").glob("**/*.pack")))
        # as waf does, in every pass at once
        def update(job):
            for _ in range(5):
                self.git(Path(job["worktree"]), "submodule", "update", "--init", "--recursive")
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(update, jobs))
        for job in jobs:
            text = "one" if job["head"] == self.old else "two"
            self.assertClean(job, text, text)
        self.assertEqual((self.reference / ".git/modules/modules/child/config").read_text(), before)
        self.assertEqual(self.git(self.reference, "worktree", "list").count("\n"), 0)

    def test_a_commit_fetched_for_one_slot_is_there_for_all(self):
        pushed = self.commit(self.child, "code", "three")
        self.git(self.reference, "update-index", "--cacheinfo", "160000", pushed, "modules/child")
        self.git(self.reference, "commit", "-qm", "bump")
        head = self.git(self.reference, "rev-parse", "HEAD")
        first = self.borrow(head)
        self.assertClean(first, "two", "three")
        self.child.rename(self.root / "offline")
        self.assertClean(self.borrow(head), "two", "three")

    def test_a_commit_another_url_supplied_is_still_missing_from_this_one(self):
        from review_inference import MissingSubmodules
        fork = self.root / "fork"
        self.git(self.root, "clone", "-q", str(self.child), str(fork))
        self.git(fork, "config", "user.email", "t@t")
        self.git(fork, "config", "user.name", "T")
        only = self.commit(fork, "code", "fork")

        def pin(url):
            self.git(self.reference, "config", "--file", ".gitmodules", "submodule.modules/child.url", url)
            self.git(self.reference, "add", ".gitmodules")
            self.git(self.reference, "update-index", "--cacheinfo", "160000", only, "modules/child")
            self.git(self.reference, "commit", "-qm", "pin", "--allow-empty")
            return self.git(self.reference, "rev-parse", "HEAD")
        wrong, right = pin(str(self.child)), pin("../fork")
        for _ in range(2):
            with self.assertRaises(MissingSubmodules):
                self.borrow(wrong)
            job = self.borrow(right)
            self.assertClean(job, "two", "fork")
            finish(job)

    def test_relative_urls_resolve_as_git_does(self):
        from review_checkout import resolve
        for url, parent, expected in (("../b.git", "https://h/o/a.git", "https://h/o/b.git"),
                                      ("./b", "https://h/o/a/", "https://h/o/a/b"),
                                      ("../../x/b", "https://h/o/a", "https://h/x/b"),
                                      ("../b", "git@h:o/a", "git@h:o/b"), ("../b", "h:a", "h:b"),
                                      ("https://h/b", "x", "https://h/b")):
            self.assertEqual(resolve(url, parent), expected)

    def test_a_submodule_the_reference_clone_lacks_gets_its_own_clone(self):
        self.commit(self.root / "extra", "code", "extra")
        self.git(self.reference, "submodule", "add", "-q", str(self.root / "extra"), "modules/extra")
        self.git(self.reference, "commit", "-qm", "extra")
        head = self.git(self.reference, "rev-parse", "HEAD")
        self.git(self.reference, "reset", "-q", "--hard", self.new)
        for left in ("modules/extra", ".git/modules/modules/extra"):
            shutil.rmtree(self.reference / left, ignore_errors=True)
        for _ in range(2):
            job = self.borrow(head)
            self.assertClean(job, "two", "two")
            self.assertEqual((Path(job["worktree"]) / "modules/extra/code").read_text(), "extra")
            finish(job)
        self.assertClean(self.borrow(self.old), "one", "one")

    def test_a_commit_upstream_does_not_have_is_reported(self):
        from review_inference import MissingSubmodules
        self.git(self.reference, "update-index", "--cacheinfo", "160000", "d" * 40, "modules/child")
        self.git(self.reference, "commit", "-qm", "unpublished")
        with self.assertRaises(MissingSubmodules) as caught:
            self.borrow(self.git(self.reference, "rev-parse", "HEAD"))
        self.assertEqual(caught.exception.args[0], [("modules/child", "d" * 40, str(self.child))])

    def test_a_submodule_name_or_url_git_would_refuse_is_refused(self):
        wt = self.root / "hostile"
        wt.mkdir()
        self.git(wt, "init", "-q")
        self.git(wt, "update-index", "--add", "--cacheinfo", "160000", "d" * 40, "m")
        for name, url in (("../../x", "https://h/x"), ("m", "-u"), ("/m", "https://h/x"), ("other", "")):
            (wt / ".gitmodules").write_text('[submodule "%s"]\n\tpath = m\n\turl = %s\n' % (name, url))
            with self.assertRaises(OSError):
                review_checkout.submodules(wt, "https://h/a", time.monotonic() + 5)

    def test_a_git_that_outlives_its_controller_keeps_the_slot(self):
        attempt, deadline = self.attempt(), time.monotonic() + 30
        slot, lock = take(self.store, REPO, self.old, attempt, deadline)
        child = subprocess.Popen(["sleep", "30"], pass_fds=(lock.fd,))
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        lock.close()
        atomic(slot / "lease.json", {"attempt": str(attempt), "holder": GONE})
        other, second = take(self.store, REPO, self.old, self.attempt(), deadline)
        second.close()
        self.assertNotEqual(other, slot)

    def test_a_checkout_cut_short_is_mended_by_the_next(self):
        for cut in ("fresh", "reused"):
            with self.subTest(cut):
                attempt, deadline = self.attempt(), time.monotonic() + 30
                slot, lock = take(self.store, REPO, self.new, attempt, deadline)
                with lock, patch("review_checkout.git", side_effect=self.stopped(slot)):
                    with self.assertRaises(subprocess.TimeoutExpired):
                        checkout(slot, self.reference, self.new, deadline)
                release(slot, attempt)
                job = self.borrow(self.old)
                self.assertEqual(job["checkout"]["slot"], str(slot))
                self.assertClean(job, "one", "one")
                finish(job)

    @staticmethod
    def stopped(slot):
        real = review_checkout.git

        def git(options, command, deadline, **more):
            if command[0] == "reset":
                (slot / "git/index.lock").touch()
                (slot / "wt/text").write_text("half")
                raise subprocess.TimeoutExpired(command, 1)
            return real(options, command, deadline, **more)
        return git

    def test_a_removed_submodule_leaves_nothing(self):
        self.git(self.reference, "rm", "-qf", "modules/child")
        gone = self.commit(self.reference, "text", "three")
        finish(self.borrow(self.old))
        job = self.borrow(gone)
        self.assertTrue(job["checkout"]["reused"])
        self.assertFalse((Path(job["worktree"]) / "modules").exists())
        finish(job)
        self.assertClean(self.borrow(self.new), "two", "two")

    def test_passes_at_once_get_their_own_checkouts_and_a_later_one_prefers_its_head(self):
        first, second = self.borrow(self.old), self.borrow(self.new)
        self.assertNotEqual(first["worktree"], second["worktree"])
        finish(first)
        finish(second)
        self.assertEqual(self.borrow(self.new)["worktree"], second["worktree"])

    def test_a_slot_is_free_only_once_its_pass_is_proved_gone(self):
        live, boot = identity(), boot_id()
        slot = self.root / "data/checkouts/owner__repo/0"
        slot.mkdir(parents=True)
        launched = {"boot": boot, "backend": "systemd", "unit": "u"}
        up = dict(launched, unit="still-up")
        gone = patch("review_guardian.unit_gone", side_effect=lambda unit: unit == "u")
        gone.start()
        self.addCleanup(gone.stop)
        plain = {"boot": boot, "backend": "plain"}
        dead = {"boot": boot, "pid": 2 ** 22 + 1, "start": 1}
        for expected, holder, records in (
                (False, live, {}),                                              # still preparing
                (True, GONE, {}),                                               # died before launching
                (False, live, dict(launch=launched)),                           # no guardian yet
                (False, GONE, dict(launch=launched)),                           # may still be starting
                (True, GONE, dict(launch=dict(launched, boot="an-earlier-boot"))),
                (False, GONE, dict(launch=dict(launched, boot=""))),
                (False, GONE, dict(launch=launched, status=dict(live, state="running", cgroup="/nonexistent"))),
                (False, GONE, dict(launch=launched, status=dict(live, state="terminal", empty=True))),
                (True, GONE, dict(launch=launched, status=dict(dead, state="terminal", empty=True))),
                (True, GONE, dict(launch=launched, status=dict(dead, state="running", cgroup="/nonexistent"))),
                (False, GONE, dict(launch=up, status=dict(dead, state="owned", cgroup="/nonexistent"))),
                (False, GONE, dict(launch=launched, status=dict(dead, state="running", cgroup=str(self.busy())))),
                (False, GONE, dict(launch=plain, status=dict(dead, state="running", cgroup="plain:1"))),
                (True, GONE, dict(launch=plain, status=dict(dead, state="running", cgroup="plain:1"),
                                  empty={"empty": True}))):
            with self.subTest(records=records, holder=holder):
                atomic(slot / "lease.json", {"attempt": str(self.attempt(**records)), "holder": holder})
                self.assertEqual(idle(slot), expected)
        (slot / "lease.json").write_text("damaged")
        self.assertFalse(idle(slot))

    def busy(self):
        cgroup = self.root / "cgroup"
        cgroup.mkdir()
        (cgroup / "cgroup.events").write_text("populated 1\n")
        return cgroup

    def test_a_slot_whose_pass_starts_while_it_is_looked_at_is_not_free(self):
        slot, lock = take(self.store, REPO, self.old, self.attempt(), time.monotonic() + 5)
        lock.close()
        attempt = self.attempt(launch=dict(boot=boot_id(), backend="systemd", unit="u"))
        old = time.time() - 2 * review_guardian.LAUNCH_SECONDS
        os.utime(attempt / "launch.json", (old, old))
        atomic(slot / "lease.json", {"attempt": str(attempt), "holder": identity()})
        def starts(unit):
            atomic(attempt / "status.json", dict(identity(), state="starting", cgroup=None))
            return True
        with patch("review_guardian.unit_gone", side_effect=starts):
            self.assertFalse(idle(slot))

    def test_a_guardian_that_died_before_its_first_status_frees_the_slot(self):
        slot, lock = take(self.store, REPO, self.old, self.attempt(), time.monotonic() + 5)
        lock.close()
        attempt = self.attempt(launch=dict(boot=boot_id(), backend="systemd", unit="review-attempt-x.service"))
        old = time.time() - 2 * review_guardian.LAUNCH_SECONDS
        os.utime(attempt / "launch.json", (old, old))
        for holder, code, state, expected in ((GONE, 0, "inactive", True), (GONE, 0, "failed", True),
                                              (GONE, 0, "active", False), (GONE, 0, "deactivating", False),
                                              (GONE, 1, "", False), (identity(), 0, "inactive", False)):
            with self.subTest(state=state, code=code, holder=holder):
                atomic(slot / "lease.json", {"attempt": str(attempt), "holder": holder})
                done = subprocess.CompletedProcess([], code, state + "\n", "")
                with patch("review_guardian.subprocess.run", return_value=done):
                    self.assertEqual(idle(slot), expected)
        with patch("review_guardian.subprocess.run", side_effect=subprocess.TimeoutExpired("systemctl", 10)):
            self.assertFalse(idle(slot))

    def test_gc_in_the_reference_clone_leaves_a_borrowed_commit(self):
        fork = self.root / "fork"
        self.git(self.root, "clone", "-q", str(self.reference), str(fork))
        only = self.commit_in(fork, "same", "never changes, but in a fork")
        self.git(self.reference, "fetch", "-q", "--no-tags", str(fork), only)
        job = self.borrow(only)
        (self.reference / ".git/FETCH_HEAD").unlink()
        self.git(self.reference, "gc", "-q", "--prune=now")
        self.assertEqual(self.git(job["worktree"], "show", "HEAD:same"), "never changes, but in a fork")
        self.git(job["worktree"], "fsck", "--connectivity-only")
        finish(job)
        # the next pass's commit takes its place
        self.borrow(self.old)
        self.git(self.reference, "gc", "-q", "--prune=now")
        self.assertEqual(subprocess.run(["git", "-C", str(self.reference), "cat-file", "-e", only],
                                        capture_output=True).returncode, 1)

    def test_line_endings_are_what_git_would_write(self):
        def fresh(head):
            where = self.root / ("fresh-" + head)
            self.git(self.root, "clone", "-q", "-n", str(self.reference), str(where))
            self.git(where, "checkout", "-q", head)
            return (where / "lines").read_bytes()
        plain = self.commit(self.reference, "lines", "a\nb\n")
        crlf = self.commit(self.reference, ".gitattributes", "lines text eol=crlf\n")
        lf = self.commit(self.reference, ".gitattributes", "lines text eol=lf\n")
        self.git(self.reference, "rm", "-q", ".gitattributes")
        self.git(self.reference, "commit", "-qm", "none")
        none = self.git(self.reference, "rev-parse", "HEAD")
        expected = {head: fresh(head) for head in (plain, crlf, lf, none)}
        self.assertEqual(len(set(expected.values())), 2)
        for head in (plain, crlf, lf, crlf, none, crlf, plain):
            job = self.borrow(head)
            self.assertEqual((Path(job["worktree"]) / "lines").read_bytes(), expected[head])
            finish(job)
        # a file a pass converts and adds, which git then calls clean
        for head, wrong in ((lf, b"a\r\nb\r\n"), (crlf, b"a\nb\n")):
            job = self.borrow(head)
            path = Path(job["worktree"]) / "lines"
            right = path.read_bytes()
            path.write_bytes(wrong)
            self.git(job["worktree"], "add", "lines")
            self.assertEqual(self.git(job["worktree"], "status", "--porcelain"), "")
            finish(job)
            again = self.borrow(head)
            self.assertEqual(path.read_bytes(), right)
            finish(again)
            self.assertTrue(self.borrow(head)["checkout"]["reused"])
            finish(again)

    def test_a_late_release_does_not_free_another_passs_slot(self):
        first, second = self.attempt(), self.attempt()
        deadline = time.monotonic() + 5
        slot, lock = take(self.store, REPO, self.old, first, deadline)
        lock.close()
        release(slot, first)
        again, lock = take(self.store, REPO, self.old, second, deadline)
        lock.close()
        self.assertEqual(again, slot)
        release(slot, first)
        self.assertEqual(read(slot / "lease.json")["attempt"], str(second))

    def test_a_pass_that_never_populated_its_checkout_leaves_it_reusable(self):
        finish(self.borrow(self.old))
        attempt, deadline = self.attempt(), time.monotonic() + 30
        slot, lock = take(self.store, REPO, self.new, attempt, deadline)
        with lock:
            self.assertTrue(checkout(slot, self.reference, self.new, deadline))
        release(slot, attempt)
        job = self.borrow(self.old)
        self.assertTrue(job["checkout"]["reused"])
        self.assertClean(job, "one", "one")

    def test_a_failed_preparation_gives_the_slot_back(self):
        from review_inference import prepare
        config = dict(reference_clones={REPO: str(self.reference)})
        with self.assertRaises(OSError):
            prepare(self.store, self.attempt(), dict(repository=REPO, head="f" * 40, provider="claude"), config)
        self.assertTrue(idle(self.store.root / "checkouts/owner__repo/0"))

    def with_base(self, head, base):
        attempt, deadline = self.attempt(), time.monotonic() + 30
        slot, lock = take(self.store, REPO, head, attempt, deadline)
        with lock:
            reused = checkout(slot, self.reference, head, deadline)
        job = dict(worktree=str(slot / "wt"), reference_clone=str(self.reference), head=head,
                   checkout=dict(slot=str(slot), attempt=str(attempt), reused=reused, base=base))
        populate(job)
        return job, dict(job, worktree=str(slot / "base"), head=base)

    def test_a_base_tree_is_kept_and_cleaned_as_the_head_is(self):
        job, base = self.with_base(self.new, self.old)
        self.assertClean(job, "two", "two")
        self.assertClean(base, "one", "one")
        tree = Path(base["worktree"])
        same = (tree / "same").stat().st_ino
        (tree / "text").write_text("edited")
        (tree / "modules/child/code").write_text("edited")
        (tree / "built").write_text("x")
        self.assertClean(job, "two", "two")         # nothing is shared but objects
        finish(job)
        self.assertFalse((tree / "built").exists())
        again, base = self.with_base(self.old, self.new)
        self.assertEqual(base["worktree"], str(tree))
        self.assertClean(again, "one", "one")
        self.assertClean(base, "two", "two")
        self.assertEqual((tree / "same").stat().st_ino, same)

    def test_a_base_that_cannot_be_made_leaves_an_empty_directory(self):
        job, base = self.with_base(self.new, self.old)
        tree = Path(base["worktree"])
        same = (tree / "same").stat().st_ino
        finish(job)
        job, _ = self.with_base(self.new, "f" * 40)
        self.assertClean(job, "two", "two")
        self.assertEqual(list(tree.iterdir()), [])
        finish(job)
        job, _ = self.with_base(self.new, "f" * 40)
        self.assertEqual(list(tree.iterdir()), [])
        finish(job)
        job, base = self.with_base(self.new, self.old)
        self.assertClean(base, "one", "one")
        self.assertEqual((tree / "same").stat().st_ino, same)       # the files were kept meanwhile

    def test_a_base_missing_a_submodule_commit_does_not_fail_the_pass(self):
        with patch.object(review_checkout.Submodules, "obtain", lambda self, *a: self.top.name != "base"):
            job, base = self.with_base(self.new, self.old)
        self.assertClean(job, "two", "two")
        self.assertEqual(list(Path(base["worktree"]).iterdir()), [])

    def test_a_base_cut_short_is_mended_by_the_next_pass(self):
        with patch.object(review_checkout.Submodules, "run", autospec=True,
                          side_effect=lambda tree, run=review_checkout.Submodules.run:
                          (_ for _ in ()).throw(KeyboardInterrupt()) if tree.top.name == "base" else run(tree)):
            with self.assertRaises(KeyboardInterrupt):
                self.with_base(self.new, self.old)
        release(self.store.root / "checkouts/owner__repo/0", self.root / "attempts" / str(self.count))
        job, base = self.with_base(self.new, self.old)
        self.assertEqual(Path(base["worktree"]).parent.name, "0")
        self.assertClean(job, "two", "two")
        self.assertClean(base, "one", "one")

    def test_a_pass_without_a_base_between_two_with_one(self):
        job, base = self.with_base(self.new, self.old)
        (Path(base["worktree"]) / "text").write_text("edited")
        finish(job)
        plain = self.borrow(self.new)
        self.assertEqual(plain["worktree"], job["worktree"])
        self.assertClean(plain, "two", "two")
        finish(plain)
        job, base = self.with_base(self.new, self.old)
        self.assertClean(job, "two", "two")
        self.assertClean(base, "one", "one")

    def test_all_of_a_base_shares_one_time_limit(self):
        seen = []
        before = time.monotonic()
        with patch.object(review_checkout, "checkout", lambda *a, **k: seen.append(a[3])), \
                patch.object(review_checkout, "Submodules", lambda *a: seen.append(a[4]) or self.fail("past it")):
            review_checkout.populate_base(self.root, self.reference, self.old, ())
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], seen[1])
        self.assertLessEqual(seen[0], time.monotonic() + review_checkout.BASE_SECONDS)
        self.assertGreaterEqual(seen[0], before + review_checkout.BASE_SECONDS)
        # and the limit is obeyed: a git that hangs is stopped, and the pass goes on
        with patch.object(review_checkout, "BASE_SECONDS", 0), \
                patch("review_checkout.subprocess.run", side_effect=subprocess.TimeoutExpired("git", 1)) as run:
            review_checkout.populate_base(self.root, self.reference, self.old, ())
        self.assertEqual(run.call_args.kwargs["timeout"], 1)
        self.assertEqual(list((self.root / "base").iterdir()), [])

    def test_cleaning_never_reaches_a_repository_further_up(self):
        self.git(self.root, "init", "-q")
        (self.root / "precious").write_text("x")
        job, base = self.with_base(self.new, "f" * 40)
        (Path(job["worktree"]) / ".git").unlink()
        (Path(base["worktree"]) / "own").write_text("x")
        finish(job)
        self.assertTrue((self.root / "precious").exists())
        self.assertTrue((Path(base["worktree"]) / "own").exists())

    def test_only_passes_that_build_get_a_base_tree(self):
        from review_inference import prepare
        config = dict(reference_clones={REPO: str(self.reference)}, prompts=dict.fromkeys(
            ("primary", "cold", "validation", "reconciliation"), "text"), presentation="v4-paging",
            providers={"claude": dict(account="a", home="/h", model="m", effort="e", permission_mode="p")})
        for kind, merge_base, expected in (("primary", self.old, True), ("reconciliation", self.old, True),
                                           ("cold", self.old, False), ("validation", self.old, False),
                                           ("primary", self.new, False), ("primary", None, False)):
            with self.subTest(kind=kind, merge_base=merge_base), \
                    patch("review_inference.render_inputs") as render:
                path = self.attempt()
                job = dict(repository=REPO, head=self.new, merge_base=merge_base, provider="claude", kind=kind,
                           env={"REVIEW_ROOT": str(self.root / "root"), "REVIEW_BASE": "/a/stray/one"})
                prepare(self.store, path, job, config)
                render.assert_called_once()
                base = str(Path(job["checkout"]["slot"]) / "base")
                self.assertEqual(job["env"]["REVIEW_BASE"], base if expected else "")
                self.assertEqual(base in job["cli_command"], expected)
                from review_inference import base_lines
                self.assertEqual(len(base_lines(job)), int(expected))

    def test_a_shadow_pass_gets_paths_of_its_own(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("shadow_paths", BIN / "review-shadow.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        job = dict(worktree="/d/checkouts/r/0/wt", checkout={"slot": "/d/checkouts/r/0"},
                   env={"PATH": "/d/checkouts/r/0/wt/Tools/autotest:/bin", "TMPDIR": "/d/runs/a/scratch"})
        self.assertEqual(module.relocated(job, "/d/runs/a", Path("/s")), dict(
            worktree="/s/wt", env={"PATH": "/s/wt/Tools/autotest:/bin", "TMPDIR": "/s/scratch"}))
        self.assertIn("checkout", job)


if __name__ == "__main__":
    unittest.main()
