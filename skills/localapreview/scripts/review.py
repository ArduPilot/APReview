#!/usr/bin/env python3
"""Run APReview's four passes against pinned local ArduPilot commits."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "runner/bin"))
import review_discovery as discovery  # noqa: E402
import review_inference  # noqa: E402
import review_presentation  # noqa: E402
import review_schema as schema  # noqa: E402
from review_github import GitHub  # noqa: E402

REPO = "ardupilot/ardupilot"
SUPER = Path("/data/APM")
SUPERVISOR = discovery.module("review-supervisor")
DEFAULTS = {"claude": ["claude-opus-5-5", "high"], "codex": ["gpt-6.3-astra", "high"]}


def save(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


git = discovery.git


def resolve(repo, ref):
    return git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")


class Context(GitHub):
    """Exclude this head's published review and any responses to it."""

    def __init__(self, head):
        super().__init__(writes=False)
        self.head = head

    def thread(self, *args, **kwargs):
        entries = super().thread(*args, **kwargs)
        markers = [c for c in entries if c["login"] == "AP-Review" and
                   discovery.same_head(discovery.POST.told_head(c["body"]), self.head)]
        if not markers:
            return entries
        cutoff = min(c["at"] for c in markers)
        return [c for c in entries if c["at"] and c["at"] < cutoff]


class LocalDiscovery(discovery.Discovery):
    def snapshot_diff(self, candidate, old=None):
        # Fetch PR metadata through the normal discovery path, but review local code.
        pass


def local_inputs(args):
    common = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    try:
        here = git(".", *common) == git(SUPER, *common)
    except OSError:
        here = False
    if not here and args.head in (None, "HEAD"):
        raise ValueError("run from an ArduPilot worktree or specify --head BRANCH in /data/APM")
    repo = "." if here else SUPER
    head = resolve(repo, args.head or "HEAD")
    gh = Context(head)
    source = LocalDiscovery(gh, {"comment_accounts": ["AP-Review"]})
    if args.pr:
        inputs = source.candidate(f"pr:{REPO}#{args.pr}", "pr", manifests={})
        inputs.pop("configuration")
        inputs["unpublished"] = inputs["head"] != head
        if "AIReview" not in inputs["labels"]:
            inputs["labels"].append("AIReview")
    else:
        rules = source.repos[REPO]
        inputs = dict(repository=REPO, number=0, pr="local", node_id="local-" + head, thread=[],
                      author=git(SUPER, "show", "-s", "--format=%an", head), labels=["AIReview"],
                      draft=False, open=True, unpublished=True, previous_comment=None,
                      rules=discovery.RULES[rules["house_rules"]] + "\n" + rules.get("notes", ""))
    if args.base or not args.pr:
        inputs["base"] = resolve(repo, args.base or "origin/master")
    elif not discovery.has_commit(SUPER, inputs["base"]):
        git(SUPER, "fetch", "--no-tags", "--no-write-fetch-head", "origin", inputs["base"])
    merge_base = git(SUPER, "merge-base", inputs["base"], head)
    default_title = git(SUPER, "log", "--reverse", "--format=%s", merge_base + ".." + head)
    inputs.update(head=head, merge_base=merge_base, mode="AIReview",
                  title=args.title or inputs.get("title") or default_title.partition("\n")[0],
                  diff=git(SUPER, "diff", "--no-ext-diff", merge_base, head))
    if inputs["unpublished"]:
        inputs["ci"] = dict(head=head, state="unknown")

    def fresh():
        title, thread = inputs["title"], inputs["thread"]
        if args.pr:
            live = gh.request(f"repos/{REPO}/pulls/{args.pr}")
            title = args.title or live["title"]
            thread = gh.thread(REPO, args.pr)
        return dict(title=title, head=resolve(repo, args.head or "HEAD"), thread=thread)

    return inputs, fresh


