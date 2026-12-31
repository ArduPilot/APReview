# One small state store

30 December 2026, revised after review by Codex. `runner/bin/review_pages.py`
and `review-pages-import.py`; live on blu6 since 31 December.

## The fault

The store records events, not state. Each time a sweep sees a PR it can write a
journal, an outbox file per page and a permanent receipt per outbox file, each
with an id that includes the run. The next sweep writes them all again under
new ids. So size follows PRs x pages x sweeps, for ever.

Measured on blu6, 30 December:

| Kept now | Count | What it describes |
| --- | ---: | --- |
| PRs ever reviewed | 1,896 | |
| Accepted reviews | 6,310 | |
| Receipts | about 5.7 million, 3.7 GB | 98% are page refreshes |
| Journals | 41,953, 7.0 GB | page refreshes, two days' worth |
| Outbox | 9,506 | 9,313 page refreshes, 193 for accepted reviews |
| Page rows | 288,252 in 1,441 files | one whole file rewritten per change |

## Scope

Pages that list PRs move to a small SQLite database that holds only current
state. They cause nearly all of the volume, and a page can safely be sent twice.

Reports, comments, deprecations and board updates keep today's records and
recovery: four per accepted review. A comment sent twice cannot be taken back,
and that code holds the exact request, its send time and its retries for good
reasons. It can be reduced later on its own merits, or not at all.

## Tables

`state.db`, WAL, `synchronous=FULL`.

| Table | Key | Holds |
| --- | --- | --- |
| `page` | page | `changed` and `published` counters, where it goes, retry time, error |
| `listing` | page, PR | today's row unchanged: ticket, removed, unreachable, CI, progress, step, generation; and a digest of what the page shows for it |

| `review` | PR, generation | a copy of what a page shows of an accepted review, and its comments' links |
| `claim` | PR | a copy of the claim's generation and status, and which `claim.json` it is from |

The last two save a page of 660 PRs from reading, and checking the evidence of,
every review on it each time it is rendered. A review is checked against its
digest before it is copied. Copies of reviews no page lists are deleted, and all
of them can be made again. Together they are about 13 MB.

Tens of pages and a few thousand listings. A sweep that sees the same PRs again
adds no rows.

## How it works

- **A page is owed when `changed > published`.** The renderer reads `changed`
  first and stores that value after a confirmed upload, so a change made during
  the upload leaves the page owed. There is no queue.
- **Sweep:** what a run has seen is written every few seconds, many PRs to a
  transaction. The existing merge rules
  decide the new row. If the page would look the same, only the ticket moves
  and the page is not marked changed.
- **Accepting a review:** the result directory, prepared claim and `current`
  stay as they are and stay the source of truth. One transaction then updates
  the pages already listing the PR; the run adds it to others with its outcome.
  Recovery repeats it under the PR lock, before any allocation or delivery.
- **Anything a page shows marks it changed:** verdict, claim state, comment
  link, or a held comment and its manual command. This replaces the separate
  annotation step.
- **Comments wait only for their own report,** which is still fetched back
  before posting. Today they wait for every page listing the PR.
- **Dated pages:** a confirmed upload of a dated label page updates the landing
  index; the transaction that records the upload marks the landing page changed.
  A date's rows are deleted two days after it, and only when its label and
  landing pages are all published. No page that old is changed again.
- **Destination:** a page goes where the last run to see it sends it, and an
  upload to one server proves nothing about another.
- **One upload a minute** for each page at most: a sweep changes it with every PR.
- **A pause** for a handover holds what a run has seen; one still in force when
  the run ends drops it, and the next sweep looks again.
- **Handover** between runners is refused while any shared page is owed.

## What goes

`operations/`, `membership/`, page entries in `outbox/` and page receipts; and
the journal, fan-out, page batching and coalescing code. New receipts fall to
four per accepted review.

Not done here: `run.json` still stores the settings once per candidate, 32 MB of
a 43 MB file.

## Changing over

One cutover for pages, with nothing running and the maintenance lock held.

1. Copy `membership/` rows for every page that is live or still owed.
2. Fold in every outstanding page change from the journals, outbox and accepted
   reviews, by the existing merge rules, skipping those with a receipt. Without
   this a PR whose label was removed could reappear. Stop on any record that
   cannot be read or explained.
3. Mark every live or owed page changed once. This replaces draining the queue.
4. Outstanding reports, comments, deprecations and board updates stay where they
   are and finish as now, no longer waiting for listing pages.
   A page that is owed nothing and is over (a past date, one run's followup
   page, an address retired by hand) is left as served. A page listing PRs that
   nothing names stops the import.
5. Move the old page records to `retired/`. Interrupted, the store is refused
   by everything until the import has been run again. The collector must know `state.db`,
   its side files and `retired/` first, or it deletes them as litter after two
   days.

The old receipt ledger is left alone at this step. Nothing refers to its page
receipts afterwards, and `review-shrink-receipts.py` drops them. On a copy of
blu6's store of 31 December that left 25,096 of 5.93 million rows, 30 MB of
3.8 GB, in 39 s.

Rehearse on a copy with sending disabled before touching blu6. Done on
30 December: 40,311 journals and 10,403 outbox entries became 25 pages and
4,924 rows, 2.6 MB, in 36 s. The 160 entries for GitHub and reports were left.
The pages took 25 uploads, to a local directory. Observing all 2,656 listed rows
again wrote 2 to 4 MB.

The old code, left to apply the same changes, held the same 4,924 rows, but for
31 that the import moves to the PR's accepted review. Of 25 pages, 16 rendered
the same. The rest differ by those 31, by 10 CI results older than the review
they were shown over, and by later runs' notes on an earlier day's page.

**Rollback:** move the directories back and mark every page for refresh. The
GitHub records never moved, so no comment can be posted twice by going back.
Once `review-shrink-receipts.py` has run, the old code would also upload its
pages again. Never put its copy of the ledger back over a newer one: comments
posted since would be posted again.

**Loss of `state.db`:** the drain stops and says so. The database is backed up
daily; a sweep then corrects whatever changed since.

## Accept it when

- Ten identical sweeps leave the same row count as one, with uploads failing.
- A sweep that changes nothing writes under 10 MB to the store.
- Killing the process at every write loses no page change.
- A label removed just before the changeover stays removed after it.
- A landing page never settles without its label page's latest anchors.
- Rendered live pages match the old store's for the same reviews.
- The set of outstanding GitHub writes is identical before and after.

## What it does not fix

- The time to check each PR (100 to 350 s for 16 PRs). Less disk load should
  help; how much is not measured.
- Build output on disk, and the space taken by old runs.
