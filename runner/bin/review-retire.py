#!/usr/bin/env python3
"""Take a PR off a page it can never reach again.

A page path that stopped existing (a renamed prefix, a missing rsync module)
is retried hourly for ever. This takes the PR off the page, and with none left
on it the page is owed nothing. If the page is the PR's own report, the comment
waiting for it is let go, by the receipt delivery would have written.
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
    ticket = store.ticket()             # before the PR and page, in lock order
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
            for _, error in store.pages.retire(page, pr, ticket, a.reason):
                raise SystemExit("%s: %s" % (pr, error))
        for bundle in store.chain(pr):
            for intent in bundle["intents"]:
                if intent.get("retained") and canonical(intent["target"]) == page and not store.has_receipt(intent["id"]):
                    store.receipt(dict(intent, pr=pr, generation=bundle["generation"]), "superseded",
                                  reason=a.reason, retired_at=time.time())
                    print(pr, "report", bundle["generation"], "superseded")
    print(pr, "removed from", page)
raise SystemExit(1 if busy else 0)