def check_snapshot(inputs, fresh):
    if inputs["repository"] != REPO:
        raise ValueError("expected ArduPilot/ardupilot")
    for key in ("base", "head", "merge_base"):
        sha = inputs[key]
        if not re.fullmatch("[0-9a-f]{40}", sha) or resolve(SUPER, sha) != sha:
            raise ValueError(f"invalid or unavailable {key} {sha}")
    if git(SUPER, "merge-base", inputs["base"], inputs["head"]) != inputs["merge_base"]:
        raise ValueError("merge base mismatch")
    diff = git(SUPER, "diff", "--no-ext-diff", inputs["merge_base"], inputs["head"])
    # Object counts affect Git's default abbreviation length on the two hosts.
    def content(patch):
        return re.sub(r"^index [0-9a-f]+\.\.[0-9a-f]+", "index", patch, flags=re.M)
    if not diff:
        raise ValueError("no committed changes from the merge base")
    if content(inputs["diff"]) != content(diff):
        raise ValueError("snapshot does not match local commits")
    if discovery.same_head((inputs.get("previous_comment") or {}).get("told_head"), inputs["head"]):
        raise ValueError("previous review is for this head")
    for entry in inputs["thread"] + fresh["thread"]:
        if entry["login"] == "AP-Review" and discovery.same_head(
                discovery.POST.told_head(entry["body"]), inputs["head"]):
            raise ValueError("snapshot contains APReview's verdict for this head")


def configuration(models, presentation):
    providers = {}
    for tool in ("claude", "codex"):
        model, effort = models[tool]
        home = os.environ.get("CLAUDE_CONFIG_DIR" if tool == "claude" else "CODEX_HOME",
                              str(Path.home() / ("." + tool)))
        providers[tool] = dict(account="local", home=home, model=model, effort=effort,
                               permission_mode="auto" if tool == "claude" else "workspace-write")
    return dict(providers=providers, reference_clones={REPO: str(SUPER)}, heavy_size=1,
                presentation=presentation, prompts=review_presentation.prompts(presentation["prompts"]))


def run_limited(cmd, path, env, timeout):
    # A forked test can outlive the CLI or start a new session. Keep the whole
    # tree in one transient service, including on timeout and interruption.
    cpus = " ".join(map(str, sorted(os.sched_getaffinity(0))[:2]))
    # A fixed service name prevents overlap even if the driver was killed
    # before it could stop a reviewer and its lock was released.
    unit = "localapreview.service"
    command = ["systemd-run", "--user", "--pipe", "--wait", "--collect", "--same-dir",
               "--unit", unit, "--expand-environment=no", "--service-type=exec",
               "-p", "Nice=19", "-p", "CPUAffinity=" + cpus, "-p", "CPUQuota=180%",
               "-p", "TasksMax=192", "-p", "MemoryMax=10G", "-p", "MemorySwapMax=0",
               "-p", "TimeoutStopSec=10", "-p", f"RuntimeMaxSec={timeout}"]
    for key in env:
        command.extend(["--setenv", key])
    command.extend(["nice", "-n", "19", *cmd])
    with (path / "stdout.log").open("w") as out, (path / "stderr.log").open("w") as err:
        try:
            return subprocess.run(command, cwd=path / "wt", env=dict(os.environ, **env),
                                  stdin=subprocess.DEVNULL, stdout=out, stderr=err).returncode
        except BaseException:
            subprocess.run(["systemctl", "--user", "stop", unit], timeout=20)
            raise


def checked_result(path, job):
    result = schema.read_result(path / schema.FILES[job["kind"]], job)
    for relative in schema.evidence_paths(result):
        artifact = (path / relative).resolve()
        if not artifact.is_relative_to(path) or not artifact.is_file() or artifact.is_relative_to(path / "wt"):
            raise ValueError(f"missing or temporary evidence {artifact}")
    return result


def run_agent(directory, path, job, config, timeout):
    kind = job["kind"]
    provider = job["provider"]
    spec = config["providers"][provider]
    path.mkdir()
    wt = path / "wt"
    print(kind, spec["model"], spec["effort"], path, flush=True)
    data = directory / "data"
    data.mkdir(exist_ok=True)
    try:
        checkout(wt, job["head"])
        job["env"] = dict(REVIEW_JOB_DIR=str(path), REVIEW_ROOT=str(directory),
                          JOBS="2", MAKEFLAGS="-j2", CMAKE_BUILD_PARALLEL_LEVEL="2", OMP_NUM_THREADS="1",
                          CCACHE_DIR=str(Path.home() / ".ccache"), PYTHONDONTWRITEBYTECODE="1")
        review_inference.configure_attempt(SimpleNamespace(root=data), path, job, config)
        cmd = job.pop("cli_command")
        job.pop("command")
        if provider == "claude":
            cmd.extend(["--safe-mode", "--no-session-persistence", "--strict-mcp-config",
                        "--disallowedTools", "Bash(git push:*)", "Bash(gh:*)", "Agent",
                        "WebFetch", "WebSearch"])
        else:
            cmd[2:2] = ["--ephemeral", "--ignore-user-config", "--no-subagents"]
            cmd[-1:-1] = ["--add-dir", str(data), "--add-dir", str(directory / "cache"),
                          "--add-dir", job["env"]["CCACHE_DIR"]]
        (path / "evidence").mkdir(exist_ok=True)
        if review_inference.verify_inputs(path, config["presentation"]["renderer"]) is False:
            raise ValueError("rendered inputs do not match manifest")
        save(path / "job.json", job)
        rc = run_limited(cmd, path, job["env"], timeout)
        if rc:
            raise RuntimeError(f"{kind} exited {rc}, see logs in {path}")
        result = checked_result(path, job)
        print(kind, result.get("verdict", ""), result["status"], flush=True)
        return result
    finally:
        if (wt / ".git").is_file():
            cleanup(wt)


