#!/usr/bin/env python3
"""Garbage collector for the review store: reachability first, age second.

An attempt directory is pinned while any PR's claim names it (carried passes
are copied from it at promotion), or while its run is still live. Unpinned
attempts of finished runs lose their evidence and build trees but keep the
records the dashboard and audits read. Runs older than OLD_RUN_DAYS keep only
their summaries. A finished run's own files lose their copies of what it
reviewed. A finished run that launched no attempt goes after
EMPTY_RUN_DAYS, except the newest of its kind. An unpinned attempt whose
payload is proved gone loses its scratch within the hour, except files its
result cites; that needs no idle moment. Anything at the
top of the store that the store does not own is litter from passes told to work "under REVIEW_DATA"; it goes once it
is quiet, unless a live process is using it.

Receipts, state.db and generations are never touched here.

Reports by default; --apply deletes. Statistics go to gc/last.json."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from review_checkout import idle  # noqa: E402
from review_guardian import alive, payload_gone, scratch_waste  # noqa: E402
from review_lock import acquire, canonical, region, try_lock  # noqa: E402
from review_run import light_states, packed  # noqa: E402
from review_schema import FILES  # noqa: E402
from review_store import atomic, digest  # noqa: E402

# what the store and its runtime own at its top level
OWNED = {
    "runs", "receipts", "outbox", "results", "pages", "landing",
    "owners", "metrics", "gc", "references", "mirror", "locks", "observation.json",
    "drain-recovery.json", "recovery.json", "runs.html", "tmp", "scratch",
    "held", "handoff", "legacy-facts.json", "quota.json", "stub-deliveries",
    "drain.lock", "drain-last.json", "http-cache", "receipts.db", "receipts.db-wal", "receipts.db-shm",
    "recovered.json", "followup-coverage.json",
    "state.db", "state.db-wal", "state.db-shm", "state.db.daily", "state.db.new", "state.db.import",
    # what state.db replaced: deleted by hand, or not yet imported
    "retired", "operations", "membership",
    # review-shadow.py prunes its own
    "shadow",
    "checkouts",
}
# Caches agents made inside the store before passes were given shared ones
# under $REVIEW_ROOT/cache are litter like the rest once they go quiet.
# the retired prompt-driven path's work directories; removed only with --legacy
LEGACY = ("fu_", "allrun", "aireview-", "aireview_", "followup-", "allruns-")
# records the dashboard reads, and the guardian's proofs that cleanup needs
PROOFS = {"job.json", "status.json", "launch.json", "manager.json", "empty.json"}
# small records kept as long as the attempt itself, in old runs too
METRICS = {"context.json"}
KEEP = PROOFS | METRICS | {"payload.log", *FILES.values()}
EVIDENCE_DAYS = 2
LITTER_DAYS = 2
SCRATCH_DAYS = 7
# an accepted claim keeps its attempts' build trees this long after they end
PINNED_SCRATCH_DAYS = 2
OLD_RUN_DAYS = 30
# an hourly sweep that finds nothing to review leaves a run record each time
EMPTY_RUN_DAYS = 1
GONE_RUN_DAYS = 90
VENV_DAYS = 14
# every reader falls back to the ledger, which keeps the file's write time;
# a file only saves a query, so keep only the receipts the drain touches most
RECEIPT_DAYS = 2
# a checkout slot no pass has borrowed for this long
CHECKOUT_DAYS = 7
HTTP_CACHE_DAYS = 14


def load(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def tally(path):
    """Files and bytes under path, without following links."""
    files = size = 0
    stack = [str(path)]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        else:
                            files += 1
                            size += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return files, size


def newer_than(path, cutoff):
    """True if anything under path was modified after cutoff (stops early)."""
    stack = [str(path)]
    try:
        if os.lstat(path).st_mtime > cutoff:
            return True
    except OSError:
        return False
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if st.st_mtime > cutoff:
                        return True
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
        except OSError:
            pass
    return False


def in_use():
    """Working directories and open files of every process we can see."""
    paths = set()
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            paths.add(os.readlink("/proc/%s/cwd" % pid))
        except OSError:
            continue
        try:
            for fd in os.listdir("/proc/%s/fd" % pid):
                try:
                    paths.add(os.readlink("/proc/%s/fd/%s" % (pid, fd)))
                except OSError:
                    pass
        except OSError:
            pass
    return paths


def used(path, paths):
    path = os.path.realpath(path)
    prefix = path.rstrip("/") + "/"
    return any(p == path or p.startswith(prefix) for p in paths)


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from strings(v)


def pinned_attempts(data):
    """Every attempt any PR's current claim or any owner record names."""
    return pins_in(data, [*Path(data, "results").glob("*/*/*/claim.json"), *Path(data, "owners").glob("*.json")])


