#!/usr/bin/env python3
"""Shadow passes: a finished cold pass run again on a candidate model, for
comparison only. Nothing here feeds a review; results stay under
REVIEW_DATA/shadow, which nothing else reads.

  review-shadow.py run       one pass on the newest cold attempt not yet shadowed
  review-shadow.py run DIR   one pass on the cold attempt in DIR, whatever its age
  review-shadow.py report    how the shadow passes compared with Codex and the final review

Settings (local.conf): REVIEW_SHADOW_MODEL (gemini-4-neon-high), REVIEW_SHADOW_TIMEOUT
seconds (3600), REVIEW_SHADOW_HOURS look-back (6), REVIEW_SHADOW_KEEP_DAYS (14).
"""
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

import review_inference
from review_lock import acquire
import review_schema
from review_store import Store, atomic

DATA = Path(os.environ.get("REVIEW_DATA", os.path.expanduser("~/review/data")))
SHADOW = DATA / "shadow"
LEDGER = SHADOW / "ledger.jsonl"
PAUSE = SHADOW / "paused.json"
MODEL = os.environ.get("REVIEW_SHADOW_MODEL", "gemini-4-neon-high")
TIMEOUT = float(os.environ.get("REVIEW_SHADOW_TIMEOUT", "3600"))
HOURS = float(os.environ.get("REVIEW_SHADOW_HOURS", "6"))
KEEP_DAYS = float(os.environ.get("REVIEW_SHADOW_KEEP_DAYS", "14"))
# its reviews run on personal accounts and may concern unpublished security fixes
EXCLUDED = {"rsyncproject/rsync"}


def load(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def ledger():
    try:
        return [json.loads(line) for line in LEDGER.read_text().splitlines() if line.strip()]
    except OSError:
        return []


def record(entry):
    with open(LEDGER, "a") as stream:
        stream.write(json.dumps(entry, sort_keys=True) + "\n")


def eligible(attempt, job):
    """A finished, valid cold attempt of a public repository."""
    if not job or job.get("kind") != "cold" or job.get("mode") == "rsync" \
            or job.get("repository", "").lower() in EXCLUDED:
        return False
    if (load(attempt / "status.json") or {}).get("state") != "terminal" or not job.get("reference_clone"):
        return False
    try:
        cold = review_schema.read_result(attempt / "cold.json", job)
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return not review_schema.submodules_missing(cold)


def candidates():
    """Eligible cold attempts of the last HOURS not yet shadowed, newest first."""
    cutoff = time.time() - HOURS * 3600
    seen = {(e["pr"], e["head"]) for e in ledger()}
    found = []
    for job_path in DATA.glob("runs/*/attempts/*/job.json"):
        try:
            if job_path.stat().st_mtime < cutoff:
                continue
        except OSError:
            continue
        job = load(job_path)
        if job and (job["pr"], job["head"]) not in seen and eligible(job_path.parent, job):
            found.append((job_path.stat().st_mtime, job_path.parent, job))
    return [(a, j) for _, a, j in sorted(found, key=lambda f: f[0], reverse=True)]


def summary(result):
    if not result:
        return None
    # a final result settles the passes' findings; the kept ones are its own
    findings = result.get("findings") or [o for o in result.get("outcomes", [])
                                            if o.get("disposition") in ("retained", "adjusted")]
    return dict(verdict=result.get("verdict"), findings=len(findings),
                severities=[str(f.get("severity", ""))[:40] for f in findings], status=result.get("status"))


def final_of(attempt, job):
    """The reconciliation that settled this cold pass, from the same run."""
    for other in attempt.parent.glob("*/job.json"):
        peer = load(other) or {}
        if peer.get("kind") == "reconciliation" and peer.get("pr") == job["pr"] and peer.get("head") == job["head"]:
            final = load(other.parent / "final.json")
            if final:
                return final
    return None


def jail(path, job):
    """bwrap around the pass. agy's own --sandbox lets commands write $HOME and
    read every login, so home is empty here but for what a pass needs; the
    model's API calls need the network, so commands keep it too."""
    home = Path.home()
    gitdir = Path(job["worktree"]) / ".git"
    command = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
               "--tmpfs", str(home), "--unshare-ipc", "--die-with-parent"]
    for source in (home / "APReview", home / ".local" / "bin", home / ".npm-global", home / "venv-ardupilot",
                   home / "review" / "etc" / "gitconfig", DATA / "references"):
        command += ["--ro-bind-try", str(source), str(source)]
    command += ["--symlink", str(home / "APReview" / "runner" / "bin"), str(home / "review" / "bin")]
    # the worktree's git directory lives in its reference clone
    worktree_git = gitdir.read_text().split("gitdir:", 1)[1].strip() if gitdir.is_file() else None
    for source in (path, home / ".gemini", home / "review" / "cache", home / "review" / "ccache", DATA / "locks",
                   worktree_git):
        if source:
            command += ["--bind-try", str(source), str(source)]
    return command + ["--chdir", job["worktree"], "--"]