def review(directory, inputs, fresh, models, timeout):
    # A second invocation must wait too, even from another terminal or worktree.
    lockdir = directory.parent / f".localapreview-{os.getuid()}"
    lockdir.mkdir(mode=0o700, exist_ok=True)
    if lockdir.is_symlink() or lockdir.stat().st_uid != os.getuid() or lockdir.stat().st_mode & 0o077:
        raise ValueError(f"expected a private lock directory at {lockdir}")
    with (lockdir / "review.lock").open("a") as lock:
        print("Waiting for the local review slot", flush=True)
        fcntl.flock(lock, fcntl.LOCK_EX)
        return passes(directory, inputs, fresh, models, timeout)


def passes(directory, inputs, fresh, models, timeout):
    previous = [x["id"] for x in (inputs.get("previous_comment") or {}).get("findings", [])]

    presentation = review_presentation.normalise(inputs.get("presentation"))
    config = configuration(models, presentation)
    note = ("\nLocal prediction. Work only on the pinned code and supplied inputs. "
            "Do not access GitHub or look up published results. Never change source or git state. "
            "Use review-heavy.sh for builds. Only Claude may run SITL, with review-heavy.sh --netns. "
            "Run one command at a time. Limit builds and tests to two jobs, including waf (-j2). "
            "Do not change priority or CPU affinity. Do not retry a failing build more than once. "
            "Do not read sibling review directories except evidence named in result_sources. "
            "Use the supplied worktree for builds, scratch for probes, evidence/ for retained logs. "
            "Keep any unexercised checks explicit in gaps.\n")
    if not inputs["number"] or inputs.get("unpublished"):
        note += "For unpublished code cite file:line instead of linking an unpublished diff.\n"
    for kind in config["prompts"]:
        config["prompts"][kind] += note

    def run(kind, **extra):
        names = list(extra.get("results", {})) or (["primary"] if kind == "validation" else [])
        if names:
            extra["result_sources"] = {name: str(directory / name) for name in names}
        provider = "claude" if kind in ("primary", "reconciliation") else "codex"
        job = dict(inputs, schema=1, run=directory.name, job=inputs["pr"] + ":" + kind,
                   kind=kind, provider=provider, generation=1, attempt=uuid.uuid4().hex,
                   previous_ids=previous, **extra)
        limit = timeout or int(SUPERVISOR.scaled_wall(SUPERVISOR.WALL[kind], inputs["diff"]))
        path = directory / kind
        # Like the supervisor, give invalid or incomplete results one fresh attempt.
        for attempt in range(2):
            try:
                result = run_agent(directory, path, job, config, limit)
                if result["status"] == "complete" or attempt:
                    return result
                print(kind, "incomplete", flush=True)
            except (ValueError, FileNotFoundError) as error:
                if attempt or not (path / "stdout.log").exists():
                    raise
                print(kind, error, flush=True)
            path.rename(directory / (kind + "-first"))
            job["attempt"] = uuid.uuid4().hex

    cold = run("cold")
    primary = run("primary")
    validation = run("validation", primary_result=primary,
                     primary_ids=[x["id"] for x in primary["findings"]])
    results = dict(primary=primary, cold=cold, validation=validation)
    ids = [x["id"] for r in results.values() for x in r.get("findings", r.get("new", []))]
    final = run("reconciliation", results=results, finding_ids=ids + previous, fresh_snapshot=fresh())
    if final["status"] != "complete":
        raise RuntimeError("incomplete reconciliation, no prediction")
    results["reconciliation"] = final
    return results


