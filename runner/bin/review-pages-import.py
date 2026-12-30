#!/usr/bin/env python3
"""Move the page records of an older store into state.db, once.

Every sweep used to journal what it saw of each PR (operations/), fan that out
into outbox/ and merge it into one file per page (membership/). This applies
whatever of that is still outstanding, by the same rules, so a PR that lost its
label just before does not come back. Every page still in use is then owed one
upload, in place of the queue. The old records go to retired/, whole.

Without --apply it does all of it in a copy and changes nothing. It refuses to
run beside anything else, on a record it cannot read, and on a page with PRs
that it cannot name. If it is interrupted nothing uses the store until it has
been run again."""
import argparse
from collections import Counter
import fcntl
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
from urllib.parse import unquote

from review_delivery import delivery_settings
from review_lock import acquire, canonical
from review_pages import DATED, Facts, listing, merge, past, progress_rank
from review_store import Store, atomic, digest, fsync_dir, over, read, unlink


def load(path):
    try:
        return json.loads(path.read_bytes())
    except (OSError, ValueError) as error:
        raise SystemExit("unreadable record %s: %s" % (path, error))


def family(page):
    """A dated label page, its landing page and the date's other labels."""
    match = DATED.fullmatch(page)
    return match[1] if match else page


class Import:
    def __init__(self, data):
        self.data, self.store = data, Store(data)
        self.rows, self.counts = {}, Counter()
        self.settings = {}      # page: (when, configuration), the latest owed one
        self.current, self.names, self.facts = {}, {}, {}
        self.owed = set()       # pages with something outstanding
        self.latest, self.sent = {}, {}
        # each lookup in the old ledger was a query of its own; this is one read
        self.settled = {p.stem for p in (data / "receipts").glob("*.json")}
        self.ledger = None
        if (data / "receipts.db").exists():
            self.ledger = sqlite3.connect("file:%s?mode=ro" % (data / "receipts.db"), uri=True)

    def receipted(self, ident):
        return ident in self.settled or bool(self.ledger and self.ledger.execute(
            "SELECT 1 FROM receipt WHERE id = ?", (ident,)).fetchone())

    def pointer(self, pr):
        if pr not in self.current:
            self.current[pr] = self.store.current(pr)
        return self.current[pr]

    def name(self, target):
        page = canonical(target)
        self.names[digest(page)] = page
        return page

    def intents(self):
        """Every page intent not yet receipted, each once, and when it was made."""
        seen = set()
        def owed(intent, when):
            if not listing(intent):
                return
            self.name(intent["target"])
            if intent["id"] in seen or self.receipted(intent["id"]):
                return
            seen.add(intent["id"])
            self.counts["outstanding " + intent["kind"]] += 1
            yield when, intent
        for path in sorted((self.data / "outbox").glob("*.json")):
            entry = load(path)
            yield from owed(entry, entry.get("created", 0))
        for path in sorted((self.data / "operations").glob("*.json")):
            for intent in load(path)["intents"]:
                yield from owed(intent, path.stat().st_mtime)
        for path in sorted((self.data / "results").glob("*/*/*/current")):
            pointer = self.pointer(canonical("pr:%s#%s" % ("/".join(path.parts[-4:-2]), path.parts[-2])))
            while pointer:
                directory = path.parent / "generations" / str(pointer["generation"])
                bundle = load(directory / "bundle.json")
                configuration = bundle["inputs"].get("configuration")
                for intent in bundle["intents"]:
                    yield from owed(dict(intent, configuration=intent.get("configuration") or configuration),
                                    directory.stat().st_mtime)
                pointer = bundle["previous"]

    def gather(self):
        projections, noted = [], {}
        for when, intent in self.intents():
            page = canonical(intent["target"])
            self.owed.add(page)
            settings = intent.get("configuration") and delivery_settings(intent["configuration"])
            if settings and when >= self.settings.get(page, (0,))[0]:
                self.settings[page] = when, settings
            if intent["kind"] == "projection":
                ticket = min((p.get("ticket", -1) for p in intent["patches"].values()), default=-1)
                if settings and ticket >= noted.get(page, (0,))[0]:
                    noted[page] = ticket, settings
                projections.append((ticket < 0, ticket, when, intent["id"], page, intent["patches"]))
        # a page goes where the last run to look at it sent it
        runs = []
        for path in sorted((self.data / "runs").glob("*/run.json"), key=lambda p: p.stat().st_mtime)[-60:]:
            run = load(path)
            config = run.get("configuration") or {}
            ticket, targets = run.get("observation") or 0, {}
            for c in run.get("candidates") or []:
                for page in map(self.name, c.get("destinations") or []):
                    targets[page] = max(targets.get(page, 0), c.get("observation", ticket))
            if config and not config.get("frozen_inputs"):
                runs.append((ticket, path.parent.name,
                             dict(delivery_settings(config), endpoint=config.get("endpoint", "review")), targets))
        sent = {}
        for _, _, self.latest, targets in sorted(runs, key=lambda r: r[:2]):
            for page, ticket in targets.items():
                if ticket >= sent.get(page, 0):
                    sent[page], self.sent[page] = ticket, self.latest
        for page, (ticket, settings) in noted.items():
            if ticket > sent.get(page, 0):
                self.sent[page] = settings
        for path in sorted((self.data / "membership").glob("*.json")):
            self.rows[path.stem] = load(path)
        # in the order observed: a row's outcome outlives a later rediscovery
        # only if merged before it; what names a review alone comes last
        first = {}
        for _, _, _, _, page, patches in sorted(projections, key=lambda x: x[:4]):
            rows = self.rows.setdefault(digest(page), {})
            for pr, patch in patches.items():
                if "ticket" not in patch and pr not in rows:
                    self.counts["review on a page that never listed it"] += 1
                    continue
                new = over(page) and pr not in rows and "generation" not in patch
                try:
                    rows[pr] = merge(rows.get(pr), patch, self.pointer(pr), over(page))
                except ValueError as error:
                    raise SystemExit("%s on %s: %s" % (pr, page, error))
                if new:
                    # an earlier day's: its own outcome may follow
                    rows[pr].pop("generation", None)
                    first[page, pr] = rows
                elif (page, pr) in first and "generation" in patch:
                    # the one named first, though merge() takes a reuse for a later run's
                    rows[pr].setdefault("generation", patch["generation"])
                self.counts["changes applied"] += 1
        for (_, pr), rows in first.items():
            row, current = rows[pr], self.pointer(pr)
            if current and not row["removed"] and "generation" not in row and progress_rank(row.get("progress")) < 2:
                row["generation"] = current["generation"]

    def name_pages(self):
        """membership/ names a page only by digest. The names of most came
        with the intents; the rest are the followup page or were served."""
        endpoint = self.latest.get("endpoint", "review")
        self.name("page:%s/DevCallReviews/followups/devcall_pr_reviews.html" % endpoint)
        if self.ledger and not set(self.rows) <= set(self.names):
            for target, in self.ledger.execute("SELECT DISTINCT json_extract(body, '$.target') FROM receipt"):
                if target and target.startswith("page:"):
                    self.name(target)
        for path in (self.data / "pages").glob("*/confirmed.json"):
            if path.parent.name in self.names:
                continue
            url = (read(path) or {}).get("url") or ""
            parts = [unquote(p) for p in url.split("/")]
            for start in range(3, len(parts)):      # whatever the site's address was then
                page = "page:%s/%s" % (endpoint, "/".join(parts[start:]))
                if digest(page) == path.parent.name:
                    self.names[path.parent.name] = page

    def facts_of(self, pr):
        if pr not in self.facts:
            self.facts[pr] = Facts(self.store, pr)
        return self.facts[pr]

    def write(self, target):
        """state.db in the store target, from this one's records. Returns the
        membership files that no page name fits, and the PRs each lists."""
        pages, unnamed = target.pages, []
        families = {family(page) for page in self.owed}
        for name, rows in self.rows.items():
            page = self.names.get(name)
            if page is None:
                unnamed.append((name, sum(not r.get("removed") for r in rows.values())))
                continue
            if past(page) and family(page) not in families:
                self.counts["past pages left as served"] += 1
                continue
            self.counts["pages"] += 1
            endpoint = page[5:].split("/", 1)[0]
            settings = self.sent.get(page, self.latest)
            if endpoint not in settings.get("endpoints", {}):
                settings = self.settings.get(page, (0, settings))[1]
            settings = dict(endpoints={k: v for k, v in settings.get("endpoints", {}).items() if k == endpoint})
            if not settings["endpoints"]:
                self.counts["pages of no known endpoint"] += 1
            with pages.write() as db:
                pages.configure(db, page, settings, max((r.get("ticket", -1) for r in rows.values()), default=-1))
                for pr, row in rows.items():
                    row = {k: v for k, v in row.items() if k not in ("candidate", "published")}
                    current = self.pointer(pr)
                    if current and not row.get("removed") and not over(page) \
                            and row.get("generation", -1) < current["generation"]:
                        # accepted since the page last heard of the PR
                        row["generation"] = current["generation"]
                        self.counts["rows brought to the accepted review"] += 1
                    db.execute("INSERT INTO listing VALUES(?, ?, ?, ?)",
                               (page, pr, json.dumps(row, sort_keys=True), self.facts_of(pr).view(page, row)))
                    self.counts["rows"] += 1
                    self.counts["rows listed"] += not row.get("removed")
                # one with nothing on it and nothing owed may be retired: an
                # address that cannot be published
                if page in self.owed or not past(page) and not all(r.get("removed") for r in rows.values()):
                    pages.mark(db, page)
                    self.counts["pages owed"] += 1
        with pages.write() as db:
            # a landing page has no rows; an owed one has no other record
            for page in sorted(self.owed):
                match = DATED.fullmatch(page)
                if match and not match[5]:
                    pages.configure(db, page, dict(endpoints=self.latest.get("endpoints", {})), 0)
                    pages.mark(db, page)
                    self.counts["landing pages owed"] += 1
        return unnamed