def relocated(job, original, path):
    """The job with every path moved to the shadow's own directory. The
    original may have run in a borrowed checkout: that is not ours to use."""
    job = dict(job)
    borrowed = job["worktree"] if job.pop("checkout", None) else None
    text = json.dumps(job)
    if borrowed:
        text = text.replace(borrowed, str(path / "wt"))
    return dict(json.loads(text.replace(original, str(path))), worktree=str(path / "wt"))


def shadow(attempt, job):
    name = "%s-%s" % (job["pr"].split(":", 1)[1].replace("/", "_").replace("#", "_"), attempt.name[:12])
    path = SHADOW / name
    shutil.rmtree(path, ignore_errors=True)
    for sub in ("scratch", "buildlogs", "evidence"):
        (path / sub).mkdir(parents=True)
    original = str(attempt)
    job = relocated(job, original, path)
    atomic(path / "job.json", job)
    store = Store(DATA)
    entry = dict(pr=job["pr"], head=job["head"], attempt=original, shadow=str(path), model=MODEL,
                 started=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    try:
        # a worktree as the pipeline makes one, submodules included
        lock = acquire(store.locks, "refresh", time.monotonic() + 300, shared=True)
        if lock is None:
            raise TimeoutError("worktree refresh region busy")
        with lock:
            subprocess.run(["git", "-C", job["reference_clone"], "worktree", "add", "--detach", job["worktree"],
                            job["head"]], check=True, capture_output=True, timeout=600, pass_fds=(lock.fd,))
        others = (job.get("configuration") or {}).get("reference_clones", {}).values()
        review_inference.init_submodules(job["worktree"], job["reference_clone"], others)
        prompt = job["cli_command"][-1]
        if job.get("provider") == "codex":
            prompt = prompt.replace("You run inside the Codex sandbox", "You run inside a sandbox")
        # the job's own environment only: no GitHub token reaches the model
        env = dict(job["env"], REVIEW_JOB_DIR=str(path))
        (path / "prompt.txt").write_text(prompt)
        agy = shutil.which("agy", path=env["PATH"]) or "agy"
        command = jail(path, job) + ["nice", "-n", "10", agy, "--model", MODEL, "--dangerously-skip-permissions",
                                     "--add-dir", str(path), "--print-timeout", "%dm" % (TIMEOUT // 60 + 5),
                                     "--output-format", "stream-json", "-p", prompt]
        start = time.monotonic()
        with open(path / "payload.log", "w") as log:
            child = subprocess.Popen(command, cwd=job["worktree"], env=env, stdin=subprocess.DEVNULL,
                                     stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                entry["exit"] = child.wait(timeout=TIMEOUT)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()
                entry["exit"] = "timeout"
        entry["seconds"] = round(time.monotonic() - start)
        try:
            entry["usage"] = json.loads((path / "payload.log").read_text().strip().splitlines()[-1])["result"]["usage"]
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            pass
        entry["paused_until"] = quota_reset(path / "payload.log")
        try:
            entry["shadow_result"] = summary(review_schema.read_result(path / "cold.json", job))
            entry["valid"] = True
        except (OSError, ValueError, KeyError, TypeError) as error:
            entry["valid"], entry["error"] = False, str(error)[:300]
    except (review_inference.MissingSubmodules, subprocess.SubprocessError, OSError) as error:
        entry["valid"], entry["error"] = False, "%s: %s" % (type(error).__name__, str(error)[:300])
    finally:
        review_inference.cleanup(store, job)
    entry["codex_result"] = summary(load(attempt / "cold.json"))
    if entry.get("paused_until"):
        # not a result: leave the attempt for a pass once the quota is back
        atomic(PAUSE, dict(until=entry["paused_until"], error=entry.get("error")))
    else:
        entry.pop("paused_until", None)
        record(entry)
    return entry


def quota_reset(log):
    """When an exhausted quota is due back, from agy's error, or None."""
    try:
        text = log.read_text(errors="replace")
    except OSError:
        return None
    if "RESOURCE_EXHAUSTED" not in text and "quota reached" not in text:
        return None
    match = re.search(r"Resets in (?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", text)
    if not match or not any(match.groups()):
        return time.time() + 3600
    h, m, s = (int(g or 0) for g in match.groups())
    return time.time() + h * 3600 + m * 60 + s


def prune():
    """Pass directories past KEEP_DAYS; the ledger stays."""
    cutoff = time.time() - KEEP_DAYS * 86400
    for path in SHADOW.iterdir():
        if path.is_dir() and path.stat().st_mtime < cutoff and not (path / "wt").exists():
            shutil.rmtree(path, ignore_errors=True)


def run(target=None):
    SHADOW.mkdir(exist_ok=True)
    with open(SHADOW / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("shadow: a pass is still running")
            return 0
        prune()
        until = (load(PAUSE) or {}).get("until", 0)
        if time.time() < until:
            print("shadow: %s quota exhausted until %s" % (MODEL, time.strftime("%Y-%m-%d %H:%M", time.localtime(until))))
            return 0
        if target:
            # a chosen attempt, whatever its age and even if shadowed before
            attempt = Path(target).resolve()
            job = load(attempt / "job.json")
            if not eligible(attempt, job):
                print("shadow: %s is not a finished, valid cold attempt of a public repository" % attempt)
                return 1
        else:
            found = candidates()
            if not found:
                print("shadow: no unshadowed cold attempt in the last %g hours" % HOURS)
                return 0
            attempt, job = found[0]
        print("shadow: %s at %s from %s on %s" % (job["pr"], job["head"][:10], attempt, MODEL), flush=True)
        entry = shadow(attempt, job)
        print("shadow: %s" % json.dumps({k: entry.get(k) for k in ("exit", "seconds", "valid", "error", "shadow_result")}))
    return 0


def report():
    rows = ledger()
    print("%-40s %-10s %6s %-5s %-17s %-17s %s" % ("PR", "head", "secs", "valid", "shadow", "codex cold", "final"))
    for e in rows:
        attempt = Path(e["attempt"])
        final = summary(final_of(attempt, load(attempt / "job.json") or e) if attempt.exists() else None)
        show = lambda s: "%s/%d" % ((s or {}).get("verdict") or "-", (s or {}).get("findings", 0)) if s else "-"
        print("%-40s %-10s %6s %-5s %-17s %-17s %s%s" % (
            e["pr"].split(":", 1)[1], e["head"][:10], e.get("seconds", "-"), "yes" if e.get("valid") else "NO",
            show(e.get("shadow_result")), show(e.get("codex_result")), show(final),
            ("  " + e["error"][:60]) if e.get("error") else ""))
    return 0


def main(argv):
    if argv[:1] == ["run"] and len(argv) <= 2:
        return run(*argv[1:])
    if argv == ["report"]:
        return report()
    print(__doc__.strip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