def checkout(wt, sha):
    subprocess.run([str(Path.home() / "bin/apm-worktree"), "--detach", str(wt), sha],
                   env=dict(os.environ, APM_SUPER=str(SUPER)), check=True)
    if resolve(wt, "HEAD") != sha or any(line[0] != " " for line in
            git(wt, "submodule", "status", "--recursive").splitlines()):
        raise ValueError("worktree does not match pinned commits")


def clear_temporary_config(common, gitdir, child):
    """Undo only a submodule update's write for this disposable checkout.

    Git can put a path relative to the linked gitdir in the common config.
    apm-worktree has already given each checkout its own config.worktree.
    """
    if not (common / "config.worktree").is_file():
        return
    expected = os.path.relpath(child, gitdir)
    status = subprocess.run(["git", "config", "--file", common / "config", "--fixed-value",
                             "--unset-all", "core.worktree", expected])
    if status.returncode not in (0, 5):  # 5 means no matching value
        status.check_returncode()


def cleanup(wt):
    # Remove only worktrees created here, children first. Never prune unrelated worktrees.
    paths = git(wt, "submodule", "foreach", "--quiet", "--recursive", 'pwd -P').splitlines()
    for child in reversed(paths):
        rel = Path(child).relative_to(wt)
        common = Path(git(SUPER / rel, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        gitdir = Path(git(child, "rev-parse", "--absolute-git-dir"))
        if gitdir.parent != common / "worktrees":
            raise ValueError(f"not a shared worktree of {SUPER / rel}: {child}")
        clear_temporary_config(common, gitdir, child)
        git(SUPER / rel, "worktree", "remove", "--force", child)
    git(SUPER, "worktree", "remove", "--force", str(wt))


def discard_scratch(directory, results):
    """Retain the logs and cited evidence, drop temporary copies of build trees."""
    for kind, result in results.items():
        scratch = directory / kind / "scratch"
        if any((scratch.parent / ref).resolve().is_relative_to(scratch)
               for ref in schema.evidence_paths(result)):
            continue
        if scratch.is_dir() and not scratch.is_symlink():
            shutil.rmtree(scratch)


def main():
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    os.setpriority(os.PRIO_PROCESS, 0, 19)
    os.sched_setaffinity(0, sorted(os.sched_getaffinity(0))[:2])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, help="frozen pre-review inputs and fresh snapshot")
    parser.add_argument("--head", help="local branch or commit, defaults to HEAD")
    parser.add_argument("--base", help="target ref, defaults to origin/master or PR base")
    parser.add_argument("--pr", type=int, help="use this PR's context for the local head")
    parser.add_argument("--title")
    parser.add_argument("--timeout", type=int, help="override APReview's per-pass timeouts in seconds")
    args = parser.parse_args()
    if args.timeout is not None and args.timeout <= 0:
        parser.error("timeout must be positive")
    if args.pr is not None and args.pr <= 0:
        parser.error("PR number must be positive")
    if args.snapshot:
        if args.head or args.base or args.pr or args.title:
            parser.error("a snapshot fixes all PR facts")
        case = json.loads(args.snapshot.read_text())
        inputs = case["inputs"]
        inputs.pop("configuration", None)
        models = case.get("providers", DEFAULTS)

        def fresh():
            return case["fresh"]
    else:
        inputs, fresh = local_inputs(args)
        models = DEFAULTS
    check_snapshot(inputs, fresh() if args.snapshot else {"thread": []})
    inputs.update(post=False, destinations=[])
    directory = Path(tempfile.mkdtemp(prefix="localapreview-", dir="/data/review"))
    print(directory, inputs["title"], inputs["head"], flush=True)
    save(directory / "run.json", dict(models=models, apreview=resolve(ROOT, "HEAD"),
                                     head=inputs["head"], base=inputs["base"]))
    results = review(directory, inputs, fresh, models, args.timeout)
    final = results["reconciliation"]
    report = dict(title=inputs["title"], pr=inputs["pr"], ci=inputs["ci"],
                  head=inputs["head"], base=inputs["base"], merge_base=inputs["merge_base"],
                  models=models, results=results, verdict=final["verdict"])
    save(directory / "report.json", report)
    print(final["verdict"], final["summary"], final["comment_md"], sep="\n")
    print("Report", directory / "report.json")
    discard_scratch(directory, results)


if __name__ == "__main__":
    main()