def pins_in(data, records):
    """The attempts these records name. An unreadable record stops the
    collector: a lost pin is a lost pass."""
    pins = set()
    runs = os.path.realpath(os.path.join(data, "runs")) + "/"
    for record in records:
        value = load(record)
        if value is None:
            if record.exists():
                raise SystemExit("unreadable %s: not collecting" % record)
            continue
        for text in strings(value):
            if text.startswith("/"):
                real = os.path.realpath(text)
                if real.startswith(runs) and "/attempts/" in real:
                    pins.add(real.split("/attempts/")[0] + "/attempts/" + real.split("/attempts/")[1].split("/")[0])
    return pins


def cleaned(attempt):
    """Proof the attempt's processes are gone: a terminal status, written only
    once cleanup found the payload empty; a launch in an earlier boot, since
    nothing survives a reboot; or, for a guardian that died, systemd's word
    that its unit is gone. A missing status alone proves nothing."""
    status = load(attempt / "status.json")
    if status and status.get("state") == "terminal":
        return True
    return payload_gone(attempt)


def live(record_path):
    record = load(record_path, {})
    return bool(record) and alive(record)


def run_kind(run):
    """The tag a run directory is named for: all-20261010_061301-f5fd967c3bd5 is all."""
    parts = run.name.rsplit("-", 2)
    return parts[0] if len(parts) == 3 else run.name


def empty_run(run, now):
    """A finished run that launched no attempt and had no damaged delivery:
    its record says only that there was nothing to do."""
    if any(run.glob("attempts/*")):
        return False
    summary = load(run / "summary.json", {})
    return (summary.get("state") == "complete" and summary.get("attempts") == []
            and not summary.get("delivery_damaged")
            and now - (summary.get("heartbeat") or now) > EMPTY_RUN_DAYS * 86400)


def run_finished(run, now):
    if live(run / "controller.json"):
        return False
    summary = load(run / "summary.json", {})
    if summary.get("state") == "complete":
        return True
    beat = summary.get("heartbeat") or load(run / "run.json", {}).get("created") or 0
    return now - beat > 86400


def run_facts(record):
    """What collection needs of a run's record, or None if it is damaged."""
    if not isinstance(record, dict):
        return None
    created, configuration = record.get("created"), record.get("configuration", {})
    clones = configuration.get("reference_clones", {}) if isinstance(configuration, dict) else None
    if not isinstance(clones, dict) or not all(isinstance(p, str) for p in clones.values()):
        return None
    if created is not None and type(created) not in (int, float):
        return None
    facts = dict(created=created, references=sorted(set(clones.values())), thin=record.get("thin") is True)
    try:
        digest(facts)                           # the index must be able to hold it
        float(created or 0)
    except (ValueError, OverflowError):
        return None
    return facts


