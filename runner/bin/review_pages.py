"""The pages that list PRs: what each shows now, and which are owed an upload.

One row per page and one per PR on a page, in state.db, changed in place, so
seeing the same PRs again adds nothing. A page is owed while its changed count
is ahead of its published one; there is no queue. An upload may be repeated,
so nothing records one beyond that count.

Take no page or PR lock, and render or send nothing, inside write()."""
from contextlib import contextmanager
import datetime
import json
import os
import re
import sqlite3
import sys
import threading
import time
import uuid

import review_metrics
from review_lock import canonical, try_lock

FOLLOWUPS = re.compile(r"page:[^/]+/DevCallReviews/followups/(?:([^/]+)/)?devcall_pr_reviews\.html")
DATED = re.compile(r"(page:[^/]+/DevCallReviews/(\d{4})[-_](\d{2})[-_](\d{2}))/(?:([^/]+)/)?devcall_pr_reviews\.html")
# a dated page's rows are kept this many days after its date
KEEP_DAYS = 2


def progress_rank(progress):
    """Order of the steps of one observation: discovery, then reuse or a
    refresh, then the outcome."""
    if progress is None:
        return -1
    if progress == "discovery":
        return 0
    if progress == "reuse" or str(progress).startswith("refresh-"):
        return 1
    return 2


def listing(intent):
    """Whether a review's intent is for a page that lists PRs. Reviews from
    before state.db carry these; the rows here replace them."""
    return intent["kind"] in ("projection", "annotation") or intent["kind"] == "publish" and not intent.get("retained")


def landing_of(page):
    """The page that links a dated label page, if this is one."""
    match = DATED.fullmatch(page)
    return match[1] + "/devcall_pr_reviews.html" if match and match[5] else None


def past(page):
    """A page nothing may change any more: its rows may have gone, and the page
    served is its record. Followup pages used to be one for each run."""
    match = FOLLOWUPS.fullmatch(page)
    if match and match[1]:
        return True
    match = DATED.fullmatch(page)
    try:
        return bool(match) and datetime.date(*map(int, match.group(2, 3, 4))) < \
            datetime.date.today() - datetime.timedelta(days=KEEP_DAYS)
    except ValueError:
        return False


def merge(old, patch, current, over=False):
    """A PR's row on a page after an observation of it. Tickets order the
    observations; current is the PR's accepted review. On the page of an
    earlier day (over) a PR already listed keeps what it has, a review or none,
    unless this is the outcome of another."""
    old = old or {"ticket": -1, "removed": True}
    row = dict(old)
    if "ticket" in patch and patch["ticket"] > old["ticket"]:
        row.update(ticket=patch["ticket"], removed=patch["removed"])
        for field in ("ci", "progress", "unreachable"):
            if field in patch:
                row[field] = patch[field]
        if "progress" in patch:
            row["step"] = progress_rank(patch["progress"])
            # rediscovery learns nothing about the review: a listed
            # row keeps showing its last outcome until the next one
            if (patch["progress"] == "discovery" and not old.get("removed")
                    and progress_rank(old.get("progress")) > 0):
                row["progress"] = old["progress"]
        else:
            row.pop("step", None)
        if not row["removed"] and current and not (over and not old["removed"]):
            row["generation"] = max(row.get("generation", 0), current["generation"])
    elif ("ticket" in patch and patch["ticket"] == old["ticket"] and "progress" in patch
          and progress_rank(patch["progress"]) > old.get("step", progress_rank(old.get("progress")))):
        # the same observation, a later step of it (discovery, then
        # its outcome), in whichever order the two are merged; step
        # is how far this ticket got, whatever progress it still shows
        row.update(progress=patch["progress"], step=progress_rank(patch["progress"]))
    if "generation" in patch and not row["removed"]:
        if not current or patch["generation"] > current["generation"]:
            raise ValueError("listed before promotion")
        if not (over and not old["removed"] and patch.get("progress") in ("reuse", "reused")):
            row["generation"] = max(row.get("generation") or 0, patch["generation"])
    return row


class NotLoaded(Exception):
    """A row changed to a review not yet read; read it outside the transaction."""


