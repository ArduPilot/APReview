"""Finite discovery snapshots and per-claim refresh, without GitHub mutations."""

import base64
import copy
from datetime import datetime, timedelta
import importlib.util
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import os
import re
import sys
import subprocess
from urllib.parse import quote
from zoneinfo import ZoneInfo

import repos
from review_routing import DEFAULT, owner, validate
from review_lock import acquire, canonical
import time
import threading
from urllib.request import urlopen
from urllib.error import HTTPError
from html import unescape

import review_metrics
from review_store import CALLS, FOLLOWUP_PAGE, atomic, digest, read as read_json

LABELS = ("DevCallTopic", "DevCallEU", "AIReview")


def module(name):
    spec = importlib.util.spec_from_file_location(
        name.replace("-", "_"), Path(__file__).with_name(name + ".py")
    )
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


POST = module("post-comments")
RULES = {
    "ardupilot": "Judge against this repository's existing conventions. ArduPilot C++: new/malloc memory is zeroed; parameter names have a 16-character limit; commits are per subsystem. Apply only where relevant. Verify claims in code and tests.",
    "fork": "Judge this fork against its own conventions and consumers, including paired repository changes.",
    "upstream": "Judge upstream compatibility and its own conventions. Never ask an upstream author to follow ArduPilot house rules.",
    "none": "Judge against this project's own conventions. ArduPilot house rules do not apply.",
}


def normal_patch(patch):
    return re.sub(
        r"^index [0-9a-f]+\.\.[0-9a-f]+.*\n",
        "",
        re.sub(r"^@@ -[0-9,]+ \+[0-9,]+ @@.*$", "@@", patch, flags=re.M),
        flags=re.M,
    )


def git(clone, *args):
    result = subprocess.run(["git", "-C", str(clone), *args], capture_output=True, timeout=120)
    if result.returncode:
        raise OSError(result.stderr.decode(errors="replace")[:500])
    return result.stdout.decode(errors="surrogateescape").rstrip("\n")


def rebase_only(clone, old, new, base, files):
    """Step 1's own-file patch comparison, including its binary head-blob test."""
    bo, bn = git(clone, "merge-base", base, old), git(clone, "merge-base", base, new)
    if normal_patch(git(clone, "diff", bo, old, "--", *files)) != normal_patch(
        git(clone, "diff", bn, new, "--", *files)
    ):
        return False
    for name in files:
        stats = git(clone, "diff", "--numstat", bn, new, "--", name)
        if not stats.startswith("-\t"):
            continue

        def blob(commit):
            try:
                return git(clone, "rev-parse", "--verify", commit + ":" + name)
            except OSError:
                return "-"

        ob, oh, nb, nh = (blob(commit) for commit in (bo, old, bn, new))
        # A binary regenerated over a moved base is still reviewable (step 1).
        if oh != nh:
            return False
    return True


def has_commit(clone, revision):
    try:
        git(clone, "cat-file", "-e", revision + "^{commit}")
        return True
    except (OSError, subprocess.TimeoutExpired):
        return False


def same_head(a, b):
    return bool(a and b and (a.startswith(b) or b.startswith(a)))


