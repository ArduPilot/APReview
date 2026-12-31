"""Checkouts kept from one pass to the next.

An ardupilot checkout with its submodules is 1.3 GB, and each pass used to
write its own and delete it. A pass now borrows a slot under
checkouts/<repository>/<n>: wt, the files, and git, a git directory with
almost nothing in it. Its objects are the reference clone's, and its
submodules' (git/modules/<name>, where git keeps them) are those of the
reference clone's own submodules, so nothing is stored twice and a commit
fetched for one slot is there for all. Settings, hooks and refs are the
slot's own, written again for each pass, so nothing a pass or waf does to
them reaches another. Only the index is kept: from it git knows which files
differ, and writes just those.

A pass that builds also gets base, with base-git: the merge base, checked out
the same way, so that comparing before and after needs no copy of the tree."""

import fcntl
import hashlib
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid

from review_guardian import alive, identity, payload_gone
from review_lock import boot_id
from review_store import atomic, mkdir, read, unlink

# all that is kept of a git directory between passes
KEPT = {"index", "modules"}
# a slot's trees: the files and their git directory
HEAD, BASE = ("wt", "git"), ("base", "base-git")
BASE_SECONDS = 300          # all the time a base may take out of its pass's own
CONFIG = """[core]
\trepositoryformatversion = 0
\tfilemode = true
\tbare = false
\tlogallrefupdates = true
\tsymlinks = true
\tautocrlf = false
\tworktree = %s
[gc]
\tauto = 0
[maintenance]
\tauto = false
[remote "origin"]
\turl = %s
\tfetch = +refs/heads/*:refs/remotes/origin/*
"""