class Facts:
    """What a page shows of a PR besides its row, read once."""
    def __init__(self, store, pr):
        from review_store import read
        self.store, self.pr, self.shown, self.sealed = store, pr, {}, False
        self.current, self.claim = store.current(pr), store.claim(pr)
        self.recorded = read(store.root / "legacy-facts.json", {})

    def load(self, generation):
        if generation not in self.shown:
            # checked against its digest when rendered
            self.shown[generation] = self.store.pages.review(self.pr, generation, check=False)
        return self.shown[generation]

    def view(self, page, row):
        """A digest of what a page shows for a row, by the renderer's rules."""
        from review_render import row_view
        from review_store import digest, over
        if not row or row.get("removed"):
            return digest(None)
        if self.sealed and row.get("generation") not in self.shown:
            raise NotLoaded(self, row.get("generation"))
        bundle, receipts = self.load(row.get("generation"))
        return digest(row_view(row, bundle, self.claim, receipts,
                               self.recorded if bundle and bundle.get("legacy") else None, over(page)))


class Pages:
    BATCH = 200                 # rows changed by one transaction

    def __init__(self, store):
        self.store, self.path = store, store.root / "state.db"
        self.made = store.root / "state-made.json"
        self.mutex, self.connection = threading.RLock(), None

    def db(self):
        if self.connection is None:
            from review_store import atomic
            if not self.path.exists():
                if self.made.exists():
                    raise OSError("state.db is missing: finish review-pages-import.py, or restore state.db.daily")
                if any(any((self.store.root / old).glob("*.json")) for old in ("membership", "operations")):
                    raise OSError("no state.db: run review-pages-import.py")
            db = sqlite3.connect(self.path, timeout=60, isolation_level=None, check_same_thread=False)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("""CREATE TABLE IF NOT EXISTS page(
                page TEXT PRIMARY KEY, changed INTEGER NOT NULL DEFAULT 0, published INTEGER NOT NULL DEFAULT 0,
                settings TEXT, seen INTEGER NOT NULL DEFAULT -1, since REAL NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
                failures INTEGER NOT NULL DEFAULT 0, error TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS listing(
                page TEXT, pr TEXT, row TEXT NOT NULL, view TEXT NOT NULL, PRIMARY KEY(page, pr)) WITHOUT ROWID""")
            db.execute("CREATE INDEX IF NOT EXISTS listing_pr ON listing(pr)")
            # copies, to render from; each can be made again
            db.execute("""CREATE TABLE IF NOT EXISTS review(
                pr TEXT, generation INTEGER, version INTEGER NOT NULL, part TEXT NOT NULL, receipts TEXT,
                PRIMARY KEY(pr, generation)) WITHOUT ROWID""")
            db.execute("CREATE TABLE IF NOT EXISTS claim(pr TEXT PRIMARY KEY, stamp TEXT NOT NULL, claim TEXT NOT NULL) WITHOUT ROWID")
            if not self.made.exists():
                atomic(self.made, {"at": time.time()})
            self.connection = db
        return self.connection

    @contextmanager
    def reading(self):
        try:
            with self.mutex:
                yield self.db()
        except sqlite3.Error as error:
            raise OSError("state.db: %s" % error) from error

    @contextmanager
    def write(self):
        with self.reading() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                self.store.crash("pages_before_commit")
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
            self.store.crash("pages_committed")

    def update(self, facts, change):
        """change(db) in one transaction, with nothing read from the reviews
        while it is open."""
        while True:
            for f in facts:
                f.sealed = True
            try:
                with self.write() as db:
                    return change(db)
            except NotLoaded as error:
                f, generation = error.args
                f.load(generation)
            finally:
                for f in facts:
                    f.sealed = False

    def review(self, pr, generation, check=True):
        """What a page shows of an accepted review, and its comments' receipts.
        A review never changes, so it is read and checked against its digest,
        with all its evidence, only for the first page to show it."""
        from review_render import PART, bundle_at, comment_receipts, part
        from review_store import read
        if generation is None:
            return None, []
        kept = None
        if check or self.path.exists():         # the import reads reviews before there is one
            with self.reading() as db:
                kept = db.execute("SELECT part, receipts FROM review WHERE pr = ? AND generation = ? AND version = ?",
                                  (pr, generation, PART)).fetchone()
        if kept and kept["receipts"] is not None:
            return json.loads(kept["part"]), json.loads(kept["receipts"])
        if kept:
            bundle = json.loads(kept["part"])
        elif check:
            self.store.recheck(pr, generation)      # the copy outlives this process's earlier look
            bundle = bundle_at(self.store, pr, generation)
        else:
            bundle = read(self.store.pr_dir(pr) / "generations" / str(generation) / "bundle.json")
        receipts = comment_receipts(self.store, bundle)
        settled = all(receipts)         # nor does a receipt change, once there is one
        receipts = [{k: r.get(k) for k in ("url", "manual_command")} for r in receipts]
        # an imported review is small, and may be imported again
        if bundle and not bundle.get("legacy") and (settled if kept else check):
            bundle = part(bundle)
            self.keep("INSERT OR REPLACE INTO review VALUES(?, ?, ?, ?, ?)",
                      (pr, generation, PART, json.dumps(bundle), json.dumps(receipts) if settled else None))
        return bundle, receipts

    def claim(self, pr):
        """The generation and status of a PR's claim, read again only if the
        file, which is always replaced whole, is another."""
        path = self.store.pr_dir(pr) / "claim.json"
        try:
            info = path.stat()
        except FileNotFoundError:
            return None
        stamp = "%d %d %d" % (info.st_ino, info.st_size, info.st_mtime_ns)
        with self.reading() as db:
            kept = db.execute("SELECT claim FROM claim WHERE pr = ? AND stamp = ?", (pr, stamp)).fetchone()
        if kept:
            return json.loads(kept["claim"])
        claim = self.store.claim(pr)
        if claim:
            claim = {k: claim[k] for k in ("generation", "status")}
            self.keep("INSERT OR REPLACE INTO claim VALUES(?, ?, ?)", (pr, stamp, json.dumps(claim)))
        return claim

    def keep(self, sql, values):
        """Store a copy. It can be made again, so nothing waits for the disk."""
        with self.reading() as db:
            db.execute("PRAGMA synchronous=NORMAL")
            try:
                db.execute(sql, values)
            finally:
                db.execute("PRAGMA synchronous=FULL")

    def rows(self, page):
        """{pr: row} of a page, removed ones too."""
        with self.reading() as db:
            return {r["pr"]: json.loads(r["row"])
                    for r in db.execute("SELECT pr, row FROM listing WHERE page = ?", (canonical(page),))}

    def owed(self):
        """Pages to upload, longest waiting first."""
        with self.reading() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM page WHERE changed > published AND settings IS NOT NULL ORDER BY since, page")]

    @staticmethod
    def mark(db, page):
        db.execute("INSERT OR IGNORE INTO page(page) VALUES(?)", (page,))
        db.execute("UPDATE page SET since = CASE WHEN changed > published THEN since ELSE ? END, "
                   "changed = changed + 1 WHERE page = ?", (time.time(), page))

    def configure(self, db, page, settings, ticket):
        """Where a page goes is where its latest observer sends it. An upload
        to one server says nothing about another."""
        def place(text):
            return [(e.get("publish"), e.get("url")) for e in json.loads(text)["endpoints"].values()]
        text = json.dumps(settings, sort_keys=True)
        db.execute("INSERT OR IGNORE INTO page(page) VALUES(?)", (page,))
        old, seen = db.execute("SELECT settings, seen FROM page WHERE page = ?", (page,)).fetchone()
        if ticket < seen or (ticket, text) == (seen, old):
            return
        db.execute("UPDATE page SET settings = ?, seen = ? WHERE page = ?", (text, ticket, page))
        if text != old:
            if old is not None and place(old) != place(text):
                self.mark(db, page)

    def put(self, db, page, pr, row, facts):
        """Store a row; the page is owed if it would now show the PR otherwise."""
        old = db.execute("SELECT row, view FROM listing WHERE page = ? AND pr = ?", (page, pr)).fetchone()
        text, view = json.dumps(row, sort_keys=True), facts.view(page, row)
        if old is None:
            db.execute("INSERT INTO listing VALUES(?, ?, ?, ?)", (page, pr, text, view))
        elif (text, view) != tuple(old):
            db.execute("UPDATE listing SET row = ?, view = ? WHERE page = ? AND pr = ?", (text, view, page, pr))
        if view != (old["view"] if old else facts.view(page, None)):
            self.mark(db, page)

    def observe(self, changes):
        """Apply (page, pr, patch, delivery settings or None) in order.
        Returns the (pr, error) of PRs whose records could not be used."""
        from review_store import over
        facts, failed, ready = {}, {}, []
        for page, pr, patch, settings in changes:
            page, pr = canonical(page), canonical(pr)
            if past(page):
                continue
            if pr not in facts and pr not in failed:
                # read before the transaction, which is then short. Whoever
                # changes them later comes here again.
                try:
                    facts[pr] = Facts(self.store, pr)
                    current = (facts[pr].current or {}).get("generation")
                    with self.reading() as db:
                        old = [json.loads(r["row"]).get("generation")
                               for r in db.execute("SELECT row FROM listing WHERE pr = ?", (pr,))]
                    for generation in {current, *old}:
                        facts[pr].load(generation)
                except Exception as error:
                    facts.pop(pr, None)
                    failed[pr] = error
            if pr not in failed:
                ready.append((page, pr, patch, settings))
        while ready:
            # one look at a PR, on all its pages, is never divided
            end = next((n for n in range(self.BATCH, len(ready)) if ready[n][1] != ready[n - 1][1]), len(ready))
            batch, ready = ready[:end], ready[end:]
            def change(db):
                for page, pr, patch, settings in batch:
                    old = db.execute("SELECT row FROM listing WHERE page = ? AND pr = ?", (page, pr)).fetchone()
                    if settings is not None:
                        self.configure(db, page, settings, patch["ticket"])
                    try:
                        row = merge(json.loads(old["row"]) if old else None, patch, facts[pr].current, over(page))
                        self.put(db, page, pr, row, facts[pr])
                    except (ValueError, KeyError, TypeError, AttributeError) as error:
                        failed[pr] = error
            self.update([facts[pr] for pr in {c[1] for c in batch}], change)
        return list(failed.items())

    def refresh(self, pr):
        """Show a PR's new review, claim or comment wherever it is listed. The
        page of an earlier day keeps the review it has, and gains its comment."""
        from review_store import over
        pr, facts = canonical(pr), Facts(self.store, canonical(pr))
        def stale(db):
            for r in db.execute("SELECT * FROM listing WHERE pr = ?", (pr,)).fetchall():
                row = json.loads(r["row"])
                if row.get("removed"):
                    continue
                if facts.current and not over(r["page"]):
                    row["generation"] = max(row.get("generation") or 0, facts.current["generation"])
                if facts.view(r["page"], row) != r["view"]:
                    yield r["page"], row
        def change(db):
            for page, row in stale(db):
                self.put(db, page, pr, row, facts)
        with self.reading() as db:
            if not any(True for _ in stale(db)):
                return
        self.update([facts], change)

    def retire(self, page, pr, ticket, reason):
        """Take a PR off a page that can no longer be published. With none
        left on it the page is owed nothing."""
        page = canonical(page)
        failed = self.observe([(page, pr, dict(ticket=ticket, removed=True, unreachable=reason), None)])
        with self.write() as db:
            if all(json.loads(r["row"]).get("removed")
                   for r in db.execute("SELECT row FROM listing WHERE page = ?", (page,))):
                db.execute("UPDATE page SET published = changed, failures = 0, error = NULL WHERE page = ?", (page,))
        return failed

    def deliver(self, adapter, page, deadline):
        """Upload a page, unless what is up already matches. Caller holds it."""
        with self.reading() as db:
            # before the render: a change made during it leaves the page owed
            job = db.execute("SELECT * FROM page WHERE page = ?", (page,)).fetchone()
        if job["published"] >= job["changed"]:
            return False
        landing = landing_of(page)
        entry = dict(id="page-" + uuid.uuid4().hex, kind="publish", target=page, pr=None, generation=None,
                     landing=bool(DATED.fullmatch(page)) and not landing, configuration=json.loads(job["settings"]),
                     payload_digest="")
        result = adapter.confirmed(entry)
        shown = self.matches(adapter, entry, result) if result else None
        if shown:
            result = shown
            review_metrics.count("local", "page already up")
        else:
            result = adapter.deliver(entry, deadline)
            self.store.crash("page_uploaded")
        with self.write() as db:
            # what was really shown: a claim can change between a row's last
            # observation and the render, and change back unseen. Not over a
            # newer observation, whose own upload is still owed
            changed = db.execute("SELECT changed FROM page WHERE page = ?", (page,)).fetchone()[0]
            for pr, view in (result.get("views") or {}).items() if changed == job["changed"] else ():
                db.execute("UPDATE listing SET view = ? WHERE page = ? AND pr = ? AND view != ?", (view, page, pr, view))
            db.execute("UPDATE page SET published = ?, failures = 0, error = NULL, due = ? WHERE page = ?",
                       (job["changed"], time.time() + getattr(adapter, "PAGE_EVERY", 0), page))
            if landing:
                # the upload updated the label's entry in the landing index
                self.configure(db, landing, json.loads(job["settings"]), job["seen"])
                self.mark(db, landing)
            elif FOLLOWUPS.fullmatch(page):
                # landing pages link the followup page once it is up here; one
                # that already does is only rendered again
                for r in db.execute("SELECT page FROM page").fetchall():
                    if DATED.fullmatch(r["page"]) and not landing_of(r["page"]) and not past(r["page"]):
                        self.mark(db, r["page"])
        return True

    @staticmethod
    def matches(adapter, entry, result):
        """What the page would be now, if an upload is still its latest and has
        those bytes; or None."""
        try:
            now = adapter.current(entry)
        except (OSError, KeyError, ValueError):
            return None
        same = result.get("page_digest") and now.get("page_digest") == result["page_digest"] \
            and all(now.get(k) == result[k] for k in ("revision", "epoch") if k in result)
        return now if same else None

    def drain(self, adapter, deadline):
        """Upload owed pages until deadline, at least one. Returns how many."""
        done, tried = 0, set()
        while True:
            # looked up again each time: a label page makes its landing page owed
            ready = [p for p in self.owed() if p["due"] <= time.time() and p["page"] not in tried]
            # the one ready longest, so that one which keeps failing takes its turn
            page = min(ready, key=lambda p: max(p["due"], p["since"]))["page"] if ready else None
            if page is None or (tried and time.monotonic() >= deadline):
                return done
            tried.add(page)
            lock = try_lock(self.store.locks, page)
            if lock is None:
                continue
            with lock:
                try:
                    done += self.deliver(adapter, page, max(deadline, time.monotonic() + self.store.ENTRY_SECONDS))
                except Exception as error:      # this page's trouble, not the others'
                    print("page %s not uploaded: %s" % (page, str(error)[:300]), file=sys.stderr)
                    with self.write() as db:
                        failures = db.execute("SELECT failures FROM page WHERE page = ?", (page,)).fetchone()[0]
                        db.execute("UPDATE page SET failures = failures + 1, error = ?, due = ? WHERE page = ?",
                                   (str(error)[:300], time.time() + min(3600, 60 * 2 ** min(failures, 6)), page))

    def expire(self):
        """Forget the rows of past dates whose pages are all up, with the
        comments of the reviews on them."""
        with self.reading() as db:
            pages = [r["page"] for r in db.execute("SELECT page FROM page")]
        dates = {}
        for page in filter(past, pages):
            match = DATED.fullmatch(page)
            dates.setdefault(match[1] if match else page, []).append(page)
        gone = []
        for group in dates.values():
            if any([self.awaited(page) for page in group]) and not self.given_up(group[0]):
                continue
            with self.write() as db:
                marks = ",".join("?" * len(group))
                if db.execute("SELECT 1 FROM page WHERE changed > published AND page IN (%s)" % marks, group).fetchone():
                    continue
                for table in ("listing", "page"):
                    db.execute("DELETE FROM %s WHERE page IN (%s)" % (table, marks), group)
            gone += group
        listed = "FROM listing WHERE NOT json_extract(row, '$.removed')"
        with self.write() as db:
            db.execute("DELETE FROM review WHERE (pr, generation) NOT IN (SELECT pr, json_extract(row, '$.generation') %s "
                       "AND json_extract(row, '$.generation') NOT NULL)" % listed)
            db.execute("DELETE FROM claim WHERE pr NOT IN (SELECT pr %s)" % listed)
        return gone

    @staticmethod
    def given_up(page):
        """A date too old to wait for the comments of."""
        match = DATED.fullmatch(page)
        return bool(match) and datetime.date(*map(int, match.group(2, 3, 4))) < \
            datetime.date.today() - datetime.timedelta(days=14)

    def awaited(self, page):
        """Whether a review on the page has a comment still to come. One that
        came unseen, in a crash, is put on the page first."""
        from review_store import read
        waiting = False
        for pr, row in self.rows(page).items():
            if row.get("removed") or row.get("generation") is None:
                continue
            self.refresh(pr)
            bundle = read(self.store.pr_dir(pr) / "generations" / str(row["generation"]) / "bundle.json") or {}
            waiting |= any(i["kind"] in ("comment", "note") and not self.store.has_receipt(i["id"])
                           for i in bundle.get("intents", []))
        return waiting

    def backup(self, every=20 * 3600):
        """A daily copy, beside the original."""
        copy = self.path.with_name("state.db.daily")
        if copy.exists() and time.time() - copy.stat().st_mtime < every:
            return
        temp = self.path.with_name("state.db.new")
        temp.unlink(missing_ok=True)
        with self.reading() as db:
            db.execute("VACUUM INTO ?", (str(temp),))
        with open(temp, "rb") as stream:
            os.fsync(stream.fileno())
        os.replace(temp, copy)