class Discovery:
    def __init__(self, github, config, store=None):
        self.gh, self.config, self.store = github, config, store
        self.repos = {r["repo"].lower(): r for r in config.get("repos", repos.load())["repos"]}
        self.accounts = config.get("comment_accounts", [])
        self._sweep_lock = threading.RLock()
        self._clone_locks = {}
        self._swept = None
        self._comments = {}
        # a finished job's log never changes (a re-run is a new job id), so
        # the pins parsed from it are kept for this discovery's lifetime
        self._pin_logs = {}
        self.unparsed = []          # manifest keys no repository claims

    def swept(self):
        with self._sweep_lock:
            if self._swept is None:
                self._swept = self._sweep()
            return self._swept

    def _sweep(self):
        cfg = self.config.get("repos", repos.load())
        main = next(r["repo"] for r in cfg["repos"] if r.get("discovery") == "main")
        try:
            response = self.gh.request(f"repos/{main}/contents/.gitmodules")
        except (OSError, TimeoutError, KeyError) as error:
            # Without it only the submodule-only repositories are missed this
            # run; a network blip here used to end the whole run.
            print("discovery: submodule sweep failed, using repos.json only: %s" % str(error)[:200],
                  file=sys.stderr)
            self.sweep_partial = True       # nothing is taken off the followup page
            return {k: r for k, r in self.repos.items() if r.get("discovery") in ("main", "explicit")}
        for repo in repos.submodules(base64.b64decode(response["content"]).decode(), cfg):
            self.repos.setdefault(
                repo.lower(),
                dict(
                    repo=repo,
                    key=repo.split("/")[1],
                    discovery="explicit",
                    post_comments=True,
                    house_rules="ardupilot",
                    notes="ArduPilot-owned submodule.",
                ),
            )
        swept = {k: r for k, r in self.repos.items() if r.get("discovery") in ("main", "explicit")}
        # Without a reference clone every changed PR of a repository is
        # deferred one by one, which nothing else reports; say so once.
        clones = self.config.get("reference_clones", {})
        for name in swept:
            if not clones.get(name) or not Path(clones[name]).is_dir():
                print("discovery: no reference clone for %s; its pull requests are deferred "
                      "until one is seeded under the references directory" % name, file=sys.stderr)
        return swept

    MANIFEST_AGE = 120

    def manifests(self, mode=None):
        """Frozen imported manifests plus accepted store membership, built
        once per mode and reused briefly: each admission refresh asked for
        them, and rebuilding meant reading the bundle chain of every PR on
        every label page, seconds of CPU that threads could not share."""
        # one thread builds; the others in a parallel prefetch wait for it
        with self._sweep_lock:
            cache = self.__dict__.setdefault("_manifest_cache", {})
            hit = cache.get(mode)
            if hit and time.monotonic() - hit[0] < self.MANIFEST_AGE:
                return hit[1]
            built = self._manifests(mode)
            cache[mode] = (time.monotonic(), built)
            return built

    def _manifests(self, mode=None):
        if self.gh is not None and mode != "rsync":
            # submodule repositories' keys (mavlink-523) resolve only after the
            # sweep; a resumed run reaches here without discover()
            try:
                self.swept()
            except Exception as error:
                print("manifest: submodule sweep failed: " + str(error), file=sys.stderr)
        manifests = {label: dict(rows) for label, rows in self.config.get("manifests", {}).items()}
        urls = dict(self.config.get("manifest_urls", {}))
        endpoint = self.config.get("endpoints", {}).get(self.config.get("endpoint", "review"), {})
        if endpoint.get("url"):
            for label in LABELS:
                urls.setdefault(
                    label,
                    endpoint["url"].rstrip("/") + "/" + self.destination(label)[0].split("/", 1)[1],
                )
        if mode == "rsync":
            urls = (
                {"rsync": endpoint["url"].rstrip("/") + "/RsyncReviews/index.html"}
                if endpoint.get("url")
                else {}
            )
            manifests = {k: v for k, v in manifests.items() if k == "rsync"}
        elif mode and mode.startswith("@") and endpoint.get("url"):
            urls[mode] = (
                endpoint["url"].rstrip("/") + "/UserReviews/" + quote(mode[1:], safe="") + ".html"
            )
        # One fetch per page per discovery: every admitted PR refreshes its
        # candidate, and the AIReview page is two megabytes.
        if not hasattr(self, "_pages"):
            self._pages = {}
        for label, url in urls.items():
            base = (endpoint.get("url") or "").rstrip("/") + "/"
            if url not in self._pages and self.store and endpoint.get("url") and url.startswith(base) \
                    and not re.search(r"[?#]", url):
                # our own page, as its last confirmed upload to this endpoint
                # left it: no fetch; anything doubtful is fetched as before
                from review_render import served_copy
                path = url[len(base):]
                try:
                    local = served_copy(self.store, "page:%s/%s" % (self.config.get("endpoint", "review"), path),
                                        [endpoint.get("publish") or os.environ.get("REVIEW_PUBLISH"), url])
                except Exception:
                    local = None        # any doubt: fetch it as before
                if local is not None:
                    review_metrics.count("local", "manifest from the store")
                    self._pages[url] = self.parse_manifest(local.decode())
            if url not in self._pages:
                try:
                    with review_metrics.timed("site", "manifest fetch"), urlopen(url, timeout=20) as response:
                        raw = response.read(16 * 1024 * 1024 + 1)
                except HTTPError as error:
                    if error.code != 404:
                        raise
                    raw = None
                if raw is not None and len(raw) > 16 * 1024 * 1024:
                    raise OSError("manifest page exceeds bound")
                self._pages[url] = self.parse_manifest(raw.decode()) if raw is not None else None
            if self._pages[url] is not None:
                manifests.setdefault(label, {}).update(self._pages[url])
        if self.store:
            from review_store import read, digest

            for label in ["rsync"] if mode == "rsync" else LABELS:
                target = (
                    ("page:" + self.config.get("endpoint", "review") + "/RsyncReviews/index.html")
                    if label == "rsync"
                    else self.destination(label)[0]
                )
                for pr, row in read(
                    self.store.root / "membership" / (digest(target) + ".json"), {}
                ).items():
                    if row.get("removed"):
                        continue
                    bundle = (
                        next(
                            (
                                b
                                for b in self.store.chain(pr)
                                if b["generation"] == row["generation"]
                            ),
                            None,
                        )
                        if row.get("generation") is not None
                        else None
                    )
                    manifests.setdefault(label, {})[pr] = dict(
                        head=bundle["inputs"]["head"] if bundle else None,
                        section=bundle["results"]["reconciliation"]["section_md"]
                        if bundle
                        else None,
                    )
        return manifests

    def parse_manifest(self, html):
        match = re.search(r'<!-- reviewprs-manifest v1 [^>]*heads="([^"]*)"[^>]*-->', html)
        if not match:
            raise OSError("published page has no review manifest")
        names = {r.get("key", ""): repo for repo, r in self.repos.items()}
        rows = {}
        for item in unescape(match[1]).split():
            key, head = item.rsplit(":", 1)
            # The command's pages write wiki-8080 for the wiki and 34234 for
            # the main repository; the documented wiki#8080 form appears too.
            if "#" in key:
                prefix, number = key.rsplit("#", 1)
            elif key.isdecimal():
                prefix, number = "", key
            else:
                prefix, number = key.rsplit("-", 1) if "-" in key else (key, "")
            repo = names.get(prefix)
            if repo is None or not number.isdecimal() or not re.fullmatch("[0-9a-f]{7,40}", head):
                # Somebody else's page, or a slip in one: not a reason to end
                # a run that only wanted the other entries.
                self.unparsed.append(key)
                print("manifest: skipping unknown key " + key, file=sys.stderr)
                continue
            # label pages anchor rsync#1 as prrsync-1; the author page as prrsync1
            section = self.section_of(html, key.replace("#", "-")) or self.section_of(html, key.replace("#", ""))
            rows[canonical(f"pr:{repo}#{number}")] = dict(head=head, section=section, key=key)
        return rows

    @staticmethod
    def section_of(html, anchor):
        """The PR's section, in either page form.

        The new renderer writes <section id="prKEY">...</section>. The command's
        pages, which the handoff imports, write <div class="pr" id="prKEY">
        (also class "pr new" or "pr changed") and close it with a bare </div>;
        the next PR's div or the Summary heading is the only reliable end of it.
        """
        match = re.search(r'<section\b[^>]*id="pr' + re.escape(anchor) + r'"[^>]*>.*?</section>', html, re.S)
        if match:
            return match[0]
        start = re.search(r'<div class="pr(?: [^"]*)?" id="pr' + re.escape(anchor) + r'">', html)
        if not start:
            return None
        end = re.search(r'\n<div class="pr(?: [^"]*)?" id="pr|\n<h2>', html[start.end():])
        return html[start.start():start.end() + end.start()] if end else html[start.start():]

    def destination(self, label):
        endpoint = self.config.get("endpoint", "review")
        today = datetime.fromisoformat(
            self.config.get("date")
            or datetime.now(ZoneInfo("Australia/Canberra")).date().isoformat()
        ).date()
        call = today
        if label in CALLS:
            call += timedelta(days=(CALLS[label] - today.weekday()) % 7)
        elif label == "AIReview" and today.weekday() not in CALLS.values():
            # no call of its own: a dated copy only on a call day
            return [f"page:{endpoint}/DevCallReviews/{label}/devcall_pr_reviews.html"]
        return [
            f"page:{endpoint}/DevCallReviews/{label}/devcall_pr_reviews.html",
            # the dated archive keeps the command's DevCallReviews/2026_09_30 name:
            # it is the link handed out for a call and quoted in old comments
            f"page:{endpoint}/DevCallReviews/{call:%Y_%m_%d}/{label}/devcall_pr_reviews.html",
        ]

    def followup_page(self):
        """The one followup page, updated in place."""
        return "page:%s/%s" % (self.config.get("endpoint", "review"), FOLLOWUP_PAGE)

    def shares_followup(self, label):
        """Whether a label's page would be the followup page, or a page
        under another label's (a followup run's, say)."""
        if "/" in label:
            return True
        try:
            return canonical(self.destination(label)[0]) == canonical(self.followup_page())
        except ValueError:
            return True             # no usable page either way

    def board_rows(self):
        project = self.config.get("project_id")
        if not project:
            return {}
        board = module("project-sync")
        board.gh = lambda query, **variables: self.gh.graphql(query, account="project", **variables)
        return {canonical("pr:" + key): row for key, row in board.project_items(project).items()}

    def search(self, mode, swept):
        selector = (
            "label:AIReview"
            if mode == "rsync"
            else (
                "label:" + mode
                if mode in LABELS or mode in self.config.get("labels", [])
                else "author:" + mode.lstrip("@")
            )
        )
        return self.query(selector, swept)

    def query(self, selector, swept):
        out = set()
        for owner in sorted({repo.split("/")[0] for repo in swept}):
            query = f"is:pr is:open org:{owner} {selector}"
            for item in self.gh.pages("search/issues?q=" + quote(query), field="items"):
                repo = item["repository_url"].split("/repos/")[-1].lower()
                if repo in swept:
                    out.add(canonical(f"pr:{repo}#{item['number']}"))
        return out

    def commented(self, swept, since, failed):
        """Open PRs one of our accounts commented on, updated since: one we
        reviewed that has left every page is followed up only through this.
        A failed account's search is added to failed; the others still count."""
        day = time.strftime("%Y-%m-%d", time.gmtime(since))
        out = set()
        for login in self.accounts:
            try:
                out |= self.query(f"commenter:{login} updated:>={day}", swept)
            except (OSError, TimeoutError, KeyError) as error:
                print("discovery: commented search for %s failed, using board and pages: %s"
                      % (login, str(error)[:200]), file=sys.stderr)
                review_metrics.count("local", "followup search failed")
                failed.append(login)
        return out

    def ours(self, pr):
        """Whether a PR carries one of our review comments: a human comment
        from the same account must not bring it into followup."""
        repo, number = pr[3:].split("#")
        thread = self.gh.thread(repo, int(number), kinds=("comment",))
        if not any(c["login"] in self.accounts and POST.MARKER in c["body"] for c in thread):
            return False
        # its candidate reuses this read
        self._comments[pr] = thread
        return True

    def resolve(self, argument):
        value = argument.strip()
        reserved = value.lstrip("/-").lower()
        if not value or reserved == "all":
            return "all"
        if not value.startswith("@") and reserved in ("followup", "rsync"):
            return reserved
        match = re.match(r"https://github.com/([^/]+/[^/]+)/pull/(\d+)(?:[/?#]|$)", value)
        if match:
            return match[1] + "#" + match[2]
        match = re.fullmatch(r"(?:(.*?)#)?(\d+)", value)
        if match:
            repo, number = match.groups()
            if not repo:
                repo = next(r["repo"] for r in self.repos.values() if r.get("discovery") == "main")
            elif "/" not in repo:
                choices = [r["repo"] for r in self.repos.values() if r.get("key") == repo]
                if not choices:
                    choices = [
                        r["repo"] for r in self.repos.values() if r["repo"].split("/")[1] == repo
                    ]
                if len(choices) != 1:
                    raise ValueError("unknown or ambiguous PR repository")
                repo = choices[0]
            return repo + "#" + number
        if value.startswith("@"):
            return "@" + self.gh.request("users/" + quote(value[1:], safe=""))["login"]
        # a label whose page would be the followup page is not one
        known = [label for label in (*LABELS, *self.config.get("labels", [])) if not self.shares_followup(label)]
        label = next((label for label in known if label.lower() == value.lower()), None)
        if label:
            return label
        main = next(r["repo"] for r in self.repos.values() if r.get("discovery") == "main")
        labels = self.gh.pages(f"repos/{main}/labels")
        label = next((r["name"] for r in labels
                      if r["name"].lower() == value.lower() and not self.shares_followup(r["name"])), None)
        if label:
            self.config.setdefault("labels", []).append(label)
            return label
        return "@" + self.gh.request("users/" + quote(value, safe=""))["login"]

    BATCH = 50

    def batch_heads(self, prs, deadline=None):
        """Head, state, draft flag and labels of many PRs in one GraphQL query
        per repository and fifty PRs, instead of several REST reads apiece.
        A PR whose answer is missing or incomplete is left out."""
        by_repo = {}
        for pr in prs:
            repo, number = pr[3:].split("#")
            by_repo.setdefault(repo, []).append(int(number))
        out = {}
        for repo, numbers in by_repo.items():
            owner, name = repo.split("/")
            for i in range(0, len(numbers), self.BATCH):
                if deadline and time.monotonic() >= deadline:
                    return out
                part = numbers[i:i + self.BATCH]
                fields = " ".join(
                    "p%d: pullRequest(number: %d) { number state isDraft headRefOid baseRefName "
                    "labels(first: 50) { nodes { name } pageInfo { hasNextPage } } }" % (n, n) for n in part)
                query = 'query { rateLimit { cost } repository(owner: "%s", name: "%s") { %s } }' % (owner, name, fields)
                try:
                    data = self.gh.graphql(query, account="read", deadline=deadline)
                    review_metrics.count("github-points", "graphql",
                                         n=int((data.get("rateLimit") or {}).get("cost", 0)))
                    nodes = list((data.get("repository") or {}).values())
                except Exception as error:     # a failed batch costs only its PRs
                    review_metrics.count("local", "shadow batch failed")
                    print("discovery: shadow batch failed: %s" % str(error)[:200], file=sys.stderr)
                    continue
                for node in nodes:
                    try:
                        if not node or node["labels"]["pageInfo"]["hasNextPage"]:
                            continue
                        out[canonical("pr:%s#%d" % (repo, node["number"]))] = dict(
                            head=str(node["headRefOid"]), state=str(node["state"]), draft=bool(node["isDraft"]),
                            base=node["baseRefName"], labels=[str(x["name"]) for x in node["labels"]["nodes"]])
                    except (KeyError, TypeError, ValueError):
                        continue
        return out

    def predict(self, pr, heads):
        """What the batched read alone says about a followup PR: gone, the
        head we last reviewed, or moved. None when it cannot say."""
        h = heads.get(pr)
        if not h:
            return None
        if h["state"] != "OPEN" or (h["draft"] and "AIReview" not in h["labels"]):
            return "DROPPED"
        told = self.told_locally(pr)
        if not told:
            return None
        # a moved head needs the full read, whatever it then decides
        return "REUSE" if same_head(h["head"], told) else "FETCH"

    def told_locally(self, pr):
        """The head our last posted comment named, from local receipts: that
        of the newest generation whose comment was posted. A legacy review's
        comment, or one held or not yet sent, says nothing."""
        if not self.store:
            return None
        # the current review only: walking the history hashes every bundle
        bundle = self.store.bundle(pr)
        if not bundle or bundle.get("legacy"):
            return None
        for intent in bundle["intents"]:
            if intent["kind"] == "comment":
                receipt = self.store.receipt_of(intent["id"], {})
                if receipt.get("state") == "posted":
                    return bundle["inputs"].get("head")
        return None

    SHADOW_SECONDS = 120

    @staticmethod
    def stage(candidate):
        """Discovery's decision at the same stage as the prediction: settled
        from the head alone, or needing the full read (a review, a deferral,
        or reuse found only by comparing diffs)."""
        if candidate["classification"] == "REUSE" and candidate.get("reason") == "head already told":
            return "REUSE"
        if candidate["classification"] == "DROPPED" and candidate.get("reason") != "no AI comment with told-head":
            return "DROPPED"
        return "FETCH"          # including a drop that only the thread could decide

    def shadow(self, wanted, out):
        """Run the batched read beside the per-PR reads and count where its
        prediction agrees, so it can replace them once it is shown right.
        Nothing here may fail or slow discovery: every error is counted and
        the whole is bounded in time."""
        started = time.monotonic()
        deadline = started + self.SHADOW_SECONDS
        try:
            heads = self.batch_heads(wanted, deadline)
        except Exception as error:
            review_metrics.count("local", "shadow failed")
            print("discovery: shadow failed: %s" % str(error)[:200], file=sys.stderr)
            return
        for c in out:
            if time.monotonic() >= deadline:
                review_metrics.count("local", "shadow out of time")
                break
            try:
                predicted = self.predict(c["pr"], heads)
                actual = self.stage(c)
            except Exception:
                review_metrics.count("local", "shadow error")
                continue
            if predicted is None:
                review_metrics.count("local", "shadow unknown" if c["pr"] in heads else "shadow unread")
            elif predicted == actual:
                review_metrics.count("local", "shadow agree")
            else:
                review_metrics.count("local", "shadow disagree %s->%s" % (predicted, actual))
                print("discovery: shadow predicted %s for %s, reads said %s (%s)"
                      % (predicted, c["pr"], actual, c.get("reason")), file=sys.stderr)
        review_metrics.count("local", "shadow", seconds=time.monotonic() - started)

    def discover(self, mode):
        ticket = self.store.ticket() if self.store else 0
        mode = self.resolve(mode)
        if mode != "rsync":
            self.swept()
        manifests = self.manifests(mode)
        orphans, missed = set(), []
        pr_match = re.fullmatch(r"(?:https://github.com/)?([^/]+/[^/#]+)(?:/pull/|#)(\d+)", mode)
        if mode == "followup":
            keys = set(self.board_rows()) | {p for rows in manifests.values() for p in rows}
            # Only PRs we worked on recently: everything older would cost its
            # GitHub reads every followup, for ever. Decided locally; a PR
            # outside the window comes back when it is labelled or asked for.
            # A followup interval of overlap, so a push just before a PR
            # leaves the window is still seen.
            # measured from the last followup discovery that completed, so a
            # failed or interrupted one never moves the window past a PR it
            # did not look at
            days = float(self.config.get("followup_days", 14))
            started = time.time()
            covered = (read_json(self.store.root / "followup-coverage.json", {}).get("at", started)
                       if self.store else started)
            cutoff = min(started, covered) - days * 86400 - 6 * 3600
            # a reviewed PR off every page and the board; the updated bound
            # limits these, so they skip the window below. Held coverage
            # widens the cutoff: cap it, so a lasting failure cannot grow this
            since = max(cutoff, started - 3 * days * 86400)
            orphans = self.commented(self.swept(), since, missed) - keys
            keys |= orphans
        elif pr_match:
            keys = {canonical(f"pr:{pr_match[1]}#{pr_match[2]}")}
            mode = "pr"
        else:
            swept = (
                {"rsyncproject/rsync": self.repos["rsyncproject/rsync"]}
                if mode == "rsync"
                else self.swept()
            )
            keys = self.search(mode, swept)
            if mode == "rsync" and not keys:
                return []
            if mode in LABELS or mode == "rsync":
                keys |= set(manifests.get(mode, {}))
        if mode == "followup" and self.store:
            recent = {pr for pr in keys if pr in orphans or self.store.in_followup_window(pr, cutoff)}
            review_metrics.count("local", "followup outside window", n=len(keys) - len(recent))
            keys = recent
        routing = validate(self.config.get("routing", DEFAULT))
        if mode == "followup":
            # listed on the followup page but no longer in the window: the
            # controller takes them off it; a failed search may have missed one
            page = self.followup_page()
            self.unlisted = dict(page=page, ticket=ticket, prs=[])
            if (self.store and not missed and not getattr(self, "sweep_partial", False)
                    and owner(routing, mode) == "new"):
                rows = read_json(self.store.root / "membership" / (digest(canonical(page)) + ".json"), {})
                self.unlisted["prs"] = sorted(
                    pr for pr, row in rows.items()
                    if isinstance(row, dict) and not row.get("removed") and pr not in keys
                    and owner(routing, mode, pr[3:].split("#")[0]) == "new")
        wanted = []
        for pr in sorted(keys):
            repository = pr[3:].split("#")[0]
            if owner(routing, mode, repository) != "new":
                continue
            # During a repository canary, shared label/author destinations
            # still belong to old publication. Do not partially overwrite them.
            if mode not in ("pr", "rsync") and owner(routing, mode) != "new":
                continue
            wanted.append(pr)
        # Each candidate is a handful of independent GitHub round trips; one
        # at a time, 170 PRs took a quarter of an hour.
        workers = int(self.config.get("discovery_workers", 8))

        def marked(pr):
            if pr not in orphans:
                return True
            try:
                return self.ours(pr)
            except (OSError, TimeoutError, KeyError) as error:
                print("discovery: skipping %s: %s" % (pr, str(error)[:200]), file=sys.stderr)
                missed.append(pr)
                return False

        if orphans & set(wanted):
            # one comments read each, not a whole candidate's
            with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
                checked = dict(zip(wanted, pool.map(marked, wanted)))
            review_metrics.count("local", "followup off-page", n=sum(checked[pr] for pr in orphans if pr in checked))
            wanted = [pr for pr in wanted if checked[pr]]
            if mode == "followup" and self.store and not getattr(self, "sweep_partial", False):
                # found only by a comment of ours that is not a review
                rows = read_json(self.store.root / "membership" / (digest(canonical(self.unlisted["page"]))
                                                                  + ".json"), {})
                self.unlisted["prs"] = sorted(set(self.unlisted["prs"]) | {
                    pr for pr, ok in checked.items()
                    if not ok and pr not in missed and isinstance(rows.get(pr), dict)
                    and not rows[pr].get("removed")})

        def one(pr):
            # one PR GitHub will not describe costs that PR this run, not
            # the run: it keeps its rows and the next run picks it up
            try:
                return self.candidate(pr, mode, manifests)
            except (OSError, TimeoutError, KeyError, subprocess.TimeoutExpired) as error:
                print("discovery: skipping %s: %s" % (pr, str(error)[:200]), file=sys.stderr)
                self.skipped.append(pr)
                if pr in orphans:
                    missed.append(pr)
                if mode == "followup" and self.store:
                    # unread, it may have changed: keep it in the window
                    self.store.mark_pending(pr, "discovery error")
                return None

        self.skipped = []
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            out = [c for c in pool.map(one, wanted) if c is not None]
        for candidate in out:
            candidate["observation"] = ticket
        if mode == "followup" and self.config.get("shadow_batch", True):
            self.shadow(wanted, out)
        if mode == "followup" and self.store:
            # the controller records coverage once these candidates are
            # durable in its run; recording it here could lose a review to a
            # crash before then
            if missed or getattr(self, "sweep_partial", False):
                # an orphan has no row to hold it in the window: the search
                # finds it again only while coverage stays put
                print("discovery: followup coverage held, %d off-page reads failed%s" % (
                    len(missed), ", submodule sweep failed" if getattr(self, "sweep_partial", False) else ""),
                      file=sys.stderr)
                review_metrics.count("local", "followup coverage held")
                self.followup_started = None
                coverage = self.store.root / "followup-coverage.json"
                if not coverage.exists():
                    # with none, the next run would measure from its own start
                    atomic(coverage, {"at": started})
            else:
                self.followup_started = started
        if mode == "followup" and not any(c["classification"] == "REVIEW" for c in out):
            # nothing reviewed: only the followup page, kept to the window
            page = self.followup_page()
            for c in out:
                c["destinations"] = [page] if page in c.get("destinations", []) else []
        return sorted(out, key=lambda c: (c["created_at"], c["pr"]))

    def candidate(self, pr, mode, manifests=None):
        read_at = time.time()
        result = self._candidate(pr, mode, manifests)
        # when this PR was read, for admission to judge the read's age
        result["discovered_at"] = read_at
        return result

    def _candidate(self, pr, mode, manifests=None):
        manifests = self.manifests(mode) if manifests is None else manifests
        key_pr = pr
        repo, number = pr[3:].split("#")
        number = int(number)
        meta = self.gh.request(f"repos/{repo}/pulls/{number}")
        repo = meta["base"]["repo"]["full_name"].lower()
        pr = canonical(f"pr:{repo}#{number}")
        info = self.repos.get(repo)
        if info is None:
            info = dict(
                repo=repo,
                key=repo.split("/")[1],
                house_rules="ardupilot" if repo.startswith("ardupilot/") else "none",
                post_comments=repo.startswith("ardupilot/"),
            )
        key = (info.get("key", "") + "#" if info.get("key") else "") + str(number)
        head, base = meta["head"]["sha"], meta["base"]["sha"]
        labels = [x["name"] for x in meta.get("labels", [])]
        memberships = [label for label, rows in manifests.items() if pr in rows]
        old = manifests.get(mode, {}).get(pr, {})
        if not old and memberships:
            old = manifests[memberships[0]][pr]
        old = dict(head=old) if isinstance(old, str) else old
        # A label PR at its published head is reused whatever its thread
        # says; the thread is the costly part of a candidate (several paged
        # calls), so it is read only when the review can use it.
        # A draft is left alone unless someone asked for a review of it.
        skip_draft = meta["draft"] and "AIReview" not in labels
        reuse = (
            (mode in LABELS or mode == "rsync")
            and meta["state"] == "open"
            and not skip_draft
            and ("AIReview" if mode == "rsync" else mode) in labels
            and same_head(head, old.get("head"))
        )
        if reuse:
            thread = []
        elif mode == "followup":
            # Our last comment, and the head it reviewed, are in the issue
            # comments alone. Reviews and inline comments are only fetched
            # for a PR that has moved on and will be reviewed: reading all
            # three for every PR made a followup's discovery take minutes.
            thread = self._comments.pop(key_pr, None) or self.gh.thread(repo, number, kinds=("comment",))
            told = [c for c in thread if c["login"] in self.accounts and POST.MARKER in c["body"]]
            last = max(told, key=lambda c: (c["at"] or "", c["id"])) if told else None
            if last and not same_head(head, POST.told_head(last["body"])):
                thread += self.gh.thread(repo, number, kinds=("review_comment", "review"))
        else:
            thread = self.gh.thread(repo, number)
        ours = [
            c
            for c in thread
            if c["kind"] == "comment" and c["login"] in self.accounts and POST.MARKER in c["body"]
        ]
        previous = dict(max(ours, key=lambda c: (c["at"] or "", c["id"]))) if ours else None
        if previous:
            previous["told_head"] = POST.told_head(previous["body"])
            # Legacy comments have no machine-readable finding IDs. Retain every
            # prose paragraph as an explicit previous-round obligation, rather than
            # dropping findings whose author did not use BUG/ISSUE headings.
            prose = "\n".join(previous["body"].splitlines()[3:])
            paragraphs = [p.strip() for p in re.split(r"\n\s*\n", prose) if p.strip()]
            previous["findings"] = [
                {"id": f"previous:{previous['id']}:{i}", "claim": paragraph}
                for i, paragraph in enumerate(paragraphs or [previous["body"]])
            ]
        destinations = [
            target for label in memberships if label in LABELS
            and owner(self.config.get("routing", DEFAULT), label) == "new"
            for target in self.destination(label)
        ]
        endpoint = self.config.get("endpoint", "review")
        if mode in LABELS or mode in self.config.get("labels", []):
            destinations += self.destination(mode)
        elif mode == "rsync":
            destinations += [f"page:{endpoint}/RsyncReviews/index.html"]
        elif mode == "pr":
            prefix = self.config.get("retained_prefix", "PRReviews")
            destinations += [f"page:{endpoint}/{prefix}/{repo}/{number}/index.html"]
        elif mode == "followup":
            destinations += [self.followup_page()]
        else:
            destinations += [f"page:{endpoint}/UserReviews/{quote(mode.lstrip('@'), safe='')}.html"]
        ci, checks = self.ci_state(repo, head)
        candidate = dict(
            pr=pr,
            repository=repo,
            number=number,
            node_id=meta["node_id"],
            manifest_key=key,
            head=head,
            base=base,
            merge_base=base,
            created_at=meta["created_at"],
            title=meta["title"],
            author=meta["user"]["login"],
            labels=labels,
            draft=meta["draft"],
            open=meta["state"] == "open",
            ci=ci,
            previous_comment=previous,
            previous_section=old.get("section"),
            previous_manifest_head=old.get("head"),
            rules=RULES[info["house_rules"]] + "\n" + info.get("notes", ""),
            destinations=list(dict.fromkeys(destinations)),
            mode=mode,
            thread=thread,
            post=bool(
                info.get("post_comments")
                and (
                    mode in (*LABELS, "rsync", "followup", "pr")
                    or self.config.get("authorize_post")
                )
            ),
            held=not info.get("post_comments"),
            classification="REVIEW",
            reason="new or changed head",
            configuration=self.config,
        )

        candidate["membership_removed"] = {}
        for target in candidate["destinations"]:
            label = next(
                (
                    label
                    for label in (*LABELS, *self.config.get("labels", []))
                    if "/" + label + "/" in target and not self.shares_followup(label)
                ),
                None,
            )
            candidate["membership_removed"][target] = (
                (not candidate["open"] and mode != "pr")
                or skip_draft
                or (label is not None and label not in labels)
            )

        def classify(value, reason):
            candidate.update(classification=value, reason=reason)
            if mode == "followup" and value == "DROPPED":
                # nothing to follow up: off the followup page
                candidate["membership_removed"][self.followup_page()] = True
            return candidate

        # a PR asked for by hand is reviewed even once merged
        if not candidate["open"] and mode != "pr":
            return classify("DROPPED", "closed or merged")
        if skip_draft:
            return classify("DROPPED", "draft without AIReview")
        if (mode in LABELS or mode == "rsync") and (
            "AIReview" if mode == "rsync" else mode
        ) not in labels:
            return classify("DROPPED", "label removed")
        current = self.store.bundle(pr) if self.store else None
        if current and current["inputs"]["head"] == head:
            # an imported review records none
            candidate["merge_base"] = current["inputs"].get("merge_base", candidate["merge_base"])
        if mode == "followup":
            if not previous or not previous["told_head"]:
                return classify("DROPPED", "no AI comment with told-head")
            if same_head(head, previous["told_head"]):
                return classify("REUSE", "head already told")
        elif mode != "pr" and same_head(head, old.get("head")):
            return classify("REUSE", "manifest head unchanged")
        # Like the thread, the pin check's log (a whole job log, through gh and
        # past the HTTP cache) is read only for a PR that will be reviewed.
        self.add_pin_check(candidate["ci"], repo, checks)
        try:
            self.snapshot_diff(candidate, previous["told_head"] if mode == "followup" else None)
        except (OSError, subprocess.TimeoutExpired) as error:
            return classify("DEFERRED", "diff unavailable: " + str(error))
        return candidate

    def ci(self, repo, head):
        result, checks = self.ci_state(repo, head)
        self.add_pin_check(result, repo, checks)
        return result

    def ci_state(self, repo, head):
        """CI's overall state on head, and the check runs it came from (None
        when they could not be read)."""
        observed = datetime.now(ZoneInfo("UTC")).isoformat()
        try:
            status = self.gh.request(f"repos/{repo}/commits/{head}/status")
            checks = self.gh.pages(f"repos/{repo}/commits/{head}/check-runs", field="check_runs")
            states = [x["state"] for x in status.get("statuses", [])]
            states += [
                "pending"
                if x["status"] != "completed"
                else (
                    "success" if x["conclusion"] in ("success", "neutral", "skipped") else "failure"
                )
                for x in checks
            ]
            value = (
                "failing"
                if any(s in ("failure", "error") for s in states)
                else "pending"
                if "pending" in states
                else "passing"
                if states
                else "none"
            )
        except OSError:
            value, checks = "unknown", None
        return dict(state=value, head=head, at=observed), checks

    def add_pin_check(self, result, repo, checks):
        job = (self.repos.get(repo.lower()) or {}).get("pin_check")
        if job and checks is not None:
            result["pin_check"] = self.pin_check(repo, job, checks)

    # A failed submodule pin in ArduPilot's check_branch_conventions.py log:
    #   <stamp> \x1b[31m✗\x1b[0m <commit> references <path>@<sha>: <why>
    # SKIP (~) and PASS (✓) lines have the same shape and are not failures.
    PIN_FAIL = re.compile(r"^(?:\S+ )?(?:\x1b\[[0-9;]*m)?\u2717(?:\x1b\[[0-9;]*m)? ([0-9a-f]{7,40}) "
                          r"references ([\w./-]{1,200})@([0-9a-f]{7,40}): (.*)$", re.M)
    # "(it is ahead of master)" before ArduPilot's 182796ab64f (2026-11-17);
    # CI runs the PR head's copy of the script, so older branches still say it
    PIN_REASON = (("(diverged)", "diverged"), ("(it is ahead", "ahead"),
                  ("not found in canonical repo", "missing"))

    def pin_check(self, repo, job, checks):
        """The pins CI's submodule check failed on this head, read from the log
        of the job named for the repository (repos.json pin_check). The job
        fails for many other reasons, and the check passes when GitHub's API
        errors, so only a pin its log reports as failed shows CI caught it.
        failures is None when the log could not be read. Only fixed-format
        fields are kept: the log echoes paths from the PR's own .gitmodules."""
        runs = [x for x in checks if x.get("name") == job]
        if not runs:
            return dict(job=job, state="missing", failures=None)
        run = max(runs, key=lambda x: x.get("id", 0))       # a re-run is the newer id
        if run.get("status") != "completed":
            return dict(job=job, state="running", failures=None)
        if run.get("conclusion") != "failure":
            return dict(job=job, state=run.get("conclusion") or "unknown", failures=[])
        key = (repo.lower(), run.get("id"))
        if key in self._pin_logs:
            return dict(job=job, state="failure", failures=copy.deepcopy(self._pin_logs[key]))
        try:
            log = self.gh.job_log(repo, run["id"])
        except (OSError, KeyError, ValueError) as error:
            return dict(job=job, state="failure", failures=None, error=str(error)[:200])
        failures = []
        for m in self.PIN_FAIL.finditer(log):
            reason = next((name for text, name in self.PIN_REASON if text in m[4]), "other")
            failure = dict(commit=m[1], path=m[2], sha=m[3], reason=reason)
            if failure not in failures:
                failures.append(failure)
        self._pin_logs[key] = copy.deepcopy(failures)
        return dict(job=job, state="failure", failures=failures)

    def snapshot_diff(self, candidate, old=None):
        clone = self.config.get("reference_clones", {}).get(candidate["repository"])
        if not clone:
            raise OSError("no reference clone configured")
        # candidates are discovered in parallel; git fetches into one clone
        # are not, and FETCH_HEAD is not written under a lock
        with self._sweep_lock:
            gate = self._clone_locks.setdefault(clone, threading.Lock())
        with gate:
            self._snapshot_diff(clone, candidate, old)

    def _snapshot_diff(self, clone, candidate, old):
        deadline = time.monotonic() + 120
        lock = acquire(self.store.locks, "refresh", deadline, shared=True) if self.store else None
        try:
            if self.store and lock is None:
                raise TimeoutError("refresh busy")
            # Fetches add objects/refs; they never check out the mutable base.
            # A commit the clone already has needs no fetch.
            for revision in dict.fromkeys([candidate["head"], candidate["base"]]):
                if not has_commit(clone, revision):
                    with review_metrics.timed("github", "git fetch"):
                        git(clone, "fetch", "--no-tags", "origin", revision)
            if old:
                old = self.told_commit(clone, candidate["repository"], old)
            candidate["merge_base"] = git(clone, "merge-base", candidate["base"], candidate["head"])
            # The files GitHub lists for a PR are those changed between the
            # merge base and the head, which the clone gives without a call or
            # the files endpoint's 3000-file cap; the API is the fallback.
            try:
                files = [f for f in git(clone, "diff", "--name-only", "-z", candidate["merge_base"],
                                        candidate["head"]).split("\0") if f]
                review_metrics.count("local", "files from git")
            except OSError:
                files = [
                    x["filename"]
                    for x in self.gh.pages(
                        f"repos/{candidate['repository']}/pulls/{candidate['number']}/files"
                    )
                ]
            candidate["diff"] = git(
                clone, "diff", candidate["merge_base"], candidate["head"], "--", *files
            )
            if old and rebase_only(clone, old, candidate["head"], candidate["base"], files):
                candidate.update(classification="REUSE", reason="rebase-only")
        finally:
            if lock:
                lock.close()

    def told_commit(self, clone, repository, told):
        """The full commit a comment's told head names, fetched, or None.
        Comments carry ten hex digits and a server will not fetch by
        abbreviation. A told head that is gone (force-pushed and collected)
        only loses the rebase-only shortcut; it is no reason to defer."""
        try:
            return git(clone, "rev-parse", "--verify", "--quiet", told + "^{commit}")
        except OSError:
            pass
        try:
            full = self.gh.request(f"repos/{repository}/commits/{told}")["sha"]
            with review_metrics.timed("github", "git fetch"):
                git(clone, "fetch", "--no-tags", "origin", full)
            return full
        except (OSError, KeyError, TypeError, subprocess.TimeoutExpired):
            return None

    def refresh(self, candidate):
        ticket = self.store.ticket() if self.store else 0
        fresh = self.candidate(candidate["pr"], candidate["mode"])
        choices = candidate.get("selection_modes", [])
        if fresh["reason"] == "label removed":
            mode = next((mode for mode in choices if mode in fresh["labels"]), None)
            if mode:
                fresh = self.candidate(candidate["pr"], mode)
        fresh["selection_modes"] = choices
        fresh["observation"] = ticket
        return fresh
