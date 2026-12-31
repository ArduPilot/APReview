"""Build a real CLI attempt from frozen configuration; no inference at import."""

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

import review_checkout
from review_lock import acquire
from review_store import atomic, mkdir

BIN = Path(__file__).resolve().parent
COMMANDS = BIN.parents[1] / "commands"
PROMPTS = dict(primary="primary", cold="cold", validation="validate", reconciliation="reconcile")
# the passes that build and test; the others almost never compare builds
WITH_BASE = ("primary", "reconciliation")


def prepare(store, path, job, config):
    try:
        return _prepare(store, path, job, config)
    except (subprocess.SubprocessError, KeyError) as error:
        raise OSError("attempt preparation failed: " + str(error)) from error


def _prepare(store, path, job, config):
    reference = Path(config["reference_clones"][job["repository"]]).resolve()
    deadline = time.monotonic() + config.get("permit_timeout", 120)
    lock = acquire(store.locks, "refresh", deadline, shared=True)
    if lock is None:
        raise TimeoutError("worktree refresh region busy")
    with lock:
        check = subprocess.run(
            ["git", "-C", str(reference), "config", "--get-regexp", r"remote\..*\.promisor"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if any(line.split()[-1].lower() == "true" for line in check.stdout.splitlines()):
            raise OSError("partial reference clones are forbidden")
        slot, borrowed = review_checkout.take(store, job["repository"], job["head"], path, deadline)
        try:
            with borrowed:
                reused = review_checkout.checkout(slot, reference, job["head"], deadline, fds=(lock.fd, borrowed.fd))
            job["checkout"] = dict(slot=str(slot), attempt=str(path), reused=reused)
            if job.get("kind") in WITH_BASE and job.get("merge_base") not in (None, "", job["head"]):
                job["checkout"]["base"] = job["merge_base"]
            configure_attempt(store, path, job, config)
        except BaseException:
            review_checkout.release(slot, path)
            raise


def configure_attempt(store, path, job, config):
    """Configure a pass after its caller has populated the pinned worktree."""
    provider = config["providers"][job["provider"]]
    reference = Path(config["reference_clones"][job["repository"]]).resolve()
    worktree = Path(job["checkout"]["slot"]) / "wt" if "checkout" in job else path / "wt"
    logs = path / "buildlogs"
    mkdir(logs)
    scratch = path / "scratch"
    mkdir(scratch)
    job.update(
        worktree=str(worktree),
        reference_clone=str(reference),
        account=provider["account"],
        exclusive_account=provider.get("exclusive_account", True),
        account_slots=provider.get("account_slots", 8),
    )
    env = job["env"]
    # Resolve symlinks too; an alias of the base Tools/autotest is still the base.
    base_tools = reference / "Tools" / "autotest"
    paths = [
        p
        for p in config.get("path", os.environ["PATH"]).split(os.pathsep)
        if p and Path(p).resolve() != base_tools
    ]
    env["PATH"] = os.pathsep.join([str(BIN), str(worktree / "Tools" / "autotest"), *paths])
    env["BUILDLOGS"] = str(logs)
    # Scratch work stays inside the attempt, where GC finds it; caches are
    # shared across attempts, outside the store.
    cache = Path(env.get("REVIEW_ROOT") or os.environ.get("REVIEW_ROOT") or store.root.parent) / "cache"
    env["REVIEW_SCRATCH"] = env["TMPDIR"] = str(scratch)
    env["REVIEW_VENVS"] = str(cache / "venvs")
    env["UV_CACHE_DIR"] = str(cache / "uv")
    env["PIP_CACHE_DIR"] = str(cache / "pip")
    env["npm_config_cache"] = str(cache / "npm")
    # the wrapper exports it, but a systemd guardian need not inherit that
    env.setdefault("CCACHE_DIR", str(cache.parent / "ccache"))
    for name in ("venvs", "uv", "pip", "npm"):
        mkdir(cache / name)
    base = base_tree(job)
    # empty, not absent: the guardian adds this to whatever it inherited
    env["REVIEW_BASE"] = str(base) if base else ""
    env["REVIEW_DATA"] = str(store.root)
    env["REVIEW_HEAVY_SIZE"] = str(config.get("heavy_size", 4))
    env["REVIEW_HEAVY_WAIT"] = str(config.get("permit_timeout", 120))
    env["CLAUDE_CONFIG_DIR" if job["provider"] == "claude" else "CODEX_HOME"] = provider["home"]
    import review_presentation
    presentation = review_presentation.normalise(config.get("presentation"))
    result_file = path / __import__("review_schema").FILES[job["kind"]]
    if presentation["renderer"]:
        mkdir(path / "evidence")
        render_inputs(path, job, result_file, presentation["renderer"])
    prompt = config.get("prompts", {}).get(job["kind"])
    if prompt is None:
        # only a legacy run may fall back to the live prompt files
        if presentation != review_presentation.LEGACY:
            raise KeyError("prompt for %s not frozen in the run" % job["kind"])
        prompt = (COMMANDS / ("review-" + PROMPTS[job["kind"]] + ".md")).read_text()
    if presentation["inputs"] == "files":
        prompt += "\nRead " + str(path / "inputs" / "README.md") + ". Write " + str(result_file) + ".\n"
    else:
        prompt += "\nRead " + str(path / "job.json") + ". Write " + str(result_file) + ".\n"
    if presentation["renderer"]:
        prompt += "Check your result: " + check_command(result_file) + "\n"
    else:
        prompt += "Schema validator: " + str(BIN / "review_schema.py") + "\n"
    prompt += "Repository house rules:\n" + job.get("rules", "")
    grants = list(dict.fromkeys([str(path), str(worktree), *([str(base)] if base else []),
                                 *provider.get("granted_directories", [])]))
    if job["provider"] == "claude":
        command = [
            "claude",
            "-p",
            prompt,
            "--model",
            provider["model"],
            "--effort",
            provider["effort"],
            "--permission-mode",
            provider["permission_mode"],
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        for directory in grants:
            command += ["--add-dir", directory]
    else:
        model, effort, home = provider["model"], provider["effort"], provider["home"]
        if job.get("refused_before"):
            # the content filter declined this pass once; ask another model,
            # on another login when one is set
            model = provider.get("fallback_model") or model
            effort = provider.get("fallback_effort") or effort
            home = provider.get("fallback_home") or home
            job["fallback"] = dict(model=model, effort=effort, home=home)
            job["env"]["CODEX_HOME"] = job["account"] = home
        command = [
            "codex",
            "exec",
            "--json",
            "--skip-git-repo-check",
            "--model",
            model,
            "-c",
            'model_reasoning_effort="' + effort + '"',
            # a login's own config may ask for approvals no one can give
            "-c",
            'approval_policy="never"',
            "--sandbox",
            provider["permission_mode"],
        ]
        for directory in grants:
            command += ["--add-dir", directory]
        command += [prompt]
    job["cli_command"] = command
    job["command"] = [sys.executable, str(BIN / "review_inference.py")]


def base_tree(job):
    """Where the pass's checkout of the merge base is, if it gets one."""
    checkout = job.get("checkout") or {}
    return Path(checkout["slot"]) / review_checkout.BASE[0] if checkout.get("base") else None


def base_lines(job):
    """The base tree as the inputs' README describes it."""
    base = base_tree(job)
    return ["- its merge base %s, to build and compare with (REVIEW_BASE; empty if it could not be prepared): %s"
            % (job["checkout"]["base"][:12], base)] if base else []


def check_command(result_file):
    return "python3 %s check %s" % (BIN / "review_schema.py", result_file)


# what the main review inputs in job.json hold
JOB_INPUTS = {"title": "the PR title", "diff": "the PR diff at the pinned head",
              "thread": "the PR conversation", "rules": "the repository's house rules",
              "previous_comment": "our previous comment and its findings",
              "previous_section": "our previous report section",
              "previous_ids": "our previous findings (what each pass owes them: see its prompt)",
              "primary_result": "the primary review to challenge", "primary_ids": "its finding ids",
              "results": "the primary, cold and validation results", "finding_ids": "every id to settle",
              "fresh_snapshot": "the PR as it is now: title, head, thread", "ci": "CI state"}
# fields that only run the pass; every other field is a fact about the review
RUNNER_FIELDS = {"schema", "run", "job", "attempt", "generation", "kind", "provider", "account",
                 "exclusive_account", "account_slots", "input_digest", "abort_path", "registered", "env",
                 "wall_timeout", "pool_size", "permit_timeout", "command", "cli_command", "stub",
                 "configuration", "worktree", "checkout", "reference_clone", "refused_before", "fallback", "presentation",
                 "result_sources"}


def size(value):
    """A field as the README describes it: a short plain value itself, else
    its size as JSON text, with lines too for text."""
    import json
    if isinstance(value, (int, str)) and not isinstance(value, bool) and len(str(value)) <= 80 and "\n" not in str(value):
        return json.dumps(value)
    chars = len(json.dumps(value))
    out = "%d %s" % (chars, "char" if chars == 1 else "chars")
    if isinstance(value, str) and "\n" in value:
        lines = len(value.splitlines())
        out += ", %d %s" % (lines, "line" if lines == 1 else "lines")
    return out


def schema_inputs(path, job, result_file):
    """Renderer 1: a README of where everything is, the result format and a
    result skeleton, beside job.json."""
    import json
    import review_schema
    kind = job["kind"]
    lines = ["# Inputs for this %s pass" % kind, "",
             "Paths:", "",
             "- job directory (REVIEW_JOB_DIR): %s" % path,
             "- the PR at its pinned head %s: %s" % (job.get("head", "?")[:12], job.get("worktree", path / "wt")),
             *base_lines(job),
             "- scratch for builds and temporary files (REVIEW_SCRATCH): %s" % (path / "scratch"),
             "- your retained evidence: %s; cite it as evidence/<name>, relative to the job directory"
             % (path / "evidence"),
             "- the result to write: %s" % result_file, "",
             "Review inputs, all in %s (sizes as the JSON text):" % (path / "job.json"), ""]
    facts = [k for k in job if k not in RUNNER_FIELDS and k not in JOB_INPUTS]
    for key in [k for k in JOB_INPUTS if k in job] + facts:
        what = JOB_INPUTS.get(key)
        lines.append("- `%s`: %s%s" % (key, (what + ", ") if what else "", size(job[key])))
    lines += ["", "Its other fields (%s) only run this pass." % ", ".join(sorted(RUNNER_FIELDS)),
              "", "This directory, inputs/, describes your result and repeats nothing from job.json:", ""]
    files = {"schema.md": review_schema.describe(kind),
             "result-skeleton.json": json.dumps(review_schema.skeleton(job), indent=1) + "\n"}
    lines += ["- inputs/schema.md (%d chars): the result format" % len(files["schema.md"]),
              "- inputs/result-skeleton.json (%d chars): your result, to copy and fill in"
              % len(files["result-skeleton.json"]),
              "- inputs/manifest.json: digests of these files, for the runner",
              "", "Check your result: " + check_command(result_file), ""]
    files["README.md"] = "\n".join(lines)
    return files


def render_inputs(path, job, result_file, renderer):
    """inputs/, whole: written into a staging directory with a manifest of
    every file's digest, each file and directory fsynced, then renamed into
    place, all before the supervisor publishes job.json."""
    import hashlib
    import json
    from review_store import fsync_dir
    if renderer == 1:
        files = schema_inputs(path, job, result_file)
    else:
        import review_inputs
        import review_schema
        files = review_inputs.render(path, job, result_file, RUNNER_FIELDS, check_command,
                                     review_schema.describe, review_schema.skeleton, base_lines(job))
    files["manifest.json"] = json.dumps(dict(renderer=renderer, files={
        name: hashlib.sha256(text.encode()).hexdigest() for name, text in sorted(files.items())}), indent=1) + "\n"
    staging = path / ("inputs.tmp-%d" % os.getpid())
    shutil.rmtree(staging, ignore_errors=True)
    mkdir(staging)
    directories = {staging}
    for name, text in files.items():
        target = staging / name
        if target.parent != staging:
            mkdir(target.parent)
            directories.add(target.parent)
        with open(target, "w") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
    for directory in sorted(directories, key=lambda d: -len(d.parts)):
        fsync_dir(directory)
    os.rename(staging, path / "inputs")
    fsync_dir(path)


# files every inputs/ of a renderer must hold, whatever the pass
REQUIRED = {1: {"README.md", "schema.md", "result-skeleton.json"},
            2: {"README.md", "schema.md", "result-skeleton.json", "facts.md", "previous.md"}}


def verify_inputs(path, renderer=None):
    """Whether inputs/ is exactly what its manifest says, made by this
    renderer, and holds what that renderer always writes: every listed file
    present with its digest, no other file. None when there is no inputs/
    and none was expected."""
    import hashlib
    import json
    inputs = path / "inputs"
    if not inputs.exists():
        return None if not renderer else False
    try:
        manifest = json.loads((inputs / "manifest.json").read_text())
        listed = manifest["files"]
        if renderer and manifest.get("renderer") != renderer:
            return False
        if renderer and not REQUIRED.get(renderer, set()) <= set(listed):
            return False
        present = {str(p.relative_to(inputs)) for p in inputs.rglob("*") if p.is_file()} - {"manifest.json"}
        return present == set(listed) and all(
            hashlib.sha256((inputs / name).read_bytes()).hexdigest() == digest for name, digest in listed.items())
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def cleanup(store, job):
    if not job.get("worktree"):
        return
    if "checkout" in job:
        review_checkout.finish(job)
        return
    lock = acquire(store.locks, "refresh", time.monotonic() + 5, shared=True)
    if lock is None:
        return
    with lock:
        # An ardupilot worktree holds every submodule checkout; on a busy box
        # removing it took longer than the twenty seconds it was given, and
        # the failure was fatal to an attempt whose review had succeeded.
        try:
            subprocess.run(
                ["git", "-C", job["reference_clone"], "worktree", "remove", "--force", job["worktree"]],
                capture_output=True,
                timeout=600,
                check=True,
                pass_fds=(lock.fd,),
            )
        except (subprocess.SubprocessError, OSError):
            shutil.rmtree(job["worktree"], ignore_errors=True)
            subprocess.run(["git", "-C", job["reference_clone"], "worktree", "prune"],
                           capture_output=True, timeout=120, pass_fds=(lock.fd,))


def main():
    import json

    directory = Path(os.environ["REVIEW_JOB_DIR"])
    job = json.loads((directory / "job.json").read_text())
    # a pass never runs on inputs that are not exactly what was rendered,
    # nor without the inputs its presentation needs
    import review_presentation
    try:
        renderer = review_presentation.normalise(job.get("presentation"))["renderer"]
    except ValueError:
        renderer = -1                   # a presentation this code cannot run
    if verify_inputs(directory, renderer) is False or renderer == -1:
        print("inputs/ does not match its manifest", file=sys.stderr)
        sys.exit(2)
    os.chdir(job["worktree"])
    # Prefetch dependencies before any test enters an isolated network namespace.
    others = (job.get("configuration") or {}).get("reference_clones", {}).values()
    try:
        if "checkout" in job:
            review_checkout.populate(job, others)
        else:
            init_submodules(job["worktree"], job.get("reference_clone"), others)
    except MissingSubmodules as error:
        result = missing_result(job, error.args[0])
        if result is None:
            raise
        import review_schema
        atomic(directory / review_schema.FILES[job["kind"]], result)
        sys.exit(0)
    os.execvpe(job["cli_command"][0], job["cli_command"], os.environ)


def url_forms(url):
    """The spellings a .gitmodules may use for one GitHub repository."""
    m = re.match(r"(?:https?|git)://github\.com/(.+?)(?:\.git)?/?$", url)
    if not m:
        return [url]
    return ["%s://github.com/%s%s" % (scheme, m.group(1), suffix)
            for scheme in ("https", "http", "git") for suffix in ("", ".git")]


def local_submodules(reference, others=(), deadline=None):
    """git -c url rewrites to local copies, one per URL: another reference
    clone of that repository first (it has every branch), else a submodule
    checkout in the reference clone, else one in another reference clone."""
    limit = lambda t: t if deadline is None else min(t, remaining(deadline, ["git"]))
    clones = [c for c in (reference, *others) if c and Path(c).is_dir()]
    dedicated, checkouts = [], []
    for clone in clones:
        if clone != reference:
            origin = subprocess.run(["git", "config", "--get", "remote.origin.url"],
                                    cwd=clone, capture_output=True, text=True, timeout=limit(20))
            dedicated.append((str(clone), origin.stdout.strip()))
        out = subprocess.run(
            ["git", "submodule", "foreach", "--quiet", "--recursive",
             'echo "$toplevel/$sm_path $(git config --get remote.origin.url)"'],
            cwd=clone, capture_output=True, text=True, timeout=limit(60))
        for line in out.stdout.splitlines():
            local, _, url = line.rpartition(" ")
            if url and local and Path(local).is_dir():
                checkouts.append((clone != reference, local, url))
    # stable sort: the reference clone's own checkouts before other clones'
    pairs = dedicated + [(local, url) for _, local, url in sorted(checkouts, key=lambda c: c[0])]
    rewrites, seen = [], set()
    for local, url in pairs:
        for form in url_forms(url) if url else ():
            if form not in seen:
                seen.add(form)
                rewrites += ["-c", "url.%s.insteadOf=%s" % (local, form)]
    return rewrites


def remaining(deadline, command):
    left = deadline - time.monotonic()
    if left <= 0:
        raise subprocess.TimeoutExpired(command, 0)
    return left


def missing_commits(top, tree, deadline):
    """(clone, commit) for each submodule already cloned under top, nested
    ones included, that lacks the commit its parent pins, from git's trees."""
    command = ["git", "ls-tree", "-r", "-z", tree]
    listing = subprocess.run(command, cwd=top, check=True, capture_output=True,
                             timeout=remaining(deadline, command)).stdout
    missing = []
    for entry in filter(None, listing.split(b"\0")):
        meta, _, path = entry.partition(b"\t")
        _, kind, commit = meta.decode().split()
        if kind != "commit":
            continue
        module = Path(top) / os.fsdecode(path)
        # not cloned yet (git -C would find the parent repository instead),
        # or reached through a symlink
        if not (module / ".git").exists() or module.resolve() != Path(top).resolve() / os.fsdecode(path):
            continue
        command = ["git", "cat-file", "-e", commit + "^{commit}"]
        if subprocess.run(command, cwd=module, capture_output=True,
                          timeout=remaining(deadline, command)).returncode:
            missing.append((module, commit))
        else:
            missing += missing_commits(module, commit, deadline)
    return missing


class MissingSubmodules(Exception):
    """(path, commit, url) of pinned submodule commits upstream does not have."""


def missing_result(job, missing):
    """A REQUEST CHANGES result, in place of a review, telling the author to
    publish the submodule commits; None when this pass cannot say so."""
    import review_schema
    from urllib.parse import urlsplit
    def shown(url):
        # never publish credentials, a query or a local path
        parts = urlsplit(url)
        host = parts.netloc.rpartition("@")[2]
        return parts.scheme + "://" + host + parts.path if parts.scheme in ("https", "http", "git", "ssh") and host \
            else "its repository"
    def printable(path):
        return path.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")
    text = ("This PR can't be reviewed: it pins submodule commits that aren't on the submodule's repository.\n\n"
            + "".join("- `%s` is pinned at `%s`, which %s does not have.\n" % (printable(path), commit, shown(url))
                      for path, commit, url in missing)
            + "\nPlease push those commits, or point the submodules at published commits.")
    evidence = dict(commands=[], artifacts=[], configuration=review_schema.SUBMODULES_MISSING)
    result = {k: job[k] for k in review_schema.IDENTITY}
    result.update(schema=1, status="complete", gaps=[], heavy=False)
    kind = job["kind"]
    if kind in ("primary", "cold"):
        result.update(verdict="REQUEST CHANGES", clean=[], findings=[dict(
            id=kind + ":submodule", kind="BUG", severity="blocking: the PR cannot be built", claim=text,
            location={"non_line_specific": True}, status="VERIFIED", evidence=evidence)],
            previous=[dict(id=i, disposition="STILL OPEN", rationale="not re-checked: submodule commits are missing")
                      for i in job.get("previous_ids", [])])
    elif kind == "validation":
        # only a review that is all ours: real findings are not ours to confirm
        if set(job.get("primary_ids", [])) != {"primary:submodule"} or \
                not review_schema.submodules_missing(job.get("primary_result") or {}):
            return None
        result.update(new=[], outcomes=[dict(id=i, outcome="CONFIRM", evidence=evidence)
                                        for i in job.get("primary_ids", [])])
    else:
        ids = job.get("finding_ids", [])
        results = job.get("results") or {}
        ours = [i for i in ("primary:submodule", "cold:submodule")
                if i in ids and review_schema.submodules_missing(results.get(i.split(":")[0]) or {})]
        previous = [i for i in ids if i.startswith("previous:")]
        if not ours or set(ids) - set(ours) - set(previous):
            return None
        outcomes = [dict(id=ours[0], blocking=True, actionable=True, disposition="retained",
                         rationale="", evidence=evidence)]
        outcomes += [dict(id=i, blocking=True, actionable=True, disposition="merged", target=ours[0],
                          rationale="the same missing commits", evidence=evidence) for i in ours[1:]]
        # the last round's findings stay open, unchecked
        outcomes += [dict(id=i, blocking=False, actionable=True, disposition="retained",
                          rationale="not re-checked: submodule commits are missing", evidence=evidence)
                     for i in previous]
        if previous:
            text += "\n\nThe previous review's findings have not been re-checked."
        result.update(verdict="REQUEST CHANGES", outcomes=outcomes, section_md=text, comment_md=text,
                      summary=review_schema.SUBMODULES_MISSING)
    return result


def upstream(url):
    """GitHub no longer serves git://."""
    return re.sub(r"^git://github\.com/", "https://github.com/", url)


def fetch_commit(repo, commit, url, deadline, options=(), local=False, only=()):
    """Fetch one commit (or a refspec) into a submodule's repository, from
    upstream or a clone here."""
    if not local:
        print("submodules: fetching %s into %s from %s" % (commit[:10], repo, url), file=sys.stderr, flush=True)
    fetch = ["git", *(["-c", "protocol.file.allow=always"] if local else []), *options, "fetch", *only, "--no-tags", "--", url, commit]
    # a URL from the PR's own .gitmodules may use only what git allows a submodule
    done = subprocess.run(fetch, cwd=repo, capture_output=True, text=True, errors="replace",
                          env=dict(os.environ, LC_ALL="C", GIT_PROTOCOL_FROM_USER="0"),
                          timeout=remaining(deadline, fetch))
    if not local:
        sys.stderr.write(done.stdout + done.stderr)
    return done


def refused(done, commit):
    """Whether upstream itself refused the commit (v2, else v0); anything
    else is a failure."""
    return re.search(r"^(fatal: remote error: upload-pack: not our ref|"
                     r"error: Server does not allow request for unadvertised object) %s$" % commit, done.stderr, re.M)


def init_submodules(worktree, reference=None, others=()):
    if not (Path(worktree) / ".gitmodules").exists():
        return
    deadline = time.monotonic() + 600
    # Worktrees share the reference clone's config. A reviewer once pointed
    # every submodule URL at its own worktree; when that worktree went, every
    # later attempt failed here. Put the URLs back from .gitmodules first.
    subprocess.run(["git", "submodule", "sync", "--quiet"], cwd=worktree, check=True,
                   timeout=min(60, remaining(deadline, ["git"])))
    # Clone them from the local reference, not GitHub: eight passes cloning
    # ChibiOS from the network at once ran past the time limit.
    command = [
        "git",
        *local_submodules(reference, others, deadline),
        "-c",
        "protocol.file.allow=always",
        "-c",
        "submodule.alternateLocation=superproject",
        "-c",
        "submodule.alternateErrorStrategy=info",
        "submodule",
        "update",
        "--init",
        "--jobs",
        "8",
        "--recursive",
    ]
    fetched = set()
    while subprocess.run(command, cwd=worktree, timeout=remaining(deadline, command)).returncode:
        # A commit no local copy has yet (a branch pushed since the last
        # fetch): fetch just that from upstream, then update locally again.
        missing = [m for m in missing_commits(worktree, "HEAD", deadline) if m not in fetched]
        if not missing:
            raise subprocess.CalledProcessError(1, command)
        unpublished, failure = [], None
        for module, commit in missing:
            try:
                lookup = ["git", "config", "--get", "remote.origin.url"]
                url = subprocess.run(lookup, cwd=module, check=True, capture_output=True, text=True,
                                     timeout=min(20, remaining(deadline, lookup))).stdout.strip()
                url = upstream(url)
                done = fetch_commit(module, commit, url, deadline)
                if done.returncode:
                    if not refused(done, commit):
                        raise subprocess.CalledProcessError(done.returncode, done.args)
                    unpublished.append((os.path.relpath(module, worktree), commit, url))
                fetched.add((module, commit))
            except subprocess.SubprocessError as error:
                failure = error
        # what upstream refused is worth telling the author whatever else failed
        if unpublished:
            raise MissingSubmodules(unpublished)
        if failure:
            raise failure
        # a sibling cloned beside the failure may have HEAD at its commit
        # but nothing checked out; this is a fresh worktree, so force it
        if "--force" not in command:
            command.append("--force")


if __name__ == "__main__":
    main()
