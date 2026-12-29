#!/usr/bin/env python3
"""Take a PR off a page it can never reach again.

A page path that stopped existing (a renamed prefix, a missing rsync module)
leaves its publish entries retrying until they exhaust their attempts, and the
comment behind them waits forever because verification repairs the same
intent. Delivery already treats a PR removed from a page as superseded; this
writes that membership row and the superseded receipts delivery would have
written, so rebuild never materializes the intents again and later
generations do not inherit the page.
"""
import argparse
import time

from review_lock import acquire, canonical, try_lock
from review_store import Store

p = argparse.ArgumentParser()
p.add_argument("--data", required=True)
p.add_argument("--reason", required=True)
p.add_argument("--wait", type=float, default=60, help="seconds to wait out maintenance")
p.add_argument("page", help="page:<endpoint>/<path> the PR is leaving")
p.add_argument("prs", nargs="+", help="pr:<owner>/<repo>#<n>")
a = p.parse_args()
store = Store(a.data)
page = canonical(a.page)
# shared, as a controller holds it: GC and the landing migration hold it
# exclusively and must see no receipt written meanwhile
maintenance = acquire(store.locks, "maintenance", time.monotonic() + a.wait, shared=True)
if maintenance is None:
    raise SystemExit("maintenance in progress; try again later")
busy = 0
for pr in map(canonical, a.prs):
    # The counter first: the drain orders PR before page, and the ticket
    # only has to be newer than the row it replaces.
    ticket = store.ticket()
    pr_lock = try_lock(store.locks, pr)
    if pr_lock is None:
        print(pr, "busy")
        busy += 1
        continue
    with pr_lock:
        page_lock = try_lock(store.locks, page)
        if page_lock is None:
            print(page, "busy")
            busy += 1
            continue
        with page_lock:
            rows = store._merge_membership(
                page_lock, page, {pr: {"ticket": ticket, "removed": True, "unreachable": a.reason}}
            )
            entries = [entry for _, entry, _ in store.outbox()]
            # A standalone publish may be the only one owed for changes to
            # other rows of the page: it goes with the last PR to leave.
            shown = any(not row.get("removed") for row in rows.values()) or any(
                e and e["kind"] == "projection" and e.get("gate") == "page"
                and e["pr"] != pr and canonical(e["target"]) == page
                for e in entries
            )
            entries += [
                dict(intent, pr=pr, generation=bundle["generation"])
                for bundle in store.chain(pr)
                for intent in bundle["intents"]
            ]
            done = set()
            for entry in entries:
                shared = entry and entry["kind"] == "publish" and entry.get("gate") == "page"
                if (
                    not entry
                    or (shown if shared and not entry.get("landing") else entry["pr"] != pr)
                    or entry["kind"] not in ("publish", "projection", "annotation")
                    or canonical(entry["target"]) != page
                    or entry["id"] in done
                    or store.has_receipt(entry["id"])
                    # another PR still to join the page
                    or (entry["pr"] != pr and not store.settled(entry))
                ):
                    continue
                store.receipt(
                    entry, "superseded", reason=a.reason, retired_at=time.time(),
                    last_error=entry.get("error"),
                )
                done.add(entry["id"])
                print(entry["pr"], entry["kind"], entry["generation"], "superseded")
    print(pr, "removed from", page)
raise SystemExit(1 if busy else 0)
