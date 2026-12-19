---
name: localapreview
description: Predict the ArduPilot APReview AIReview verdict for a local branch or commit before pushing. Use when asked for localapreview, an AIReview pre-check, or a local replay of APReview with Codex and Claude.
---

# Local APReview

Use the driver in the linked APReview checkout. It needs the authenticated Codex and Claude CLIs, the user systemd manager, `~/bin/apm-worktree`, `/data/APM`, the ArduPilot build environment and writable `/data/review`. A normal prediction runs without blu6. It can build and execute code as the local user. Use it for trusted branches.

## Pin the proposed change

Review committed changes from the merge base. Check the current branch, uncommitted changes, intended target and PR context first. Mention excluded edits. Never commit or switch the caller's branch. Use the current ArduPilot worktree for HEAD. For a named branch outside an ArduPilot worktree, pass its name in /data/APM.

Use the PR's actual target when known, otherwise origin/master. Refresh a stale target before the run when online, or disclose the local target SHA. If the branch updates an existing PR, include its number for the title, discussion, CI and previous findings. An unpublished head gets unknown CI. No PR is needed.

## Run

From the ArduPilot worktree, invoke the script by its absolute path. A typical command is

```sh
nice -n 19 python3 -B "${CODEX_HOME:-$HOME/.codex}/skills/localapreview/scripts/review.py" --head HEAD --base origin/master
```

Omit --base with --pr NUMBER to use the GitHub target. --pr supplies context only. Always pin the code locally. Use --title for a proposed PR title. Without one, an unpublished branch uses its first commit subject. Run with the normal host permissions needed by the worktree helper, CLI runtimes and private SITL namespaces. Do not disable the reviewers' own permission controls.

Run one review at a time. The driver serializes runs and gives each pass a fresh detached worktree with pinned submodules. Codex and Claude first review independently. Codex then validates Claude's findings and Claude reconciles all three results. Each reviewer and its tests run at nice 19 with a 180% CPU quota, two build jobs and a 10 GiB memory limit. Codex can run offline tests. Claude can also exercise SITL in a private network namespace.

Allow time for builds and tests. Monitor `evidence/`, `buildlogs/`, `stdout.log` and `stderr.log` under each pass in the printed run directory. Interrupt the driver to cancel. If interrupted, check that `localapreview.service` has stopped before restarting. Keep the review local. Do not label, publish, post, update a board or change remote refs.

## Report

Use `report.json` only after successful reconciliation. Lead with the reconciled verdict (REQUEST CHANGES, COMMENT or ACCEPT), pinned head and target. Summarise retained findings by severity with locations, evidence and useful fixes. If the reviewers disagreed or a minor issue alone decided COMMENT, explain why the verdict could vary. Keep any observations the reviewers judged non-actionable separate from retained findings.

Distinguish actual tests and results from unverified claims. Include material gaps from all passes, unavailable PR context, any moved head and the report path. If the run fails, diagnose the failed pass and report that no complete prediction exists until it succeeds. A result file left by a failed CLI does not count.

For a blind replay, --snapshot FILE accepts JSON with APReview's frozen inputs, fresh (the reconciliation_snapshot) and optional providers mapping each tool to [model, effort]. Use only pre-review data. Keep the original verdict and findings outside the run until the local result is complete. Compare by exact head, verdict and underlying issues. A small sample cannot establish a general match rate.