class GC:
    def __init__(self, data, apply, legacy, cache, budget=600):
        self.data, self.apply, self.legacy = Path(data), apply, legacy
        self.roots = (os.path.realpath(data) + "/", os.path.realpath(cache) + "/")
        self.root_fds = {}
        self.now = time.time()
        self.budget = budget
        self.deadline = time.monotonic() + budget
        self.removed = {}
        self.skipped = {}
        self.created = {}           # when each run began, from its record
        self.thinned = set()        # runs whose record has no review inputs left
        self.unreadable = set()     # runs whose record cannot be read: never expired or trimmed

    def begin(self):
        """Ages and the deletion budget count from when the fence is held,
        not from a start that may have waited most of an hour for it."""
        self.now = time.time()
        self.deadline = time.monotonic() + self.budget

    def spent(self):
        return self.apply and time.monotonic() > self.deadline

    def remaining(self):
        return max(0, self.deadline - time.monotonic())

    @staticmethod
    def walk_open(start_fd, parts):
        """Open each component below start_fd refusing links (no trailing
        slash, so O_NOFOLLOW really refuses a directory link)."""
        fd = os.dup(start_fd)
        try:
            for part in filter(None, parts):
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = nxt
            return fd
        except OSError:
            os.close(fd)
            raise

    def root_fd(self, root):
        """The store or cache root, opened once from / one component at a
        time without following links, and kept for the whole collection."""
        if root not in self.root_fds:
            top = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
            try:
                self.root_fds[root] = self.walk_open(top, root.strip("/").split("/"))
            finally:
                os.close(top)
        return self.root_fds[root]

    def parent_fd(self, path):
        """A descriptor for path's parent, opened one component at a time from
        a verified root without following any link, so no ancestor swapped
        for a symlink can carry the deletion elsewhere."""
        for root in self.roots:
            if (str(path.parent) + "/").startswith(root):
                parts = str(path.parent)[len(root):].split("/") if str(path.parent) + "/" != root else []
                return self.walk_open(self.root_fd(root), parts)
        raise OSError("outside the store")

    def remove(self, rule, path):
        if self.spent():
            self.skip(rule, "time budget spent")
            return
        try:
            parent = self.parent_fd(path)
        except OSError:
            self.skip(rule, "outside the store, or reached through a link")
            return
        try:
            st = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            directory = stat.S_ISDIR(st.st_mode)
            files, size = tally(path) if directory else (1, st.st_size)
            if self.spent():
                self.skip(rule, "time budget spent")
                return
            r = self.removed.setdefault(rule, [0, 0, 0])
            r[0] += 1
            r[1] += files
            r[2] += size
            if self.apply:
                if directory:
                    shutil.rmtree(path.name, dir_fd=parent, ignore_errors=True)
                else:
                    os.unlink(path.name, dir_fd=parent)
        except OSError:
            pass
        finally:
            os.close(parent)

    def skip(self, rule, why):
        self.skipped.setdefault(rule, {}).setdefault(why, 0)
        self.skipped[rule][why] += 1

    def any_live(self):
        """A run or a guardian is live: shared caches and litter may be in use
        by something that has not opened them yet, so their rules wait."""
        for run in self.data.glob("runs/*"):
            if live(run / "controller.json"):
                return True
            for attempt in run.glob("attempts/*"):
                if live(attempt / "status.json") or live(attempt / "manager.json"):
                    return True
                # launched but never proved empty: its payload may still run,
                # or start, and open shared caches, whatever the run's age
                if (attempt / "launch.json").exists() and not cleaned(attempt):
                    self.unresolved = getattr(self, "unresolved", []) + [str(attempt)]
        return bool(getattr(self, "unresolved", None))

    def orphan(self, attempt, pins, processes):
        """An attempt that preparation began (a worktree, perhaps inputs) but
        whose job was never published: no claim names it, no guardian ever
        ran for it, nothing uses it, and it is past the quiet period."""
        if os.path.realpath(attempt) in pins:
            return False
        if any((attempt / name).exists() for name in ("job.json", "launch.json", "status.json", "manager.json")):
            return False
        return not newer_than(attempt, self.now - EVIDENCE_DAYS * 86400) and not used(attempt, processes)

    def keep(self, path, value):
        """Save what only makes the next pass quicker: failing to, on a full
        disk above all, must not stop this one."""
        try:
            atomic(path, value)
        except OSError as error:
            self.skip(path.name, "not saved: %s" % error)

    def remember_references(self):
        """The reference clones whose worktree registrations GC prunes: the
        default location, every clone a run's configuration names, and every
        clone seen before, recorded before any run can expire this pass so a
        retry survives the expiry of the last run naming one."""
        known = self.data / "gc" / "references.json"
        references = {Path(p) for p in (load(known, []) or []) if isinstance(p, str)}
        references |= set(self.data.glob("references/*"))
        # Index only the two fields GC needs. A run record is atomically
        # replaced, including on phase changes. A missing or damaged index
        # costs a rescan, and never authorises deleting a run on its own.
        index = self.data / "gc" / "run-metadata.json"
        old = load(index)
        try:
            sound = isinstance(old["runs"], dict) and old["digest"] == digest(old["runs"])
        except (KeyError, TypeError, ValueError):
            sound = False
        if not sound:
            old = {"runs": {}}
        entries = {}
        for run in self.data.glob("runs/*/run.json"):
            if self.spent():
                # Preserve partial progress, but never expire a run before
                # its reference clones have been recorded.
                self.references_saved = False
                self.references = []
                self.skip("orphan attempt", "time budget spent")
                partial = dict(old["runs"], **entries)
                self.keep(index, dict(runs=partial, digest=digest(partial)))
                return
            try:
                info = run.stat()
            except OSError:
                self.unreadable.add(run.parent)
                continue
            key = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
            item = old["runs"].get(run.parent.name)
            if not item or item.get("key") != key:
                facts = run_facts(load(run))
                if facts is None:
                    # it may name a clone nothing else does
                    self.unreadable.add(run.parent)
                    continue
                item = dict(key=key, **facts)
            entries[run.parent.name] = item
            self.created[run.parent] = item["created"]
            if item.get("thin"):
                self.thinned.add(run.parent)
            references.update(map(Path, item["references"]))
        if self.apply and entries != old["runs"]:
            self.keep(index, dict(runs=entries, digest=digest(entries)))
        self.references = sorted(r for r in references if (r / ".git").exists())
        self.references_saved = True
        if self.apply:
            # durably, replacing the old record only whole: if it cannot be
            # saved, no run expires this pass, so no clone is forgotten
            try:
                known.parent.mkdir(parents=True, exist_ok=True)
                temporary = known.with_name(known.name + ".tmp")
                with open(temporary, "w") as stream:
                    stream.write(json.dumps([str(r) for r in self.references]))
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, known)
                directory = os.open(known.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except OSError as error:
                self.references_saved = False
                self.skip("expired run", "reference clones not recorded: %s" % error)

    def prune_worktrees(self):
        """Drop the reference clones' registrations of worktrees whose
        directories are gone, as orphan attempts' are; every apply, so a
        prune that failed last time is retried."""
        if not self.apply:
            return
        for reference in getattr(self, "references", []):
            # within the budget: a run waiting for the fence gives up at 900 s
            if self.spent():
                self.skip("orphan attempt", "time budget spent")
                return
            try:
                subprocess.run(["git", "-C", str(reference), "worktree", "prune"],
                               capture_output=True, timeout=min(120, self.remaining()), check=True)
            except (OSError, subprocess.SubprocessError):
                self.skip("orphan attempt", "worktree prune failed in %s" % reference)

    def settled_attempt(self, attempt, pins, processes):
        """Why an attempt must stay, or None. Its guardian must have finished
        cleanup (a terminal status): a dead guardian alone does not prove its
        payload's processes are gone."""
        if os.path.realpath(attempt) in pins:
            return "named by a claim"
        if live(attempt / "status.json") or live(attempt / "manager.json"):
            return "guardian alive"
        if (attempt / "wt").exists():
            return "worktree present"
        if not cleaned(attempt):
            return "no cleanup proof"
        if newer_than(attempt, self.now - EVIDENCE_DAYS * 86400) or used(attempt, processes):
            return "recent"
        return None

    def thin(self, run):
        """Drop the review inputs from a finished run's own files: tens of
        megabytes that only resuming it could need."""
        if load(run / "summary.json", {}).get("state") != "complete":
            return
        # one that cannot be read is not one that is empty
        record, states = load(run / "run.json"), load(run / "state.json")
        if not isinstance(record, dict) or not isinstance(states, dict):
            self.skip("finished run record", "unreadable")
            return
        try:
            # run.json last: it says the work is done
            for path, value in ((run / "state.json", light_states(states)), (run / "run.json", packed(record, True))):
                if not path.exists():
                    continue
                before = path.stat()
                if self.apply:
                    atomic(path, value)
                    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                    size = path.stat().st_size
                else:
                    size = len(json.dumps(value))
                r = self.removed.setdefault("finished run record", [0, 0, 0])
                r[0] += path.name == "run.json"
                r[2] += before.st_size - size
        except (OSError, ValueError, TypeError, AttributeError) as error:
            self.skip("finished run record", "not rewritten: %s" % type(error).__name__)

    def attempts(self, pins, processes):
        if (self.data / "runs").is_symlink():
            self.skip("attempt evidence", "runs is a symlink")
            return
        runs = sorted(self.data.glob("runs/*"))
        newest = {run_kind(run): run for run in runs}
        for run in runs:
            if self.spent():
                return
            if not run.is_dir() or run.is_symlink() or (run / "attempts").is_symlink():
                continue
            if run in self.unreadable:
                self.skip("attempt evidence", "run record unreadable")
                continue
            if not run_finished(run, self.now):
                self.skip("attempt evidence", "run live")
                continue
            if newest[run_kind(run)] != run and empty_run(run, self.now) and not used(run, processes):
                self.remove("empty run", run)
                continue
            created = self.created.get(run)
            if not created:
                created = load(run / "run.json", {}).get("created") or run.stat().st_mtime
            old = self.now - created > OLD_RUN_DAYS * 86400
            attempts = [a for a in sorted(run.glob("attempts/*")) if a.is_dir() and not a.is_symlink()]
            if self.now - created > GONE_RUN_DAYS * 86400 and not used(run, processes) \
                    and getattr(self, "references_saved", True):
                # the whole run only when every attempt in it could go
                held = [why for why in (self.settled_attempt(a, pins, processes) for a in attempts) if why]
                if not held:
                    self.remove("expired run", run)
                    continue
            if run not in self.thinned and self.created.get(run):
                self.thin(run)
            for attempt in attempts:
                if self.orphan(attempt, pins, processes):
                    self.remove("orphan attempt", attempt)
                    self.orphans = True
                    continue
                why = self.settled_attempt(attempt, pins, processes)
                if why:
                    self.skip("attempt evidence", why)
                    continue
                keep = PROOFS | METRICS if old else KEEP
                for entry in attempt.iterdir():
                    if entry.name not in keep:
                        self.remove("old run" if old else "attempt evidence", entry)

    def finished_scratch(self, processes):
        """Build trees in attempts whose payload is proved gone and that no
        claim names. Later passes read an attempt's directory only through
        its PR's claim, so this needs no idle moment: holding the PR's lock
        keeps that claim from naming the attempt while it is cut. Files the
        result cites stay: promotion copies them."""
        if (self.data / "runs").is_symlink():
            self.skip("finished scratch", "runs is a symlink")
            return
        # permit owners name attempts too, not only the PR's region
        owned = pins_in(self.data, list((self.data / "owners").glob("*.json")))
        # Rotate after a budget expiry. Rechecking the oldest attempts
        # first on every pass can leave newer build trees untouched forever.
        cursor = self.data / "gc" / "scratch-next.json"
        start = load(cursor, "")
        if not isinstance(start, str):
            start = ""
        for scratch in sorted(self.data.glob("runs/*/attempts/*/scratch"),
                              key=lambda p: (str(p) < start, str(p))):
            if self.spent():
                self.keep(cursor, str(scratch))
                self.skip("finished scratch", "time budget spent")
                return
            attempt = scratch.parent
            if any(p.is_symlink() for p in (scratch, attempt, attempt.parent, attempt.parent.parent)):
                continue
            try:
                with os.scandir(scratch) as entries:
                    if next(entries, None) is None:
                        continue
            except OSError:
                continue
            if not cleaned(attempt) or live(attempt / "status.json") or live(attempt / "manager.json"):
                self.skip("finished scratch", "payload not proved gone")
                continue
            if used(attempt, processes):
                self.skip("finished scratch", "in use")
                continue
            try:
                pr = canonical(load(attempt / "job.json", {}).get("pr"))
                repo, number = pr[3:].split("#")
            except (ValueError, TypeError, AttributeError):
                self.skip("finished scratch", "no PR in its job")
                continue
            lock = try_lock(self.data / "locks", pr) if self.apply else None
            if self.apply and lock is None:
                self.skip("finished scratch", "PR busy")
                continue
            try:
                results = self.data / "results" / repo / number
                real = os.path.realpath(attempt)
                if real in owned or real in pins_in(self.data, [self.data / "owners" / (str(region(pr)) + ".json")]):
                    self.skip("finished scratch", "named by a claim")
                    continue
                if real in pins_in(self.data, [results / "claim.json"]) and not self.accepted_long_ago(results, attempt):
                    self.skip("finished scratch", "named by a claim")
                    continue
                waste = scratch_waste(attempt)
                if waste is None:
                    self.skip("finished scratch", "result unreadable")
                    continue
                for path in waste:
                    self.remove("finished scratch", path)
            finally:
                if lock:
                    lock.close()

    def accepted_long_ago(self, results, attempt):
        """The claim naming this attempt reached a promoted generation (its
        status stays active after promotion, so the generation decides) and
        the attempt ended days ago. A later claim carrying the pass reads
        only its job, status, result and cited files, which stay."""
        claim = load(results / "claim.json")
        current = load(results / "current")
        try:
            if current["generation"] < claim["generation"]:
                return False
            ended = (attempt / "status.json").stat().st_mtime
        except (OSError, KeyError, TypeError):
            return False
        return ended < self.now - PINNED_SCRATCH_DAYS * 86400

    def litter(self, processes):
        cutoff = self.now - LITTER_DAYS * 86400
        for entry in sorted(self.data.iterdir()):
            if self.spent():
                return
            name = entry.name
            # store state is JSON at the top; an unknown one is kept, not guessed at
            if name in OWNED or name.endswith(".json"):
                continue
            if name.startswith(LEGACY):
                if not self.legacy:
                    self.skip("legacy work dirs", "needs --legacy")
                elif used(entry, processes) or newer_than(entry, cutoff):
                    self.skip("legacy work dirs", "in use or recent")
                else:
                    self.remove("legacy work dirs", entry)
                continue
            if used(entry, processes):
                self.skip("litter", "in use")
            elif newer_than(entry, cutoff):
                self.skip("litter", "recent")
            elif used(entry, in_use()):          # look again just before
                self.skip("litter", "in use")
            else:
                self.remove("litter", entry)

    def scratch(self, processes):
        cutoff = self.now - SCRATCH_DAYS * 86400
        for area in ("tmp", "scratch"):
            if (self.data / area).is_symlink():
                self.skip(area, "symlink")
                continue
            for entry in sorted((self.data / area).glob("*")):
                if self.spent():
                    return
                if used(entry, processes):
                    self.skip(area, "in use")
                elif newer_than(entry, cutoff):
                    self.skip(area, "recent")
                else:
                    self.remove(area, entry)

    def venvs(self, cache, processes):
        """Shared virtualenvs nobody has touched in VENV_DAYS."""
        cutoff = self.now - VENV_DAYS * 86400
        if Path(cache, "venvs").is_symlink():
            self.skip("venvs", "symlink")
            return
        for entry in sorted(Path(cache, "venvs").glob("*")):
            if self.spent():
                return
            if used(entry, processes):
                self.skip("venvs", "in use")
            elif newer_than(entry, cutoff):
                self.skip("venvs", "recent")
            else:
                self.remove("venvs", entry)

    def checkouts(self, processes):
        """Checkout slots left over from a busier week."""
        cutoff = self.now - CHECKOUT_DAYS * 86400
        if (self.data / "checkouts").is_symlink():
            self.skip("checkouts", "symlink")
            return
        for slot in sorted(self.data.glob("checkouts/*/[0-9]*")):
            if self.spent():
                return
            if slot.is_symlink() or slot.parent.is_symlink():
                self.skip("checkouts", "symlink")
            elif not idle(slot) or used(slot, processes):
                self.skip("checkouts", "in use")
            elif slot.stat().st_mtime > cutoff:         # each lease renames a file in it
                self.skip("checkouts", "recent")
            else:
                self.remove("checkouts", slot)

    def http_cache(self, processes):
        """Conditional-request cache entries not used for HTTP_CACHE_DAYS: a
        lost entry only costs one full answer from GitHub."""
        cache = self.data / "http-cache"
        if cache.is_symlink():
            return
        cutoff = self.now - HTTP_CACHE_DAYS * 86400
        for shard in sorted(cache.glob("*")):
            if shard.is_symlink() or not shard.is_dir():
                continue
            for entry in shard.glob("*.json"):
                if self.spent():
                    return
                try:
                    if entry.stat().st_mtime < cutoff:
                        self.remove("http cache", entry)
                except OSError:
                    pass

    def receipts(self):
        """Move old receipt files into the store's ledger: a quarter of a
        million small files become rows, each found by the same lookup."""
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from review_store import Store
        cutoff = self.now - RECEIPT_DAYS * 86400
        if not self.apply:
            n = sum(1 for e in os.scandir(self.data / "receipts")
                    if e.name.endswith(".json") and e.stat().st_mtime < cutoff)
            self.removed["receipts to ledger"] = [n, n, 0]
            return
        moved = Store(self.data).compact_receipts(cutoff, limit=100000, deadline=self.deadline)
        self.removed["receipts to ledger"] = [moved, moved, 0]

    def stats(self):
        areas = {}
        for entry in self.data.iterdir():
            if entry.is_dir() and not entry.is_symlink():
                key = entry.name if (entry.name in OWNED) else (
                    "legacy" if entry.name.startswith(LEGACY) else "litter")
                files, size = tally(entry)
                a = areas.setdefault(key, [0, 0])
                a[0] += files
                a[1] += size
        return {k: dict(files=v[0], bytes=v[1]) for k, v in sorted(areas.items(), key=lambda kv: -kv[1][0])}


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--data", default=os.environ.get("REVIEW_DATA", os.path.expanduser("~/review/data")))
    p.add_argument("--apply", action="store_true", help="delete; without it, only report")
    p.add_argument("--legacy", action="store_true", help="also remove the retired path's work directories")
    p.add_argument("--stats", action="store_true", help="count files and bytes per area afterwards")
    p.add_argument("--cache", default=os.path.join(os.environ.get("REVIEW_ROOT", os.path.expanduser("~/review")), "cache"))
    p.add_argument("--budget", type=float, default=600, help="seconds of deletion while admission is held")
    p.add_argument("--wait", type=float, default=2400, help="seconds to wait for a moment with no controller")
    p.add_argument("--root", default=os.environ.get("REVIEW_ROOT", os.path.expanduser("~/review")))
    a = p.parse_args()
    data = os.path.realpath(a.data)
    if a.apply:
        # a collector that waited long can still be going at the next hour's
        os.makedirs(os.path.join(data, "gc"), exist_ok=True)
        running = open(os.path.join(data, "gc", "collector.lock"), "a")
        try:
            fcntl.flock(running, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("another collector is running")
            return
    gc = GC(data, a.apply, a.legacy, a.cache, a.budget)
    started = time.monotonic()
    # needs no fence, so it goes first, on its own budget
    gc.finished_scratch(in_use())
    # Deleting holds the admission fence: with "pause" held exclusively no
    # run can start (run-reviewprs.sh defers it to its next slot), so nothing
    # can begin using what is being removed. Collection happens only when no
    # run or guardian is live, with pins read under the fence.
    # Every controller holds "maintenance" shared for its life (taken right
    # after its run lock), so holding it exclusively means no run is going and
    # none can start, resume or recover until it is released.
    # Hourly runs overlap, so wait for a gap between them: polling holds
    # nothing, and a run starting meanwhile waits up to 900 s for the fence,
    # longer than the deletion budget.
    asked = time.monotonic()
    fence = acquire(os.path.join(data, "locks"), "maintenance", time.monotonic() + a.wait) if a.apply else None
    waited = time.monotonic() - asked
    gc.begin()
    legacy = None
    try:
        if a.apply:
            # The retired path's run lock, where its runner takes it: while a
            # retired runner holds it, it may use any shared area, so nothing
            # is collected at all.
            try:
                legacy = open(os.path.join(a.root, "etc", "reviewprs.lock"), "a")
                fcntl.flock(legacy, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                if legacy:
                    legacy.close()
                legacy = None
        if a.apply and fence is None:
            gc.skip("all rules", "a controller held the maintenance lock for the whole wait")
        elif a.apply and legacy is None:
            gc.skip("all rules", "the retired path's run lock is held")
        elif gc.any_live():
            gc.skip("all rules", "a run or guardian is live, or a launched attempt is unresolved")
        else:
            processes = in_use()
            gc.remember_references()
            gc.attempts(pinned_attempts(data), processes)
            gc.checkouts(processes)
            gc.prune_worktrees()
            gc.litter(processes)
            gc.scratch(processes)
            gc.venvs(os.path.realpath(a.cache), processes)
            gc.http_cache(processes)
            gc.receipts()
    finally:
        for fd in gc.root_fds.values():
            os.close(fd)
        if legacy:
            legacy.close()
        if fence:
            fence.close()
    report = dict(at=gc.now, applied=a.apply, waited=round(waited), unresolved=getattr(gc, "unresolved", [])[:20],
                  removed={k: dict(entries=v[0], files=v[1], bytes=v[2]) for k, v in gc.removed.items()},
                  skipped=gc.skipped)
    if a.stats:
        report["areas"] = gc.stats()
        report["summary"] = "%d files, %.1f GB" % (sum(x["files"] for x in report["areas"].values()),
                                                   sum(x["bytes"] for x in report["areas"].values()) / 1e9)
    report["seconds"] = round(time.monotonic() - started)
    a.data = data
    os.makedirs(os.path.join(a.data, "gc"), exist_ok=True)
    # its own temporary: a collector that waited can finish beside the next
    tmp = os.path.join(a.data, "gc", "last.json.%d.tmp" % os.getpid())
    with open(tmp, "w") as f:
        json.dump(report, f, indent=1)
    os.replace(tmp, os.path.join(a.data, "gc", "last.json"))
    verb = "removed" if a.apply else "would remove"
    for rule, r in report["removed"].items():
        print("%s %-18s %6d entries %9d files %8.2f GB" % (verb, rule, r["entries"], r["files"], r["bytes"] / 1e9))
    for rule, why in report["skipped"].items():
        print("kept   %-18s %s" % (rule, why))
    if a.stats:
        print("store now:", report["summary"])


if __name__ == "__main__":
    main()