def outbox_changes(store):
    """The outbox as it should be: (path, None) for a page's entry, and
    (path, entry) for another that waited on one."""
    for path in sorted((store.root / "outbox").glob("*.json")):
        entry = load(path)
        if listing(entry):
            yield path, None
            continue
        bundle = read(store.pr_dir(entry["pr"]) / "generations" / str(entry["generation"]) / "bundle.json") or {}
        listed = {i["id"] for i in bundle.get("intents", []) if listing(i)}
        dependencies = [d for d in entry.get("dependencies", []) if d not in listed]
        if dependencies != entry.get("dependencies", []):
            yield path, dict(entry, dependencies=dependencies)


def github(store):
    """The writes to GitHub, and the reports, still owed: never changed here."""
    out = []
    for path in sorted((store.root / "outbox").glob("*.json")):
        entry = load(path)
        if not listing(entry):
            out.append([entry.get(k) for k in ("id", "kind", "pr", "generation", "state", "failures", "payload_digest")])
    return out


def finish(store):
    """Everything after the new database is whole. Each step may be repeated:
    state.db takes its name only once the outbox is done with the old one."""
    data, retired = store.root, store.root / "retired"
    before = github(store)
    (retired / "outbox").mkdir(parents=True, exist_ok=True)
    for path, entry in list(outbox_changes(store)):
        shutil.copy2(path, retired / "outbox" / path.name)
        unlink(path, sync=False) if entry is None else atomic(path, entry)
    fsync_dir(data / "outbox")
    if github(store) != before:
        raise SystemExit("the GitHub writes owed have changed")
    if (data / "operations").exists():
        os.rename(data / "operations", retired / "operations")
    if (data / "state.db.import").exists():
        os.replace(data / "state.db.import", data / "state.db")
    fsync_dir(data)
    if (data / "membership").exists():
        os.rename(data / "membership", retired / "membership")
    fsync_dir(data)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--data", required=True)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--leave-unnamed", action="store_true", help="go on without pages that cannot be named")
    a = p.parse_args()
    data = Path(a.data).resolve()
    begun = (read(data / "state-made.json") or {}).get("import")
    if (data / "state.db").exists():
        if not any((data / old).exists() for old in ("membership", "operations")):
            raise SystemExit("already imported")
        if not begun:
            raise SystemExit("state.db was made without the old records: move it away first")
    held = []
    if a.apply:
        # as review-landing-migrate.py: the collector, every controller, the drain
        (data / "gc").mkdir(exist_ok=True)
        for name in ("gc/collector.lock", "drain.lock"):
            stream = open(data / name, "a")
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise SystemExit(name + " is held: stop its owner first")
            held.append(stream)
        for key in ("maintenance", "pause"):
            lock = acquire(data / "locks", key, time.monotonic() + 5)
            if lock is None:
                raise SystemExit("a run is live (%s): stop it first" % key)
            held.append(lock)
        if begun:
            print("going on from an interrupted import")
            finish(Store(data))
            return
    work = Import(data)
    work.gather()
    work.name_pages()
    temp = Path(tempfile.mkdtemp(prefix=".pages-import-", dir=data))
    try:
        target = Store(temp)
        unnamed = work.write(target)
        lost = [x for x in unnamed if x[1]]
        with target.pages.reading() as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            db.execute("PRAGMA journal_mode=DELETE")
            check = db.execute("PRAGMA integrity_check").fetchone()[0]
        target.pages.connection.close()
        changes = [entry for _, entry in outbox_changes(work.store)]
        print(json.dumps(dict(
            work.counts, unnamed_pages=len(unnamed), unnamed_with_prs=len(lost), integrity=check,
            bytes=(temp / "state.db").stat().st_size, github_writes_owed=len(github(work.store)),
            waits_dropped=sum(e is not None for e in changes),
            outbox_retired=sum(e is None for e in changes)), indent=1, sort_keys=True))
        for name, count in lost[:20]:
            print("no name for membership/%s.json, which lists %d PRs" % (name, count))
        if check != "ok":
            raise SystemExit("the new database is damaged")
        if not a.apply:
            return
        if unnamed and not a.leave_unnamed:
            raise SystemExit("some pages cannot be named: see --leave-unnamed")
        os.replace(temp / "state.db", data / "state.db.import")
        fsync_dir(data)
        # from here a store with no state.db is refused as having lost it
        atomic(data / "state-made.json", {"at": time.time(), "import": True})
        finish(work.store)
        print("imported; the old records are in retired/")
    finally:
        shutil.rmtree(temp, ignore_errors=True)
        for lock in held:
            lock.close()


if __name__ == "__main__":
    main()