class Flock:
    """A kernel lock on a file, held too by every git started with its fd: one
    that outlives a killed runner still holds it."""
    def __init__(self, path, deadline):
        self.stream = open(path, "a")
        while True:
            try:
                fcntl.flock(self.stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.fd = self.stream.fileno()
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    self.stream.close()
                    raise TimeoutError("%s busy" % path)
                time.sleep(0.02)

    def close(self):
        self.stream.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def idle(slot):
    """Whether the last pass to borrow this slot is proved gone. Never stops
    anything: a lease it cannot prove finished keeps the slot."""
    try:
        lease = read(slot / "lease.json")
        if lease is None:
            return True
        # the holder first: it writes launch.json before it can go
        preparing = alive(lease["holder"])
        attempt = Path(lease["attempt"])
        launch = read(attempt / "launch.json")
        if launch is None:
            return not preparing
        # until the first status, which is read before anything else is asked,
        # its launcher may still be about to start it
        if preparing and launch.get("boot") == boot_id() and not read(attempt / "status.json"):
            return False
        return payload_gone(attempt)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def take(store, repository, head, attempt, deadline):
    """A slot for this attempt and the lock to prepare it under: one last at
    this head if any is idle, else the lowest idle one, else a new one."""
    base = store.root / "checkouts" / repository.lower().replace("/", "__")
    mkdir(base)
    with Flock(base / "lock", deadline):
        slots = sorted((p for p in base.iterdir() if p.name.isdecimal()), key=lambda p: int(p.name))
        free = sorted((p for p in slots if idle(p)), key=lambda p: last_head(p) != head)
        new = base / str(int(slots[-1].name) + 1 if slots else 0)
        for slot in [*free, new]:
            mkdir(slot)
            try:
                lock = Flock(slot / "lock", 0)
            except TimeoutError:
                continue            # a git left by a killed runner is still at work in it
            try:
                atomic(slot / "lease.json", {"attempt": str(attempt), "holder": identity()})
            except BaseException:
                lock.close()
                raise
            return slot, lock
    raise TimeoutError("no checkout slot")


def release(slot, attempt, deadline=None):
    """Give the slot back, unless another attempt has it by now."""
    slot = Path(slot)
    with Flock(slot.parent / "lock", deadline or time.monotonic() + 30):
        if read(slot / "lease.json", {}).get("attempt") == str(attempt):
            unlink(slot / "lease.json")


def last_head(slot):
    try:
        return read(slot / "state.json", {}).get("head")
    except (OSError, ValueError, AttributeError):
        return None


def repository(directory):
    """The repository a checkout belongs to, read from its files; None if
    there is no checkout."""
    try:
        gitdir = directory / ".git"
        if gitdir.is_file():
            gitdir = directory / gitdir.read_text().split("gitdir:", 1)[1].strip()
        if (gitdir / "commondir").is_file():
            gitdir = gitdir / (gitdir / "commondir").read_text().strip()
        return Path(os.path.realpath(gitdir)) if (gitdir / "HEAD").is_file() else None
    except (OSError, IndexError):
        return None


def git(options, command, deadline, **more):
    done = subprocess.run(["git", *options, *command], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          errors="surrogateescape", timeout=max(1, deadline - time.monotonic()), **more)
    if done.returncode:
        print("checkout: git %s: %s" % (" ".join(command)[:200], done.stderr.strip()[-500:]), file=sys.stderr)
        done.check_returncode()
    return done.stdout


def shared(repo):
    """Options for git in a repository itself: its config may name a main
    checkout that has gone, and git then refuses to run at all."""
    return ["-c", "gc.auto=0", "-c", "maintenance.auto=false", "--git-dir", str(repo), "--work-tree", str(repo)]


def delete(path):
    """Remove a tree whatever permissions a pass left in it."""
    def allow(function, name, error):
        try:
            os.chmod(os.path.dirname(name), 0o700)
            if not os.path.islink(name):
                os.chmod(name, 0o700)
            function(name)
        except OSError:
            pass                    # reported below, and tried again after the next pass
    if os.path.islink(path) or not os.path.isdir(path):
        path.unlink(missing_ok=True)
        return
    for top, directories, _ in os.walk(path):
        for name in directories:
            directory = os.path.join(top, name)
            if not os.path.islink(directory) and os.lstat(directory).st_mode & 0o700 != 0o700:
                os.chmod(directory, 0o700)
    shutil.rmtree(path, onerror=allow)
    if os.path.lexists(path):
        print("checkout: could not delete %s" % path, file=sys.stderr)


def aside(slot, path):
    """Out of the way at once; finish() deletes it, which can take minutes."""
    if os.path.lexists(path):
        if not os.path.islink(path) and os.path.isdir(path):
            os.chmod(path, 0o700)
        os.rename(path, slot / ("old-" + uuid.uuid4().hex))


def links_in(repo, commit, deadline):
    """The submodules a commit pins: {path: commit}."""
    entries = (e.split("\t", 1) for e in git(shared(repo), ["ls-tree", "-r", "-z", commit], deadline).split("\0") if e)
    return {path: meta.split()[2] for meta, path in entries if meta.startswith("160000 ")}


def tidy(slot, worktree, links):
    """What git itself would leave: permissions it does not track, and the
    .git of a submodule whose path the new commit uses for something else."""
    for top, directories, files in os.walk(worktree):
        relative = os.path.relpath(top, worktree)
        if relative != "." and ".git" in (*directories, *files):
            aside(slot, Path(top, ".git"))
            for names in (directories, files):
                names[:] = [n for n in names if n != ".git"]
        directories[:] = [d for d in directories
                          if os.path.normpath(os.path.join(relative, d)) not in links and not (relative == "." and d == ".git")]
        for name in [*directories, *files]:
            path = os.path.join(top, name)
            mode = os.lstat(path).st_mode
            needed = 0o700 if stat.S_ISDIR(mode) else 0o600
            if not stat.S_ISLNK(mode) and mode & needed != needed:
                os.chmod(path, stat.S_IMODE(mode) | needed)


def quoted(value):
    return '"%s"' % value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def rewrite(path, text):
    """A small file of the slot's own, left alone when it is right already."""
    try:
        if not path.is_symlink() and path.read_text() == text:
            return
    except (OSError, ValueError):
        pass
    if path.is_dir() and not path.is_symlink():
        delete(path)
    path.unlink(missing_ok=True)
    path.write_text(text)


def attributes(here, deadline):
    """The .gitattributes files in the index."""
    return git(here, ["ls-files", "-s", "-z", "--", ":(glob)**/.gitattributes"], deadline)


def endings_wrong(here, deadline):
    """Whether a file has line endings git would not have written. Git calls
    it unchanged, and leaves it, if it is right once converted."""
    listed = git(here, ["ls-files", "--eol", "-z", "--", ":(attr:text)", ":(attr:text=auto)", ":(attr:eol=lf)",
                        ":(attr:eol=crlf)"], deadline)
    for entry in filter(None, listed.split("\0")):
        index, work, *attr = entry.split("\t", 1)[0].split()
        index, work = index[2:], work[2:]
        if work != ("crlf" if index == "lf" and "eol=crlf" in attr else index):
            return True
    return False


def place(slot, worktree, gitdir, source, url, commit, deadline, fds=()):
    """Put one checkout at a commit, clean, with a git directory of its own
    over source's objects. True if the files there before were reused."""
    links = links_in(source, commit, deadline)
    refs = git(shared(source), ["for-each-ref", "--format=%(objectname) %(refname)",
                                "refs/heads", "refs/remotes", "refs/tags"], deadline)
    for again in (False, True):
        if again or worktree.is_symlink() or not worktree.is_dir() or gitdir.is_symlink() \
                or not (gitdir / "index").is_file():
            aside(slot, worktree)
            aside(slot, gitdir)
        reused = worktree.exists()
        worktree.mkdir(parents=True, exist_ok=True)
        gitdir.mkdir(parents=True, exist_ok=True)
        os.chmod(worktree, 0o755)
        try:
            tidy(slot, worktree, links)
            for entry in list(gitdir.iterdir()):
                if entry.name not in KEPT:
                    delete(entry)
            (gitdir / "objects/info").mkdir(parents=True)
            (gitdir / "refs").mkdir()
            rewrite(gitdir / "objects/info/alternates", str(source / "objects") + "\n")
            rewrite(gitdir / "HEAD", commit + "\n")
            rewrite(gitdir / "packed-refs", refs)
            if (source / "shallow").is_file():
                rewrite(gitdir / "shallow", (source / "shallow").read_text())
            rewrite(gitdir / "config", CONFIG % (os.path.relpath(worktree, gitdir), quoted(url)))
            rewrite(worktree / ".git", "gitdir: %s\n" % os.path.relpath(gitdir, worktree))
            here = ["-C", str(worktree)]
            # nor any file git was told not to look at
            if any(line[:1] == "S" or line[:1].islower() for line in git(here, ["ls-files", "-v"], deadline).splitlines()):
                raise OSError("files hidden from git")
            before = attributes(here, deadline) if reused else None
            git(here, ["reset", "--quiet", "--hard", commit], deadline, pass_fds=fds)
            git(here, ["clean", "-ffdxq"], deadline, pass_fds=fds)
            if reused and (attributes(here, deadline) != before or endings_wrong(here, deadline)):
                raise OSError("line endings may differ")
            return reused
        except (OSError, subprocess.CalledProcessError) as error:
            if again or not reused:
                raise
            print("checkout: %s written afresh: %s" % (worktree, str(error)[:200]), file=sys.stderr, flush=True)


def checkout(slot, reference, head, deadline, fds=(), tree=HEAD):
    """A tree's top level at a commit; populate() does the submodules."""
    source = repository(Path(reference))
    owner = slot if tree == HEAD else slot / tree[0]
    # a PR's commit is on no branch there: without a ref, gc could take it from under the pass
    git(shared(source), ["update-ref", "refs/apreview-slot/" + hashlib.sha256(os.path.realpath(owner).encode()).hexdigest()[:16],
                         head], deadline)
    return place(slot, slot / tree[0], slot / tree[1], source, origin(source) or str(reference), head, deadline, fds)


def origin(repo):
    return subprocess.run(["git", *shared(repo), "config", "--get", "remote.origin.url"], capture_output=True,
                          text=True, timeout=20).stdout.strip()


def resolve(url, parent):
    """A .gitmodules URL as git takes it: relative to the parent's own."""
    if not url.startswith(("./", "../")):
        return url
    parent = parent.rstrip("/")
    while url.startswith(("./", "../")):
        if url.startswith("../"):
            cut = max(parent.rfind("/"), parent.rfind(":"))
            if cut < 0:
                raise OSError("submodule URL leaves its parent's")
            parent = parent[:cut] if parent[cut] == "/" else parent[:cut + 1]
        url = url.split("/", 1)[1]
    return (parent + url if parent.endswith(":") else parent + "/" + url).rstrip("/")


def submodules(worktree, parent, deadline):
    """(path, commit, name, url) of each submodule in the index."""
    links = [entry.split("\t", 1) for entry in git(["-C", str(worktree)], ["ls-files", "-s", "-z"], deadline).split("\0")
             if entry.startswith("160000 ")]
    if not links:
        return []
    settings, listed = {}, worktree / ".gitmodules"
    if listed.is_file() and not listed.is_symlink():
        for entry in filter(None, git([], ["config", "--file", str(listed), "-z", "--list"], deadline).split("\0")):
            key, _, value = entry.partition("\n")
            if key.startswith("submodule.") and key.count(".") >= 2:
                name, _, field = key[len("submodule."):].rpartition(".")
                settings.setdefault(name, {})[field] = value
    found = []
    for meta, path in links:
        name = next((n for n, s in settings.items() if s.get("path") == path), "")
        url = settings.get(name, {}).get("url", "")
        # as git: a name is a directory under modules/, a URL never an option
        if not name or not url or url.startswith("-") or name.startswith(("-", "/")) or ".." in name.split("/"):
            raise OSError("no usable .gitmodules entry for %s" % path)
        found.append((path, meta.split()[1], name, resolve(url, parent)))
    return found


class Submodules:
    """Every submodule of one tree, at any depth, at its pinned commit."""
    def __init__(self, slot, reference, others, tree=HEAD, deadline=None):
        self.slot, self.reference = slot, Path(reference)
        self.top, self.gitdir = slot / tree[0], slot / tree[1]
        self.clones = {}            # other reference clones, by the URL they are of
        self.others = [Path(c) for c in others if c and Path(c) != self.reference and Path(c).is_dir()]
        self.missing, self.failure = [], None
        self.deadline = deadline or time.monotonic() + 600

    def clone_of(self, url):
        from review_inference import url_forms
        if not self.clones:
            self.clones[None] = None
            for clone in self.others:
                repo = repository(clone)
                if repo:
                    self.clones.update((form, repo) for form in url_forms(origin(repo)))
        return self.clones.get(url)

    def source(self, relative, parent, name, url):
        """The repository to borrow objects from: the reference clone's own
        submodule there, else a reference clone of the same URL, else one
        kept beside the slots for a submodule new to all of them."""
        repo = repository(self.reference / relative)
        if repo is None and (parent / "modules" / name / "HEAD").is_file():
            repo = Path(os.path.realpath(parent / "modules" / name))
        repo = repo or self.clone_of(url)
        if repo is None:
            repo = self.slot.parent / "repositories" / (hashlib.sha256(url.encode()).hexdigest()[:16] + ".git")
            with Flock(self.slot.parent / "lock", self.deadline):
                if not (repo / "HEAD").is_file():
                    git([], ["init", "--quiet", "--bare", str(repo)], self.deadline)
                    git([], ["--git-dir", str(repo), "config", "remote.origin.url", url], self.deadline)
        return repo

    def available(self, repo, commit, url, own):
        """Whether the repository has the commit and it came from this URL.
        Another PR may have fetched it from a fork, which says nothing about
        this one's upstream."""
        from review_inference import url_forms
        def holds(*patterns):
            done = subprocess.run(["git", *shared(repo), "for-each-ref", "--count=1", "--contains", commit, *patterns],
                                  capture_output=True, text=True, timeout=60)
            return done.returncode == 0 and bool(done.stdout)
        return holds(own) or (bool(set(url_forms(url)) & set(url_forms(origin(repo))))
                              and holds("refs/heads", "refs/remotes", "refs/tags"))

    def obtain(self, repo, commit, url):
        """Have the commit in the shared repository, under a ref that keeps it
        and says where it came from. False if upstream has no such commit."""
        from review_inference import fetch_commit, refused, upstream
        own = "refs/apreview/" + hashlib.sha256(upstream(url).encode()).hexdigest()[:16]
        if self.available(repo, commit, url, own):
            return True
        # one at a time, whichever store's pass it is
        with Flock(repo / "apreview.lock", self.deadline):
            if self.available(repo, commit, url, own):
                return True
            wanted = "+%s:%s/%s" % (commit, own, commit)
            clone = self.clone_of(url)
            if clone and clone != repo and self.available(clone, commit, url, own) and \
                    fetch_commit(repo, wanted, str(clone), self.deadline, shared(repo), local=True).returncode == 0:
                return True
            if subprocess.run(["git", *shared(repo), "cat-file", "-e", commit + "^{commit}"],
                              capture_output=True, timeout=60).returncode == 0:
                # git fetch does not ask upstream about a commit already here,
                # so ask from an empty repository, for the commit alone
                with tempfile.TemporaryDirectory(dir=self.slot) as empty:
                    git([], ["init", "--quiet", "--bare", empty], self.deadline)
                    done = fetch_commit(Path(empty), commit, upstream(url), self.deadline, ["--git-dir", empty],
                                        only=["--depth=1", "--filter=tree:0"])
                if done.returncode == 0:
                    git(shared(repo), ["update-ref", "%s/%s" % (own, commit), commit], self.deadline)
            else:
                done = fetch_commit(repo, wanted, upstream(url), self.deadline, shared(repo))
        if done.returncode == 0:
            return True
        if refused(done, commit):
            return False
        raise subprocess.CalledProcessError(done.returncode, done.args)

    def fill(self, worktree, gitdir, parent, url):
        from review_inference import upstream
        found = submodules(worktree, url, self.deadline)
        # as git submodule init does, or git calls them uninitialised
        with open(gitdir / "config", "a") as config:
            for _, _, name, link in found:
                config.write("[submodule %s]\n\tactive = true\n\turl = %s\n" % (quoted(name), quoted(link)))
        for path, commit, name, link in found:
            target = worktree / path
            relative = target.relative_to(self.top)
            try:
                repo = self.source(relative, parent, name, link)
                if not self.obtain(repo, commit, link):
                    self.missing.append((str(relative), commit, upstream(link)))
                    continue
                place(self.slot, target, gitdir / "modules" / name, repo, link, commit, self.deadline)
                self.fill(target, gitdir / "modules" / name, repo, link)
            except (OSError, subprocess.SubprocessError) as error:
                self.failure = error

    def run(self):
        from review_inference import MissingSubmodules
        source = repository(self.reference)
        self.fill(self.top, self.gitdir, source, origin(source) or str(self.reference))
        # what upstream refused is worth telling the author whatever else failed
        if self.missing:
            raise MissingSubmodules(self.missing)
        if self.failure:
            raise self.failure


def populate(job, others=()):
    """The submodules, in the pass's own process, before the model starts."""
    slot = Path(job["checkout"]["slot"])
    Submodules(slot, job["reference_clone"], others).run()
    atomic(slot / "state.json", {"head": job["head"]})
    if job["checkout"].get("base"):
        populate_base(slot, job["reference_clone"], job["checkout"]["base"], others)


def populate_base(slot, reference, commit, others):
    """The merge base beside the head. A pass can do without it, so failure
    leaves an empty directory, which its inputs explain."""
    base, unready = slot / BASE[0], slot / "base-unready"
    deadline = time.monotonic() + BASE_SECONDS
    try:
        if os.path.lexists(unready):        # from a pass this failed for: git mends it
            aside(slot, base)
            os.rename(unready, base)
        checkout(slot, reference, commit, deadline, tree=BASE)
        Submodules(slot, reference, others, BASE, deadline).run()
    except Exception as error:
        print("checkout: no base tree: %s" % str(error)[:300], file=sys.stderr, flush=True)
        if os.path.lexists(base):
            os.rename(base, unready)
        mkdir(base)


def finish(job):
    """After a pass: drop its build output and give the slot back."""
    slot = Path(job["checkout"]["slot"])
    with Flock(slot / "lock", time.monotonic() + 30) as lock:
        for tree in (slot / HEAD[0], slot / BASE[0]):
            if not (tree / ".git").exists():
                continue            # git would look for a repository further up
            try:
                git(["-C", str(tree)], ["clean", "-ffdxq"], time.monotonic() + 300, pass_fds=(lock.fd,))
            except (OSError, subprocess.SubprocessError):
                pass                # the next pass cleans again
        for old in slot.glob("old-*"):
            try:
                delete(old)
            except OSError as error:
                print("checkout: could not delete %s: %s" % (old, error), file=sys.stderr)
        release(slot, job["checkout"]["attempt"])
