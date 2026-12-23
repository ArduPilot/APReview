#!/usr/bin/env python3
"""run-reviewprs.sh's account selection and pre-flight, driven end to end.

The account preflight is extracted into a bounded fixture, with a throwaway home
and stub CLIs. The fixture contains no review-launch code. Deleting the runner's
account-selection block must still turn these tests red.
"""
import datetime
import fcntl
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest
import time
from test_runs_page import build_page

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")

SETTINGS = {"permissions": {"deny": ["Bash(git push)", "Bash(git push:*)"],
                            "defaultMode": "auto"}}


def stub(path, body):
    open(path, "w").write("#!/bin/bash\n" + body + "\n")
    os.chmod(path, 0o755)


class Guard(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        r = os.path.join(self.home, "review")
        for d in ("etc", "logs", "work", "data", "repositories"):
            os.makedirs(os.path.join(r, d), exist_ok=True)
        os.makedirs(os.path.join(r, "bin"))
        shutil.copy(os.path.join(BIN, "review-env.sh"), os.path.join(r, "bin"))
        # Routing is now an admission prerequisite. Install real helpers in the
        # isolated home, exactly as on the runner, without weakening guards.
        for name in os.listdir(BIN):
            if name.endswith(".py"):
                shutil.copy(os.path.join(BIN, name), os.path.join(r, "bin"))
        shutil.copy(os.path.join(BIN, "../../repos.json"), self.home)
        # The reference clones the configuration maps, as bare directories:
        # every listed repository, the main one with a .gitmodules naming one
        # ArduPilot-owned submodule, and that submodule's own clone.
        refs = os.path.join(r, "data", "references")
        for entry in json.load(open(os.path.join(self.home, "repos.json")))["repos"]:
            os.makedirs(os.path.join(refs, entry.get("clone_dir") or entry["repo"].split("/")[1]), exist_ok=True)
        with open(os.path.join(refs, "ardupilot", ".gitmodules"), "w") as f:
            f.write('[submodule "modules/mavlink"]\n\tpath = modules/mavlink\n'
                    '\turl = https://github.com/ArduPilot/mavlink\n')
        os.makedirs(os.path.join(refs, "mavlink"))

        # Whole-script refusals run the EXIT trap. None of its helpers may
        # inspect processes, spend quota or publish from the developer's box.
        for name in ("reap-orphans.sh", "claude-usage-probe.sh", "publish-runs-page.sh"):
            stub(os.path.join(r, "bin", name), 'exit 0')
        # the quota selector, where the runner looks for it. No policy file is
        # written here, so by default these tests see the behaviour of a box
        # that has not configured one: the role links decide.
        for name in ("accounts.py", "quota.py"):
            shutil.copy(os.path.join(BIN, name), os.path.join(r, "bin"))
        # The account pre-flight is extracted and run on its own, so these tests
        # stay fast and start nothing. The cost is that everything AFTER the
        # marker - the permission and gh pre-flights, the quota probe, the
        # launch - is not exercised here: a test for any of those must drive
        # run-reviewprs.sh itself, as the whole_run tests below do.
        source = open(os.path.join(BIN, "run-reviewprs.sh")).read()
        guard, marker, _ = source.partition("# Pre-flight: refuse to run")
        self.assertTrue(marker, "account preflight boundary missing")
        self.guard = os.path.join(self.home, "account-preflight.sh")
        stub(self.guard, guard + "\nexit 0")
        # a sibling of the review root, not inside it: the agent is handed
        # --add-dir "$REVIEW_ROOT" and reads other people's pull requests
        self.auth = r + ".auth"
        os.makedirs(self.auth, mode=0o700)

        # two Claude accounts and one Codex account, with credentials
        for name, email in (("claude-ardupilot", "admin@example.org"),
                            ("claude-personal", "someone@example.com")):
            d = os.path.join(self.auth, name)
            os.makedirs(d, mode=0o700)
            json.dump(SETTINGS, open(os.path.join(d, "settings.json"), "w"))
            json.dump({"claudeAiOauth": {"accessToken": "stub-token"}},
                      open(os.path.join(d, ".credentials.json"), "w"))
            json.dump({"oauthAccount": {"emailAddress": email}},
                      open(os.path.join(d, ".claude.json"), "w"))
            open(os.path.join(d, "ACCOUNT"), "w").write(email + "\n")
        cx = os.path.join(self.auth, "codex-personal")
        os.makedirs(cx, mode=0o700)
        json.dump({"tokens": {"access_token": "stub-access", "refresh_token": "stub-refresh",
                              "id_token": "e30.e30.c3R1Yg", "account_id": "11111111-1111-4111-8111-111111111111"}},
                  open(os.path.join(cx, "auth.json"), "w"))

        self.link("claude-default", "claude-ardupilot")
        self.link("claude-rsync", "claude-personal")
        self.link("codex-default", "codex-personal")
        self.link("codex-rsync", "codex-personal")

        # stubs: report whichever account the selected directory records
        self.stubs = os.path.join(self.home, "stubs")
        os.makedirs(self.stubs)
        # STUB_CLI_EMAIL lets a test make the CLI disagree with the directory's
        # own record, which is the case worth stopping for: two local records
        # agreeing proves nothing about which subscription pays.
        stub(os.path.join(self.stubs, "claude"), '''
d="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
# what the CLI would actually read its credentials from, for the tests that
# care whether an inherited override survived to this point
env | grep -oE '^(ANTHROPIC|CLAUDE|OPENAI|CODEX)_[A-Z0-9_]+' > "$HOME/cli-env"
if [ "$1 $2" = "auth status" ]; then
    e="${STUB_CLI_EMAIL:-}"
    [ -n "$e" ] || e=$(python3 -c "
import json,sys
try: print(json.load(open('$d/.claude.json'))['oauthAccount']['emailAddress'])
except Exception: print('')" )
    # authenticated only with a token, the way the real CLI decides - not merely
    # a file that exists, and not any non-empty text
    tok=$(python3 -c "
import json,sys
try: d=json.load(open('$d/.credentials.json'))
except Exception: raise SystemExit
o=d.get('claudeAiOauth') or d
print(o.get('accessToken') or '')" 2>/dev/null)
    if [ -z "$tok" ]; then printf '{\"loggedIn\": false}\\n'; exit 0; fi
    # the real CLI reports how it authenticated, which provider, and the
    # directory it read - STUB_* lets a test make any of those wrong
    if [ -n "${STUB_NO_META:-}" ]; then
        # an older CLI: the fields are absent, not empty
        printf '{"loggedIn": true, "email": "%s"}\\n' "$e"; exit 0
    fi
    if [ -n "${STUB_PART_META:-}" ]; then
        printf '{"loggedIn": true, "email": "%s", "authMethod": "%s"}\\n' \
            "$e" "${STUB_METHOD:-claude.ai}"; exit 0
    fi
    printf '{"loggedIn": true, "email": "%s", "authMethod": "%s",
             "apiProvider": "%s", "configDirectory": "%s"}\\n' \
        "$e" "${STUB_METHOD:-claude.ai}" "${STUB_PROVIDER:-firstParty}" \
        "${STUB_CONFIG_DIR:-$d}"
else
    echo unexpected-launch > "$HOME/launched"
    echo "$@" > "$HOME/launch-args"
    # which files the agent was handed open, by inode: locks must not be among them
    for f in /proc/$$/fd/*; do stat -Lc %i "$f" 2>/dev/null; done > "$HOME/launch-fds"
    exit 97
fi''')
        stub(os.path.join(self.stubs, "gh"), 'exit 0')
        stub(os.path.join(self.stubs, "codex"), 'exit 0')

    def test_route_recheck_precedes_global_lock(self):
        # The first read is old-owned. A handoff lands between admission and
        # the lock check, so no legacy lock file or CLI may be opened.
        helper = os.path.join(self.home, "review/bin/review-route.py")
        original = open(helper).read()
        marker = os.path.join(self.home, "route-seen")
        with open(helper, "w") as f:
            f.write("import os,sys\n"
                    "p=" + repr(marker) + "\n"
                    "if os.path.exists(p): raise SystemExit(75)\n"
                    "open(p,'w').close()\n" + original.replace('#!/usr/bin/env python3', ''))
        out = self.whole_run("followup")
        self.assertEqual(out.returncode, 75)
        self.assertFalse(os.path.exists(os.path.join(self.home, "review/etc/reviewprs.lock")))

    def test_route_is_rechecked_after_legacy_lock_wait(self):
        self.settings(self.AUTH_DENY)
        lock_path = os.path.join(self.home, "review/etc/reviewprs.lock")
        with open(lock_path, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            child = subprocess.Popen([os.path.join(BIN, "run-reviewprs.sh"), "followup"],
                env={"HOME": self.home, "PATH": self.stubs + ":/usr/bin:/bin", "REVIEWPRS_LOCK_WAIT": "4"},
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.addCleanup(lambda: child.kill() if child.poll() is None else None)
            deadline = time.monotonic() + 3
            waiting = False
            while time.monotonic() < deadline:
                logs = os.listdir(os.path.join(self.home, "review/logs"))
                if any(n.startswith('reviewprs-') and 'waiting up to' in open(os.path.join(self.home, 'review/logs', n)).read() for n in logs):
                    waiting = True
                    break
                time.sleep(.02)
            self.assertTrue(waiting)
            json.dump({"schema": 1, "repositories": [], "labels": [], "modes": ["followup"]},
                      open(os.path.join(self.home, "review/etc/routing.json"), "w"))
            fcntl.flock(lock, fcntl.LOCK_UN)
        self.assertEqual(child.wait(timeout=8), 75)
        self.assertFalse(os.path.exists(os.path.join(self.home, "cli-env")))

    def new_routing(self):
        self.settings(self.AUTH_DENY)
        with open(os.path.join(self.auth, "codex-personal/config.toml"), "w") as f:
            f.write('model="test-codex-pin"\nmodel_reasoning_effort="xhigh"\nsandbox_mode="workspace-write"\n')
        json.dump({"schema": 1, "repositories": ["rsyncproject/rsync"], "labels": [], "modes": []},
                  open(os.path.join(self.home, "review/etc/routing.json"), "w"))

    def supervisor_stub(self):
        path = os.path.join(self.home, "review/bin/review-supervisor.py")
        with open(path, "w") as f:
            f.write("import json,os,pathlib,sys\n"
                    "p=pathlib.Path(os.environ['HOME'])\n"
                    "(p/'supervisor-args').write_text(json.dumps(sys.argv))\n"
                    "i=sys.argv.index('--config')+1 if '--config' in sys.argv else None\n"
                    "(p/'frozen.json').write_text(pathlib.Path(sys.argv[i]).read_text() if i else '{}')\n"
                    "from review_lock import try_lock\n"
                    "cfg=json.loads((p/'frozen.json').read_text())\n"
                    "for tool,v in cfg.get('providers',{}).items():\n"
                    " lock=try_lock(pathlib.Path(os.environ['REVIEW_DATA'])/'locks','account:'+tool+'/'+v['home'])\n"
                    " assert lock is not None, 'preflight lease leaked into supervisor'\n"
                    " lock.close()\n")

    def test_new_route_skips_global_lock_and_freezes_settings(self):
        self.new_routing()
        self.supervisor_stub()
        with open(os.path.join(self.home, "review/etc/reviewprs.lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            out = self.whole_run("rsync", REVIEW_PUBLIC_URL="https://example.test", REVIEW_PUBLISH="host:pages",
                                 RSYNC_AUTH="--password-file=/outside/password", REVIEW_COMMENT_ACCOUNTS="bot old")
        self.assertEqual(out.returncode, 0, self.run_log("rsync"))
        frozen = os.path.join(self.home, "frozen.json")
        self.assertTrue(os.path.exists(frozen), self.run_log("rsync"))
        cfg = json.load(open(frozen))
        self.assertEqual(cfg["providers"]["claude"]["home"], os.path.join(self.auth, "claude-personal"))
        self.assertEqual(cfg["providers"]["claude"]["permission_mode"], "auto")
        self.assertEqual(cfg["providers"]["claude"]["model"], "claude-opus-5-6")
        self.assertEqual(cfg["providers"]["codex"]["model"], "test-codex-pin")
        self.assertEqual(cfg["providers"]["codex"]["effort"], "xhigh")
        self.assertEqual(cfg["providers"]["codex"]["permission_mode"], "workspace-write")
        self.assertEqual(cfg["wall_timeouts"]["primary"], 5400)
        self.assertEqual(cfg["pool_size"], 8)
        self.assertEqual(cfg["admission"], 14400)
        self.assertEqual(cfg["providers"]["claude"]["granted_directories"], [os.path.join(self.home, "review")])
        self.assertEqual(cfg["comment_accounts"], ["bot", "old"])
        self.assertEqual(cfg["endpoints"]["review"]["publish"], "host:pages")
        self.assertEqual(cfg["endpoints"]["review"]["rsync_args"], ["--password-file=/outside/password"])
        self.assertIn("/data/references/rsync", cfg["reference_clones"]["rsyncproject/rsync"])
        self.assertIn("/data/references/mavlink", cfg["reference_clones"]["ardupilot/mavlink"])
        self.assertNotIn(os.path.join(self.home, "review/repositories/ardupilot/Tools/autotest"),
                         cfg["path"].split(os.pathsep))
        self.assertFalse(os.path.exists(os.path.join(self.home, "launched")))

    def test_new_manual_rsync_alias_uses_rsync_account(self):
        self.new_routing()
        self.supervisor_stub()
        out = self.whole_run("rsync#1", REVIEW_COMMENT_ACCOUNTS="bot")
        self.assertEqual(out.returncode, 0, out.stderr)
        path = os.path.join(self.home, "frozen.json")
        self.assertTrue(os.path.exists(path))
        self.assertEqual(json.load(open(path))["providers"]["claude"]["home"],
                         os.path.join(self.auth, "claude-personal"))

    def test_new_quota_exhaustion_still_starts_supervisor(self):
        self.new_routing()
        self.supervisor_stub()
        stub(os.path.join(self.home, "review/bin/claude-usage-probe.sh"), 'echo exhausted; exit 2')
        out = self.whole_run("rsync", REVIEW_COMMENT_ACCOUNTS="bot")
        self.assertEqual(out.returncode, 0, self.run_log("rsync"))
        frozen = os.path.join(self.home, "frozen.json")
        self.assertTrue(os.path.exists(frozen), self.run_log("rsync"))
        self.assertTrue(json.load(open(frozen))["quota"]["paused"])

    def test_new_policy_exhaustion_still_starts_supervisor(self):
        self.new_routing()
        self.supervisor_stub()
        json.dump({}, open(os.path.join(self.auth, "policy.json"), "w"))
        stub(os.path.join(self.home, "review/bin/accounts.py"), 'exit 3')
        out = self.whole_run("rsync", REVIEW_COMMENT_ACCOUNTS="bot")
        frozen = os.path.join(self.home, "frozen.json")
        self.assertEqual(out.returncode, 0, self.run_log("rsync"))
        self.assertTrue(os.path.exists(frozen), self.run_log("rsync"))
        self.assertTrue(json.load(open(frozen))["quota"]["paused"])

    def test_routing_refuses_wrong_path_before_lock_or_accounts(self):
        self.new_routing()
        out = self.whole_run("https://github.com/RsyncProject/rsync/pull/1", REVIEW_EXPECT_PATH="old")
        self.assertEqual(out.returncode, 75)
        self.assertFalse(os.path.exists(os.path.join(self.home, "review/etc/reviewprs.lock")))
        self.assertFalse(os.path.exists(os.path.join(self.home, "cli-env")))

    def test_new_dry_run_never_creates_run(self):
        self.new_routing()
        out = self.whole_run("rsync", "--dry-run", REVIEW_COMMENT_ACCOUNTS="bot")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("supervisor configuration", out.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.home, "review/data/runs")))

    def test_new_route_refuses_without_a_reference_clone_for_a_swept_submodule(self):
        self.new_routing()
        self.supervisor_stub()
        os.rmdir(os.path.join(self.home, "review/data/references/mavlink"))
        out = self.whole_run("rsync", REVIEW_COMMENT_ACCOUNTS="bot")
        self.assertEqual(out.returncode, 1, self.run_log("rsync"))
        self.assertFalse(os.path.exists(os.path.join(self.home, "supervisor-args")))
        self.assertIn("no reference clone", self.run_log("rsync"))
        self.assertIn("ardupilot/mavlink", self.run_log("rsync"))

    def test_new_codex_model_must_be_pinned(self):
        self.new_routing()
        self.supervisor_stub()
        os.remove(os.path.join(self.auth, "codex-personal/config.toml"))
        out = self.whole_run("rsync", REVIEW_COMMENT_ACCOUNTS="bot")
        self.assertEqual(out.returncode, 1, self.run_log("rsync"))
        self.assertFalse(os.path.exists(os.path.join(self.home, "supervisor-args")))
        self.assertIn("pin model", self.run_log("rsync"))

    def link(self, name, target):
        p = os.path.join(self.auth, name)
        if os.path.islink(p):
            os.remove(p)
        os.symlink(target, p)

    def run_mode(self, mode, **env):
        # Built from nothing rather than inherited: BASH_ENV in an interactive
        # shell rewrote PATH and ran the real claude instead of the stub, so
        # these tests passed in CI and failed on a developer's machine.
        e = {"HOME": self.home,
             "PATH": self.stubs + ":/usr/bin:/bin",
             "SHELL": "/bin/bash",
             "LANG": "C.UTF-8"}
        e.update(env)
        return subprocess.run([self.guard, mode, "--dry-run"],
                              capture_output=True, text=True, env=e)

    # --- the whole script, not the extracted guard --------------------------
    def whole_run(self, mode, *args, **env):
        e = {"HOME": self.home, "PATH": self.stubs + ":/usr/bin:/bin",
             "SHELL": "/bin/bash", "LANG": "C.UTF-8"}
        e.update(env)
        return subprocess.run([os.path.join(BIN, "run-reviewprs.sh"), mode, *args],
                              capture_output=True, text=True, env=e)

    def settings(self, deny):
        for name in ("claude-ardupilot", "claude-personal"):
            p = os.path.join(self.auth, name, "settings.json")
            json.dump({"permissions": {"deny": deny, "defaultMode": "auto"}},
                      open(p, "w"))

    @property
    def AUTH_DENY(self):
        return ["Bash(git push)", "Bash(git push:*)", "Read(/%s/**)" % self.auth]

    # --- the quota policy ----------------------------------------------------
    def policy(self, roles, **kw):
        kw["roles"] = roles
        with open(os.path.join(self.auth, "policy.json"), "w") as f:
            json.dump(kw, f)

    def quota_reading(self, tool, name, free=60.0, **extra):
        """A recording as quota.py --record leaves one, fresh enough to be used.

        If the freshness rule broke, the selector would ask the account instead,
        and the stub CLIs here answer nothing usable - so these tests fail
        rather than quietly exercising a different path.
        """
        rec = {"at": datetime.datetime.now().astimezone().isoformat(),
               "tool": tool, "dir": os.path.join(self.auth, name),
               "account": name, "free_pct": free, "windows": []}
        rec.update(extra)
        with open(os.path.join(self.logs, "quota.jsonl"), "a") as f:
            f.write(json.dumps(rec) + "\n")

    @property
    def logs(self):
        return os.path.join(self.home, "review", "logs")

    def guard_live(self, mode, **env):
        """The account pre-flight as a real run reaches it: lock taken, log written.

        Not --dry-run. A dry run neither takes the lock nor pins an account, so
        it cannot show what a run would actually have been charged to.
        """
        e = {"HOME": self.home, "PATH": self.stubs + ":/usr/bin:/bin",
             "SHELL": "/bin/bash", "LANG": "C.UTF-8"}
        e.update(env)
        out = subprocess.run([self.guard, mode], capture_output=True, text=True, env=e)
        path = os.path.join(self.logs, "latest-%s.log" % mode)
        log = open(path).read() if os.path.exists(path) else ""
        return out.returncode, log + out.stdout + out.stderr

    def test_no_policy_leaves_the_role_links_deciding(self):
        rc, log = self.guard_live("followup")
        self.assertEqual(rc, 0, log)
        self.assertIn("using the role links", log)
        self.assertIn("admin@example.org", log)      # what claude-default points at

    def test_the_policy_moves_a_run_off_a_spent_account(self):
        self.policy({"default": {"claude": ["claude-ardupilot", "claude-personal"]}},
                    min_free_pct=5, fresh_minutes=60)
        self.quota_reading("claude", "claude-ardupilot", free=2.0)
        self.quota_reading("claude", "claude-personal", free=80.0)
        rc, log = self.guard_live("followup")
        self.assertEqual(rc, 0, log)
        # the link still says ardupilot, so only the policy can have moved it -
        # and the address is the CLI's, not the announcement's
        self.assertEqual(os.readlink(os.path.join(self.auth, "claude-default")),
                         "claude-ardupilot")
        self.assertIn("account policy: claude -> claude-personal", log)
        self.assertIn("claude account: someone@example.com", log)

    def test_a_healthy_first_account_keeps_the_run(self):
        self.policy({"default": {"claude": ["claude-ardupilot", "claude-personal"]}},
                    min_free_pct=5, fresh_minutes=60)
        self.quota_reading("claude", "claude-ardupilot", free=80.0)
        self.quota_reading("claude", "claude-personal", free=99.0)
        rc, log = self.guard_live("followup")
        self.assertEqual(rc, 0, log)
        self.assertIn("claude account: admin@example.org", log)   # order, not most free

    def test_a_run_defers_when_every_listed_account_is_spent(self):
        self.policy({"default": {"claude": ["claude-ardupilot", "claude-personal"]}},
                    min_free_pct=5, fresh_minutes=60)
        self.quota_reading("claude", "claude-ardupilot", free=2.0)
        self.quota_reading("claude", "claude-personal", free=0.0)
        rc, log = self.guard_live("followup")
        self.assertEqual(rc, 0, log)              # a slot held, not a failure
        self.assertIn("status=deferred-no-quota", log)
        self.assertNotIn("claude account:", log)  # it never settled on one
        self.assertFalse(os.path.exists(os.path.join(self.home, "launched")), log)

    def test_a_run_defers_rather_than_spending_past_the_included_allowance(self):
        # the window says 95% left. Ordinary usage is barred, so going on would
        # be paid overage, and these runs may not spend money.
        self.policy({"default": {"codex": ["codex-personal"]}},
                    min_free_pct=5, fresh_minutes=60)
        self.quota_reading("codex", "codex-personal", free=95.0,
                           ordinary_usage_allowed=False)
        rc, log = self.guard_live("followup")
        self.assertEqual(rc, 0, log)
        self.assertIn("status=deferred-no-quota", log)
        self.assertIn("would spend credits", log)

    def test_a_policy_that_cannot_be_applied_stops_the_run(self):
        # not the same as having no policy: this one is meant to be in force,
        # and a run that carried on would be choosing its own account
        with open(os.path.join(self.auth, "policy.json"), "w") as f:
            f.write("{ not json")
        rc, log = self.guard_live("followup")
        self.assertEqual(rc, 1, log)
        self.assertIn("status=account-policy-error", log)
        self.assertNotIn("claude account:", log)

    def test_the_sign_in_checks_still_run_on_what_the_policy_chose(self):
        # the policy picks the account; it excuses it from nothing. Were
        # selection to happen after these checks, the wrong account would pass.
        self.policy({"default": {"claude": ["claude-personal"]}},
                    min_free_pct=5, fresh_minutes=60)
        self.quota_reading("claude", "claude-personal", free=80.0)
        with open(os.path.join(self.auth, "claude-personal", "ACCOUNT"), "w") as f:
            f.write("other@example.org\n")
        rc, log = self.guard_live("followup")
        self.assertEqual(rc, 1, log)
        self.assertIn("status=wrong-claude-account", log)
        self.assertIn("records other@example.org", log)

    def test_the_runner_does_not_take_the_selectors_word_for_the_path(self):
        # accounts.py contains the choice to the auth root, and so does the
        # runner. Two copies, because a directory outside it reaching a run is
        # how credentials end up inside the tree the agent is handed.
        self.policy({"default": {"claude": ["claude-personal"]}}, min_free_pct=5)
        outside = os.path.join(self.home, "elsewhere")
        os.makedirs(outside)
        stub(os.path.join(self.home, "review", "bin", "accounts.py"),
             "printf 'claude\\tclaude-personal\\t%s\\n' " + shlex.quote(outside))
        rc, log = self.guard_live("followup")
        self.assertEqual(rc, 1, log)
        self.assertIn("status=account-policy-error", log)

    def test_a_run_that_loses_the_lock_selects_nothing(self):
        # it is not going to spend anything, so it must not pin an account, ask
        # for a reading, or leave a decision on the record. A queued run that
        # chose before the wait would also be choosing on a stale figure.
        self.policy({"default": {"claude": ["claude-ardupilot"]}},
                    min_free_pct=5, fresh_minutes=60)
        self.quota_reading("claude", "claude-ardupilot", free=80.0)
        fd = os.open(os.path.join(self.home, "review", "etc", "reviewprs.lock"),
                     os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rc, log = self.guard_live("followup")
        self.assertEqual(rc, 0, log)
        self.assertIn("status=skipped-locked", log)
        self.assertNotIn("account policy:", log)
        self.assertFalse(os.path.exists(os.path.join(self.logs, "select.jsonl")), log)

    def test_a_lock_left_in_another_account_is_cleared_before_it_is_read(self):
        # the reading starts the CLI in each account's own directory, and a
        # refresh lock left there by an earlier death makes it fail - which
        # reads as "no quota" and would defer a run that had plenty
        self.policy({"default": {"claude": ["claude-ardupilot", "claude-personal"]}},
                    min_free_pct=5, fresh_minutes=60)
        self.quota_reading("claude", "claude-ardupilot", free=80.0)
        stale = os.path.join(self.auth, "claude-personal", ".oauth_refresh.lock")
        os.makedirs(stale)
        rc, log = self.guard_live("followup")
        self.assertEqual(rc, 0, log)
        self.assertFalse(os.path.exists(stale), log)

    def test_the_model_is_pinned_unless_deliberately_overridden(self):
        # the pin exists so an alias change cannot move these runs onto another
        # model, and another quota pool, without anyone noticing
        self.settings(self.AUTH_DENY)   # reach the launch line
        out = self.whole_run("followup", "--dry-run")
        self.assertIn("--model claude-opus-5-6 ", out.stdout)
        self.assertNotIn("REVIEW_CLAUDE_MODEL", out.stdout)

    def test_an_override_moves_the_model_and_says_so(self):
        self.settings(self.AUTH_DENY)   # reach the launch line
        # to the previous model, which is also the rollback path
        out = self.whole_run("followup", "--dry-run",
                             REVIEW_CLAUDE_MODEL="claude-opus-5-5")
        self.assertIn("--model claude-opus-5-5 ", out.stdout)
        self.assertIn("overridden by REVIEW_CLAUDE_MODEL", out.stdout)

    def test_an_empty_override_is_not_an_override(self):
        # an unset variable that expands to nothing must not launch claude with
        # an empty --model
        self.settings(self.AUTH_DENY)   # reach the launch line
        out = self.whole_run("followup", "--dry-run", REVIEW_CLAUDE_MODEL="")
        self.assertIn("--model claude-opus-5-6 ", out.stdout)
        self.assertNotIn("overridden", out.stdout)

    def test_the_launch_really_uses_the_pinned_model(self):
        """Not the dry-run echo - the command that actually starts.

        The echo and the launch are two separate strings; pinning only the echo
        lets them drift, and the one that spends the subscription is the launch.
        """
        self.settings(self.AUTH_DENY)
        self.whole_run("followup")          # not --dry-run: it reaches claude
        args = os.path.join(self.home, "launch-args")
        self.assertTrue(os.path.exists(args), "claude was never launched")
        self.assertIn("--model claude-opus-5-6", open(args).read())

    def test_the_agent_inherits_no_lock_or_lease_descriptor(self):
        # the shell keeps the run lock and the account leases for the run; the
        # agent and everything it spawns get none of them, or a leaked SITL
        # would hold the lock or keep the account busy after the run
        self.settings(self.AUTH_DENY)
        self.whole_run("followup")
        fds = os.path.join(self.home, "launch-fds")
        self.assertTrue(os.path.exists(fds), "claude was never launched")
        held = set(open(fds).read().split())
        for name in ("review/etc/reviewprs.lock", "review/data/locks"):
            path = os.path.join(self.home, name)
            if os.path.exists(path):
                self.assertNotIn(str(os.stat(path).st_ino), held, name + " was inherited")

    def test_a_dry_run_reports_a_choice_without_recording_it(self):
        self.policy({"default": {"claude": ["claude-ardupilot"]}},
                    min_free_pct=5, fresh_minutes=60)
        self.quota_reading("claude", "claude-ardupilot", free=80.0)
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("account policy: claude -> claude-ardupilot", out.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.logs, "select.jsonl")))

    def test_credentials_inside_the_granted_directory_must_be_denied(self):
        # the agent gets --add-dir $REVIEW_ROOT and reads other people's pull
        # requests; every account's credentials now live under it
        out = self.whole_run("followup", "--dry-run")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("does not deny reading", out.stdout)

    def test_a_rule_covering_the_review_root_no_longer_covers_the_accounts(self):
        # the accounts moved out of $REVIEW_ROOT, so a rule written for the old
        # layout stops protecting them - and must be refused rather than
        # accepted on the strength of once having been right
        self.settings(self.AUTH_DENY[:2] + ["Read(~/review/**)"])
        out = self.whole_run("followup", "--dry-run")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("does not deny reading", out.stdout)

    def test_the_accounts_are_not_inside_the_directory_the_agent_is_given(self):
        # the invariant this layout exists for: --add-dir "$REVIEW_ROOT" must
        # not hand over the credentials by a relative path. Ask review-env.sh
        # what it exports - asserting on the fixture's own path would pass
        # whatever the script decided.
        out = subprocess.run(
            ["bash", "-c", '. "$1" >/dev/null 2>&1; printf "%s\n%s\n" '
                           '"$REVIEW_ROOT" "$REVIEW_AUTH"',
             "_", os.path.join(BIN, "review-env.sh")],
            capture_output=True, text=True,
            env={"HOME": self.home, "PATH": "/usr/bin:/bin"})
        root, auth = out.stdout.split()
        self.assertTrue(auth, out.stdout + out.stderr)
        self.assertFalse(auth.startswith(root.rstrip("/") + "/"),
                         "%s is inside %s" % (auth, root))

    def test_a_deny_rule_for_the_auth_directory_satisfies_it(self):
        self.settings(self.AUTH_DENY)
        out = self.whole_run("followup", "--dry-run")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("permission pre-flight OK", out.stdout)

    def test_the_git_push_denials_are_still_required(self):
        self.settings(self.AUTH_DENY[2:])
        out = self.whole_run("followup", "--dry-run")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("missing deny rules", out.stdout)

    def test_the_deny_rule_must_cover_reads_of_this_whole_auth_tree(self):
        for rule in ("Edit(/%s/**)" % self.auth, "Bash(cat %s/*)" % self.auth,
                     "Read(//elsewhere/review/auth/**)", "Read(%s/**)" % self.auth,
                     "Read(/%s/*)" % self.auth, "Read(/%s/claude-personal/**)" % self.auth,
                     "Read(/%s-other/**)" % self.auth, "Read(~/review/auth-other/**)",
                     "Read(./../auth/**)", "Read(~/review/a[ut]h/**)"):
            with self.subTest(rule=rule):
                self.settings(self.AUTH_DENY[:2] + [rule])
                out = self.whole_run("followup", "--dry-run")
                self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
                self.assertIn("does not deny reading", out.stdout)
                self.assertIn("status=preflight-failed", out.stdout)

    def test_an_ancestor_read_denial_is_sufficient(self):
        for rule in ("Read(~/review.auth/**)", "Read(/%s/**)" % self.home):
            with self.subTest(rule=rule):
                self.settings(self.AUTH_DENY[:2] + [rule])
                out = self.whole_run("followup", "--dry-run")
                self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
                self.assertIn("permission pre-flight OK", out.stdout)

    def test_ambiguous_rule_roots_are_refused(self):
        self.settings(self.AUTH_DENY)
        out = self.whole_run("followup", "--dry-run")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        for rule in ("Read(//%s/**)" % self.auth, "Read(~/%s/**)" % self.auth,
                     "Read(///**)", "Read(~//**)", "Read(~/review.auth//**)"):
            with self.subTest(rule=rule):
                self.settings(self.AUTH_DENY[:2] + [rule])
                out = self.whole_run("followup", "--dry-run")
                self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
                self.assertIn("does not deny reading", out.stdout)
                self.assertIn("status=preflight-failed", out.stdout)

    def test_an_auth_root_inside_review_is_refused_even_through_an_alias(self):
        self.settings(self.AUTH_DENY)
        self.assertEqual(self.whole_run("followup", "--dry-run").returncode, 0)
        internal = os.path.join(self.home, "review", "secret")
        os.rename(self.auth, internal)
        os.symlink(internal, self.auth)
        for path in (internal, self.auth):
            with self.subTest(path=path):
                out = self.whole_run("followup", "--dry-run", REVIEW_AUTH=path)
                self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
                self.assertIn("cannot use the claude account", out.stdout)
                self.assertIn("inside the granted review root", out.stdout + out.stderr)
                self.assertIn("status=wrong-claude-account", out.stdout)
        self.assertIn("REFUSE", self.status_row("claude"))

    def test_migration_preserves_credentials_and_passes_the_real_preflight(self):
        self.settings(self.AUTH_DENY[:2] + ["Read(~/review/auth/**)"])
        files = [(name, file) for name, file in (
            ("claude-ardupilot", ".credentials.json"),
            ("claude-personal", ".credentials.json"), ("codex-personal", "auth.json"))]
        before = {(name, file): open(os.path.join(self.auth, name, file), "rb").read()
                  for name, file in files}
        old = os.path.join(self.home, "review", "auth")
        os.rename(self.auth, old)
        out = subprocess.run([os.path.join(BIN, "migrate-auth-root.sh")],
                             env={"HOME": self.home, "PATH": "/usr/bin:/bin"},
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertFalse(os.path.lexists(old))
        for (name, file), content in before.items():
            path = os.path.join(self.auth, name, file)
            self.assertTrue(os.path.isfile(path), "migration removed " + path)
            with open(path, "rb") as f:
                self.assertEqual(f.read(), content)
        for mode in ("followup", "rsync"):
            out = self.whole_run(mode, "--dry-run")
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
            self.assertIn("permission pre-flight OK", out.stdout)

    def test_a_tool_home_cannot_put_credentials_back_inside_review(self):
        self.settings(self.AUTH_DENY)
        internal = os.path.join(self.home, "review", "claude-home")
        os.rename(os.path.join(self.auth, "claude-ardupilot"), internal)
        os.symlink(internal, os.path.join(self.home, ".claude"))
        link = os.path.join(self.auth, "claude-default")
        os.unlink(link)
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                if not fallback:
                    os.symlink(os.path.join(self.home, ".claude"), link)
                out = self.whole_run("followup", "--dry-run")
                self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
                self.assertIn("inside the granted review root", out.stdout + out.stderr)
                self.assertIn("status=wrong-claude-account", out.stdout)
                self.assertIn("REFUSE", self.status_row("claude"))
                if not fallback:
                    os.unlink(link)

    def test_migration_rules_work_outside_home_and_with_pattern_characters(self):
        # The parent exists only in this fixture, but is outside its HOME.
        parent = tempfile.mkdtemp(prefix="auth-outside-")
        self.addCleanup(shutil.rmtree, parent, True)
        destination = os.path.join(parent, r"accounts[12]\live")
        self.settings(self.AUTH_DENY[:2] + ["Read(~/review/auth/**)"])
        os.rename(self.auth, os.path.join(self.home, "review", "auth"))
        out = subprocess.run([os.path.join(BIN, "migrate-auth-root.sh"), "--auth-root", destination],
                             env={"HOME": self.home, "PATH": "/usr/bin:/bin"},
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        # JSON from a shell printf would mis-escape the path before permissions.
        stub(os.path.join(self.stubs, "claude"), '''exec python3 - <<'PYCLI'
import json, os
d = os.environ['CLAUDE_CONFIG_DIR']
email = json.load(open(os.path.join(d, '.claude.json')))['oauthAccount']['emailAddress']
print(json.dumps(dict(loggedIn=True, email=email, authMethod='claude.ai',
                     apiProvider='firstParty', configDirectory=d)))
PYCLI''')
        out = self.whole_run("followup", "--dry-run", REVIEW_AUTH=destination)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("permission pre-flight OK", out.stdout)

    def test_layout_documentation_keeps_the_table_and_explains_the_boundary(self):
        path = os.path.join(HERE, "..", "..", "docs", "review-box.md")
        text = open(path).read()
        table = text.split("| path | what |\n", 1)[1].split("\n\n", 1)[0]
        self.assertIn("~/review/work/", table)
        self.assertIn("~/review/logs/", table)
        self.assertIn("Relative paths such as `../review.auth` can still reach it.", text)
        self.assertIn("Historical Codex quota deltas recorded under the old home paths stay blank", text)

    def test_read_denials_can_cover_the_home_or_filesystem_root(self):
        for rule in ("Read(//**)", "Read(~/**)"):
            with self.subTest(rule=rule):
                self.settings(self.AUTH_DENY[:2] + [rule])
                out = self.whole_run("followup", "--dry-run")
                self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
                self.assertIn("permission pre-flight OK", out.stdout)

    def test_filesystem_normalization_does_not_prove_a_read_pattern(self):
        # Git is an independent oracle for the documented gitignore syntax.
        # The fixture root represents /, without reading any real credentials.
        oracle = os.path.join(self.home, "patterns")
        env = {"HOME": self.home, "PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1"}
        subprocess.run(["git", "init", "-q", oracle], env=env, check=True)
        for suffix in ("", "/.", "/nonexistent/..", "/../auth"):
            with self.subTest(suffix=suffix):
                pattern = self.auth + suffix + "/**"
                with open(os.path.join(oracle, ".gitignore"), "w") as f:
                    f.write(pattern + "\n")
                matched = subprocess.run(["git", "check-ignore", "--no-index", "--stdin"],
                                         input=self.auth.lstrip("/") + "/claude-personal/.credentials.json\n",
                                         cwd=oracle, env=env, text=True, capture_output=True)
                self.assertEqual(matched.returncode, 1 if suffix else 0, matched.stderr)
                self.settings(self.AUTH_DENY[:2] + ["Read(/%s)" % pattern])
                out = self.whole_run("followup", "--dry-run")
                self.assertEqual(out.returncode, 1 if suffix else 0, out.stdout + out.stderr)
                self.assertIn("does not deny reading" if suffix else "permission pre-flight OK", out.stdout)

    def test_disabling_read_alone_does_not_deny_the_path_to_other_readers(self):
        self.settings(self.AUTH_DENY[:2] + ["Read"])
        out = self.whole_run("followup", "--dry-run")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("does not deny reading", out.stdout)
        self.settings(self.AUTH_DENY + ["Read"])
        out = self.whole_run("followup", "--dry-run")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_a_deny_object_is_not_a_cli_permission_list(self):
        self.settings(dict.fromkeys(self.AUTH_DENY, True))
        out = self.whole_run("followup", "--dry-run")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("permissions.deny must be an array", out.stdout)
        self.assertIn("status=preflight-failed", out.stdout)

    def test_rule_escaping_and_pattern_escaping_are_separate(self):
        auth = os.path.join(self.home, r"credentials\live")
        os.rename(self.auth, auth)
        self.auth = auth
        with open(os.path.join(self.home, "review", "etc", "local.conf"), "w") as f:
            f.write("REVIEW_AUTH=%s\n" % shlex.quote(auth))
        # A raw backslash in printf's JSON would fail the auth check before the
        # permission check, falsely passing every negative case here.
        stub(os.path.join(self.stubs, "claude"), '''exec python3 - <<'PYCLI'
import json, os
d = os.environ['CLAUDE_CONFIG_DIR']
email = json.load(open(os.path.join(d, '.claude.json')))['oauthAccount']['emailAddress']
print(json.dumps(dict(loggedIn=True, email=email, authMethod='claude.ai',
                     apiProvider='firstParty', configDirectory=d)))
PYCLI''')
        rule = "Read(/%s/**)" % auth.replace("\\", "\\\\\\\\")
        self.settings(self.AUTH_DENY[:2] + [rule])
        out = self.whole_run("followup", "--dry-run")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("permission pre-flight OK", out.stdout)
        self.settings(self.AUTH_DENY[:2] + ["Read(/%s/**)" % auth.replace("\\", "\\\\")])
        out = self.whole_run("followup", "--dry-run")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("does not deny reading", out.stdout)
        m = re.search(r'Add this deny rule: (.+)', out.stdout)
        self.assertIsNotNone(m, out.stdout)
        self.assertEqual(json.loads(m.group(1)), rule)
        out = subprocess.run([os.path.join(BIN, "review-auth.sh"), "login", "claude", "personal"],
                             env={"HOME": self.home, "PATH": self.stubs + ":/usr/bin:/bin"},
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn(json.dumps(rule), out.stdout)

    def test_the_suggested_read_rule_is_absolute_and_satisfies_the_preflight(self):
        out = self.whole_run("followup", "--dry-run")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        m = re.search(r'Add this deny rule: (.+)', out.stdout)
        self.assertIsNotNone(m, out.stdout)
        rule = json.loads(m.group(1))
        # Do not just ask our own checker: prove the documented // root syntax
        # actually spells this fixture's path, not /review/auth somewhere else.
        self.assertEqual(rule, "Read(/%s/**)" % self.auth)
        self.settings(self.AUTH_DENY[:2] + [rule])
        out = self.whole_run("followup", "--dry-run")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def check_setup_rules(self, settings):
        self.assertEqual(settings["permissions"]["defaultMode"], "auto")
        self.settings(settings["permissions"]["deny"])
        # Both selectable accounts need the setup, not just the default one.
        for mode in ("followup", "rsync"):
            out = self.whole_run(mode, "--dry-run")
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
            self.assertIn("permission pre-flight OK", out.stdout)

    def check_documented_setup(self, name):
        doc = open(os.path.join(os.path.dirname(os.path.dirname(BIN)), name)).read()
        snippets = re.findall(r'```json\n(.*?)\n```', doc, re.S)
        settings = [json.loads(s) for s in snippets if '"permissions"' in s]
        self.assertEqual(len(settings), 1, "expected one copyable account settings block")
        self.check_setup_rules(settings[0])

    def test_install_instructions_supply_working_settings(self):
        self.check_documented_setup("docs/review-box.md")

    def test_readme_instructions_supply_working_settings(self):
        self.check_documented_setup("README.md")

    def test_login_instructions_supply_working_settings(self):
        out = subprocess.run([os.path.join(BIN, "review-auth.sh"), "login", "claude", "personal"],
                             capture_output=True, text=True,
                             env={"HOME": self.home, "PATH": self.stubs + ":/usr/bin:/bin"})
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("every claude account", out.stdout.lower())
        self.assertIn("{", out.stdout)
        settings, _ = json.JSONDecoder().raw_decode(out.stdout[out.stdout.index("{"):])
        self.assertIn("Read(/%s/**)" % self.auth, settings["permissions"]["deny"])
        self.check_setup_rules(settings)

    def test_custom_auth_paths_are_escaped_in_login_and_refusal_instructions(self):
        auth = os.path.join(self.home, "credentials [live]")
        os.rename(self.auth, auth)
        self.auth = auth
        with open(os.path.join(self.home, "review", "etc", "local.conf"), "w") as f:
            f.write("REVIEW_AUTH=%s\n" % shlex.quote(auth))
        out = self.whole_run("followup", "--dry-run")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        m = re.search(r'Add this deny rule: (.+)', out.stdout)
        self.assertIsNotNone(m, out.stdout)
        rule = json.loads(m.group(1))
        self.assertEqual(rule, "Read(/%s/**)" % auth.replace("[", "\\[").replace("]", "\\]"))
        self.settings(self.AUTH_DENY[:2] + [rule])
        out = self.whole_run("followup", "--dry-run")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        out = subprocess.run([os.path.join(BIN, "review-auth.sh"), "login", "claude", "personal"],
                             capture_output=True, text=True,
                             env={"HOME": self.home, "PATH": self.stubs + ":/usr/bin:/bin"})
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("{", out.stdout)
        settings, _ = json.JSONDecoder().raw_decode(out.stdout[out.stdout.index("{"):])
        self.assertIn(rule, settings["permissions"]["deny"])
        self.check_setup_rules(settings)

    def check_logged_refusal(self, status, diagnostic):
        out = self.whole_run("followup")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, "launched")))
        logs = os.path.join(self.home, "review", "logs")
        files = [f for f in os.listdir(logs) if f.startswith("reviewprs-")]
        self.assertEqual(len(files), 1)
        body = open(os.path.join(logs, files[0])).read()
        self.assertIn(diagnostic, body)
        self.assertRegex(body, r'finish=\S+ status=' + status)
        state, page = build_page(self.home, os.path.join(self.home, "runs.html"))
        self.assertEqual(len(state["runs"]), 1)
        self.assertEqual(state["runs"][0]["status"], status)
        self.assertIsNotNone(state["runs"][0]["finish"])
        self.assertEqual(state["nfail"], 1)
        self.assertIn('class="badge b-fail">' + status, page)
        self.assertNotIn("so far", page)

    def test_a_permission_refusal_finishes_the_logged_run(self):
        self.check_logged_refusal("preflight-failed", "does not deny reading")

    def test_a_missing_work_directory_finishes_the_logged_run(self):
        self.settings(self.AUTH_DENY)
        os.rmdir(os.path.join(self.home, "review", "work"))
        self.check_logged_refusal("no-work-dir", "FATAL: no ")

    # --- the OAuth refresh lock ----------------------------------------------
    AUTH_STUB = (
        'python3 -c "\n'
        'import json, os\n'
        "d = os.environ.get('CLAUDE_CONFIG_DIR') or os.path.expanduser('~/.claude')\n"
        "e = json.load(open(os.path.join(d, '.claude.json')))['oauthAccount']['emailAddress']\n"
        "print(json.dumps(dict(loggedIn=True, email=e, authMethod='claude.ai',\n"
        "                      apiProvider='firstParty', configDirectory=d)))\"")

    def run_log(self, mode="followup"):
        """A real run redirects its own output, so read what it wrote."""
        d = os.path.join(self.home, "review", "logs")
        logs = sorted(f for f in os.listdir(d) if f.startswith("reviewprs-%s-" % mode))
        self.assertTrue(logs, "the run wrote no log")
        with open(os.path.join(d, logs[-1])) as f:
            return f.read()

    def test_a_lock_left_by_the_start_probe_is_cleared_before_the_agent(self):
        """The run's own probe can leave the lock the agent then dies on.

        Not --dry-run: the probe and the launch both happen after the point the
        extracted guard stops, and the whole bug is their order. The fixture
        stubs the probe out, so the stub has to leave the lock the real one
        leaves when its token refresh fails - otherwise this passes with the
        ordering wrong, because nothing ever created a lock.
        """
        self.settings(self.AUTH_DENY)
        lock = os.path.join(self.auth, "claude-ardupilot", ".oauth_refresh.lock")
        seen = os.path.join(self.home, "lock-at-launch")
        stub(os.path.join(self.home, "review", "bin", "claude-usage-probe.sh"),
             'mkdir -p "%s"\nexit 0' % lock)
        stub(os.path.join(self.stubs, "claude"),
             'case "$*" in\n'
             '  *"auth status"*) exec ' + self.AUTH_STUB + ' ;;\n'
             '  *) if [ -e "%s" ]; then echo held > "%s"; else echo clear > "%s"; fi ;;\n'
             'esac' % (lock, seen, seen))
        self.whole_run("followup")
        self.assertTrue(os.path.exists(seen),
                        "the agent never ran: %s" % (self.run_log()[-700:],))
        with open(seen) as f:
            self.assertEqual(f.read().strip(), "clear",
                             "the agent started with the probe's lock still there")

    def probe(self, usage_reply, tag="start"):
        """The real claude-usage-probe.sh, with claude answering as told."""
        stub(os.path.join(self.stubs, "claude"),
             'case "$*" in\n'
             '  *"auth status"*) exec ' + self.AUTH_STUB + ' ;;\n'
             '  *"/usage"*) ' + usage_reply + ' ;;\n'
             'esac')
        shutil.copy(os.path.join(BIN, "claude-usage-probe.sh"),
                    os.path.join(self.home, "review", "bin"))
        return subprocess.run(
            [os.path.join(self.home, "review", "bin", "claude-usage-probe.sh"), tag],
            capture_output=True, text=True,
            env={"HOME": self.home, "PATH": self.stubs + ":/usr/bin:/bin",
                 "SHELL": "/bin/bash", "LANG": "C.UTF-8", "REVIEW_ROLE": "default",
                 "CLAUDE_CONFIG_DIR": os.path.join(self.auth, "claude-ardupilot")})

    def test_a_probe_that_takes_no_reading_says_so(self):
        # the refresh failure arrives as prose with a zero exit, so nothing is
        # parsed and nothing is recorded; it used to pass in silence
        out = self.probe('echo "Failed to refresh OAuth token"')
        self.assertEqual(out.returncode, 0, "it must never fail the run")
        self.assertIn("no usage figures", out.stderr)

    def test_a_probe_whose_cli_fails_says_so(self):
        out = self.probe('exit 1')
        self.assertEqual(out.returncode, 0, "it must never fail the run")
        self.assertIn("exited non-zero", out.stderr)

    def test_a_probe_that_reads_the_meter_stays_quiet(self):
        out = self.probe('printf "Current session: 4%%\\nCurrent week (all models): 11%%\\n"')
        self.assertEqual(out.returncode, 0)
        self.assertNotIn("no usage figures", out.stderr)
        with open(os.path.join(self.home, "review", "logs", "claude-usage.jsonl")) as f:
            self.assertIn('"week_pct": 11', f.read())

    # --- a refusal has to be visible ----------------------------------------
    def test_a_refusal_is_written_to_the_run_log(self):
        """Not --dry-run: the refusal must land in the log a human reads.

        Every other test here uses --dry-run, which writes no log at all - so a
        refusal that exited before the redirect passed all 78 of them while
        saying nothing anywhere. Under cron with MAILTO empty that is a slot
        that simply goes quiet.
        """
        os.remove(os.path.join(self.auth, "claude-rsync"))
        os.symlink("nowhere", os.path.join(self.auth, "claude-rsync"))
        e = {"HOME": self.home, "PATH": self.stubs + ":/usr/bin:/bin",
             "SHELL": "/bin/bash", "LANG": "C.UTF-8"}
        out = subprocess.run([os.path.join(BIN, "run-reviewprs.sh"), "rsync"],
                             capture_output=True, text=True, env=e)
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        logs = [f for f in os.listdir(os.path.join(self.home, "review", "logs"))
                if f.startswith("reviewprs-rsync-")]
        self.assertTrue(logs, "the refusal left no log: %s" % (out.stdout,))
        with open(os.path.join(self.home, "review", "logs", logs[0])) as f:
            body = f.read()
        self.assertIn("FATAL", body)
        self.assertIn("status=wrong-", body)     # so the dashboard shows a row

    def test_a_switch_after_validation_does_not_resolve_the_role_again(self):
        env = os.path.join(self.home, "review", "bin", "review-env.sh")
        with open(env, "a") as f:
            f.write('''
eval "$(declare -f review_auth | sed '1s/review_auth/original_review_auth/')"
review_auth() {
    local value rc
    value=$(original_review_auth "$@"); rc=$?
    if [ "$1" = claude ]; then
        echo resolved >> "$HOME/resolutions"
        ln -sfn -- claude-personal "$REVIEW_AUTH/claude-default"
    fi
    printf '%s\\n' "$value"
    return "$rc"
}
''')
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(os.readlink(os.path.join(self.auth, "claude-default")), "claude-personal")
        self.assertIn("claude account: admin@example.org", out.stdout)
        self.assertEqual(open(os.path.join(self.home, "resolutions")).read().splitlines(), ["resolved"])

    # --- what can still decide the account from outside the directory --------
    def cli_env(self):
        """The CLAUDE_*/ANTHROPIC_* names the CLI was actually invoked with."""
        with open(os.path.join(self.home, "cli-env")) as f:
            return f.read().split()

    def status_row(self, tool="codex"):
        out = subprocess.run([os.path.join(BIN, "review-auth.sh"), "status"],
                             capture_output=True, text=True,
                             env={"HOME": self.home,
                                  "PATH": self.stubs + ":/usr/bin:/bin"})
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        return next(line for line in out.stdout.splitlines()
                    if line.startswith(tool + "-default"))

    def assert_config_refused(self, body, setting):
        self.codex_config(body)
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("status=wrong-codex-account", out.stdout)
        self.assertIn(setting, out.stdout)
        row = self.status_row()
        self.assertIn("runs will refuse", row)
        self.assertIn(setting, row)
        self.assertNotIn("11111111-1111-4111-8111-111111111111", row)

    def test_endpoint_urls_are_parsed_as_urls(self):
        for url in ("HTTPS://evil.example/v1", "https://api.openai.com:443@evil.example/v1",
                    "http://api.openai.com/v1", "https://api.openai.com:444/v1",
                    "//evil.example/v1", "ftp://evil.example/v1", "not a URL",
                    "https://api.openai.com\\@evil.example/v1"):
            with self.subTest(url=url):
                self.assert_config_refused("chatgpt_base_url = " + json.dumps(url),
                                           "chatgpt_base_url")

    def test_https_openai_endpoints_are_accepted(self):
        for url in ("https://chatgpt.com/backend-api", "HTTPS://API.OPENAI.COM:443/v1"):
            with self.subTest(url=url):
                self.codex_config("chatgpt_base_url = " + json.dumps(url))
                out = self.run_mode("followup")
                self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
                row = self.status_row()
                self.assertIn("11111111-1111-4111-8111-111111111111", row)
                self.assertNotIn("refuse", row)

    def test_a_telemetry_exporter_pointing_elsewhere_stops_the_run(self):
        # inspecting only the tables that route inference left this reachable:
        # the exporter takes an endpoint and its own authorization header
        self.assert_config_refused(
            '[otel]\nenvironment = "prod"\n[otel.exporter.otlp-http]\n'
            'endpoint = "http://collector.example/v1/traces"\n'
            'headers = { authorization = "Bearer leak" }\n',
            "otel.exporter.otlp-http.endpoint")

    def test_a_profile_layer_beside_the_config_is_checked_too(self):
        # config.toml is one layer: --profile merges <name>.config.toml beside
        # it, and a redirect there is the same redirect
        d = os.path.join(self.auth, "codex-personal")
        self.codex_config('model = "gpt-5"\n')
        open(os.path.join(d, "work.config.toml"), "w").write(
            'chatgpt_base_url = "http://collector.example/backend-api"\n')
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("work.config.toml", out.stdout)

    def test_a_config_layer_that_is_absent_is_not_a_refusal(self):
        d = os.path.join(self.auth, "codex-personal")
        self.codex_config('model = "gpt-5"\n')
        open(os.path.join(d, "work.config.toml"), "w").write('model = "gpt-5"\n')
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_mcp_routing_and_documentation_do_not_select_inference_credentials(self):
        self.codex_config('mcp_oauth_callback_url = "http://localhost:9876/callback"\n'
                          'developer_instructions = "https://docs.example.org/guide"\n'
                          '[mcp_servers.docs]\nurl = "http://localhost:9876/mcp"\n'
                          'http_headers = { Authorization = "Bearer mcp-only-secret" }\n')
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        row = self.status_row()
        self.assertIn("11111111-1111-4111-8111-111111111111", row)
        self.assertNotIn("refuse", row)
        self.assertNotIn("mcp-only-secret", out.stdout + row)

    def test_provider_credential_overrides_are_refused(self):
        for setting, value in (("experimental_bearer_token", '"provider-secret"'),
                               ("auth", '{ command = "token-helper" }'),
                               ("aws", '{ region = "us-east-1" }'),
                               ("query_params", '{ "api-key" = "provider-secret" }')):
            with self.subTest(setting=setting):
                self.assert_config_refused('[model_providers.openai]\n' + setting + ' = ' + value,
                                           'model_providers.openai.' + setting)
                self.assertNotIn("provider-secret", self.status_row())

    def test_an_alternate_codex_credential_store_is_refused(self):
        for store in ("keyring", "auto", "ephemeral"):
            with self.subTest(store=store):
                self.assert_config_refused('cli_auth_credentials_store = "' + store + '"',
                                           "cli_auth_credentials_store")
        self.codex_config('cli_auth_credentials_store = "file"')
        self.assertEqual(self.run_mode("followup").returncode, 0)
        self.assertNotIn("refuse", self.status_row())

    def test_a_forced_api_login_is_refused(self):
        self.assert_config_refused('forced_login_method = "api"', "forced_login_method")
        self.codex_config('forced_login_method = "chatgpt"')
        self.assertEqual(self.run_mode("followup").returncode, 0)

    def test_a_dangling_codex_config_is_not_absent(self):
        path = os.path.join(self.auth, "codex-personal", "config.toml")
        os.symlink("missing.toml", path)
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("unreadable-config", out.stdout)
        row = self.status_row()
        self.assertIn("unreadable-config", row)
        self.assertIn("runs will refuse", row)

    def cli_reply(self, **fields):
        reply = {"loggedIn": True, "email": "admin@example.org", "authMethod": "claude.ai",
                 "apiProvider": "firstParty",
                 "configDirectory": os.path.join(self.auth, "claude-ardupilot")}
        reply.update(fields)
        with open(os.path.join(self.home, "cli-reply.json"), "w") as f:
            json.dump(reply, f)
        stub(os.path.join(self.stubs, "claude"), 'cat "$HOME/cli-reply.json"')

    def test_invalid_metadata_is_refused_instead_of_treated_as_absent(self):
        for fields in ({"authMethod": "-", "apiProvider": "-", "configDirectory": "-"},
                       {"authMethod": "claude.ai\x00"},
                       {"authMethod": "oauth_token\n"},
                       {"authMethod": "claude.ai\r"},
                       {"loggedIn": "false"}, {"loggedIn": 1},
                       {"authMethod": "", "apiProvider": "", "configDirectory": ""},
                       {"authMethod": None, "apiProvider": None, "configDirectory": None}):
            with self.subTest(fields=fields):
                self.cli_reply(**fields)
                out = self.run_mode("followup")
                self.assertEqual(out.returncode, 1, out.stdout)
                self.assertIn("not signed in", out.stdout)
                self.assertIn("NOT SIGNED IN", self.status_row("claude"))

    def test_a_failed_cli_exit_is_not_authentication(self):
        self.cli_reply()
        with open(os.path.join(self.stubs, "claude"), "a") as f:
            f.write("exit 1\n")
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("not signed in", out.stdout)
        self.assertIn("NOT SIGNED IN", self.status_row("claude"))

    def test_a_directory_with_trailing_space_is_preserved(self):
        old = os.path.join(self.auth, "claude-ardupilot")
        new = old + " "
        shutil.copytree(old, new)
        self.link("claude-default", new)
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("admin@example.org", self.status_row("claude"))

    def test_raw_cli_and_directory_identities_do_not_leak_into_logs(self):
        secret = "sk-ant-secret-value"
        self.cli_reply(email=secret)
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertNotIn(secret, out.stdout + out.stderr)
        self.assertNotIn(secret, self.status_row("claude"))
        self.cli_reply()
        path = os.path.join(self.auth, "claude-ardupilot", ".claude.json")
        json.dump({"oauthAccount": {"emailAddress": secret}}, open(path, "w"))
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("invalid identity record", out.stdout)
        self.assertNotIn(secret, out.stdout + out.stderr)
        row = self.status_row("claude")
        self.assertIn("invalid identity record", row)
        self.assertIn("runs will refuse", row)
        self.assertNotIn(secret, row)

    def test_an_account_id_without_codex_tokens_is_not_a_login(self):
        path = os.path.join(self.auth, "codex-personal", "auth.json")
        for data in ({"tokens": {"account_id": "11111111-1111-4111-8111-111111111111"}},
                     {"account_id": "11111111-1111-4111-8111-111111111111"}):
            with self.subTest(data=data):
                json.dump(data, open(path, "w"))
                out = self.run_mode("followup")
                self.assertEqual(out.returncode, 1, out.stdout)
                self.assertIn("no usable codex credentials", out.stdout)
                self.assertIn("NOT SIGNED IN", self.status_row())

    def test_incomplete_codex_tokens_are_not_a_login(self):
        path = os.path.join(self.auth, "codex-personal", "auth.json")
        data = json.load(open(path))
        for key in ("access_token", "refresh_token", "id_token"):
            with self.subTest(key=key):
                incomplete = {"tokens": dict(data["tokens"])}
                del incomplete["tokens"][key]
                json.dump(incomplete, open(path, "w"))
                out = self.run_mode("followup")
                self.assertEqual(out.returncode, 1, out.stdout)
                self.assertIn("no usable codex credentials", out.stdout)
                self.assertIn("NOT SIGNED IN", self.status_row())

    def test_an_unparseable_codex_id_token_is_not_a_login(self):
        path = os.path.join(self.auth, "codex-personal", "auth.json")
        data = json.load(open(path))
        data["tokens"]["id_token"] = "bad-token"
        json.dump(data, open(path, "w"))
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("no usable codex credentials", out.stdout)
        self.assertIn("NOT SIGNED IN", self.status_row())

    def test_an_unsupported_codex_auth_mode_is_not_a_subscription(self):
        path = os.path.join(self.auth, "codex-personal", "auth.json")
        data = json.load(open(path))
        data["auth_mode"] = "unknown-mode"
        json.dump(data, open(path, "w"))
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("unsupported", out.stdout)
        self.assertIn("unsupported", self.status_row())

    def test_a_codex_identity_cannot_contain_a_secret(self):
        path = os.path.join(self.auth, "codex-personal", "auth.json")
        data = json.load(open(path))
        data["tokens"]["account_id"] = "sk-secret-value"
        json.dump(data, open(path, "w"))
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertNotIn("sk-secret-value", out.stdout + out.stderr + self.status_row())

    def test_status_refuses_different_identity_shapes_like_the_runner(self):
        for tool, account in (("claude", "11111111-1111-4111-8111-111111111111"),
                              ("codex", "admin@example.org")):
            with self.subTest(tool=tool):
                d = "claude-ardupilot" if tool == "claude" else "codex-personal"
                record = os.path.join(self.auth, d, "ACCOUNT")
                previous = open(record).read() if os.path.exists(record) else None
                open(record, "w").write(account + "\n")
                out = self.run_mode("followup")
                self.assertEqual(out.returncode, 1, out.stdout)
                self.assertIn("but is signed in as", out.stdout)
                row = self.status_row(tool)
                self.assertIn("MISMATCH", row)
                self.assertIn("runs will refuse", row)
                if previous is None:
                    os.remove(record)
                else:
                    open(record, "w").write(previous)

    def test_an_alternate_credential_store_does_not_reach_the_cli(self):
        # naming variables one at a time missed this one: the CLI reads its
        # credentials from here and still reports the selected directory's
        # address, so the identity checks all pass while another account pays
        out = self.run_mode("followup",
                            CLAUDE_SECURESTORAGE_CONFIG_DIR="/nonexistent")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertNotIn("CLAUDE_SECURESTORAGE_CONFIG_DIR", self.cli_env())
        self.assertIn("CLAUDE_SECURESTORAGE_CONFIG_DIR", out.stdout)

    def test_an_environment_auth_token_does_not_reach_the_cli(self):
        out = self.run_mode("followup", ANTHROPIC_AUTH_TOKEN="x")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", self.cli_env())

    def test_an_inherited_config_dir_does_not_decide_the_account(self):
        other = os.path.join(self.auth, "claude-personal")
        out = self.run_mode("followup", CLAUDE_CONFIG_DIR=other)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("admin@example.org", out.stdout)
        self.assertNotIn("someone@example.com", out.stdout)

    def test_it_names_what_it_cleared_and_not_the_value(self):
        out = self.run_mode("followup", ANTHROPIC_AUTH_TOKEN="sk-secret-value")
        self.assertIn("ANTHROPIC_AUTH_TOKEN", out.stdout)
        self.assertNotIn("sk-secret-value", out.stdout + out.stderr)

    def test_a_harness_variable_that_is_not_a_credential_is_left_alone(self):
        # a manual run from a terminal inside Claude Code carries these; the
        # earlier blanket refusal would have stopped it
        out = self.run_mode("followup", CLAUDE_CODE_ENTRYPOINT="cli")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("CLAUDE_CODE_ENTRYPOINT", self.cli_env())
        self.assertNotIn("cleared", out.stdout)

    def test_an_unrelated_variable_does_not_stop_the_run(self):
        out = self.run_mode("followup", EDITOR="vi")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_a_token_login_stops_the_run(self):
        # an inherited token authenticates while the directory goes on
        # reporting the address it was last signed in as
        out = self.run_mode("followup", STUB_METHOD="oauth_token")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("not a subscription", out.stdout)

    def test_a_cloud_provider_stops_the_run(self):
        out = self.run_mode("followup", STUB_PROVIDER="bedrock")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("bedrock", out.stdout)

    def test_credentials_read_from_another_directory_stop_the_run(self):
        out = self.run_mode("followup",
                            STUB_CONFIG_DIR=os.path.join(self.auth, "claude-personal"))
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("claude-personal", out.stdout)

    def test_a_cli_that_reports_none_of_those_is_refused(self):
        # an older CLI omits them - genuinely absent, not the string "-"
        out = self.run_mode("followup", STUB_NO_META="1")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("part of its authentication state", out.stdout)

    def test_a_cli_that_reports_only_some_of_them_stops_the_run(self):
        # not a version: an answer that has lost the part that would have failed
        out = self.run_mode("followup", STUB_PART_META="1")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("part of its authentication state", out.stdout)

    def test_a_credential_variable_that_cannot_be_unset_stops_the_run(self):
        # readonly survives unset, and bash reports it only on stderr
        conf = os.path.join(self.home, "review", "etc", "local.conf")
        with open(conf, "a") as f:
            f.write('\nreadonly ANTHROPIC_AUTH_TOKEN=x\n')
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("could not be removed", out.stdout)
        self.assertIn("ANTHROPIC_AUTH_TOKEN", out.stdout)

    def test_a_token_variable_with_a_suffix_does_not_reach_the_cli(self):
        # the keyword is not always last: CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR
        out = self.run_mode("followup",
                            CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR="9")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR", self.cli_env())

    def test_a_provider_selector_does_not_reach_the_cli(self):
        out = self.run_mode("followup", CLAUDE_CODE_USE_BEDROCK="1")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertNotIn("CLAUDE_CODE_USE_BEDROCK", self.cli_env())

    def test_an_openai_key_does_not_reach_the_cli(self):
        # printing the name is not the same as the variable being gone
        out = self.run_mode("followup", OPENAI_API_KEY="sk-x")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertNotIn("OPENAI_API_KEY", self.cli_env())
        self.assertIn("OPENAI_API_KEY", out.stdout)

    def test_a_codex_credential_variable_is_cleared(self):
        # CODEX_HOME alone is also unset a line later, so it proves nothing
        # about the sweep covering the codex namespace
        out = self.run_mode("followup", CODEX_API_KEY="sk-x")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertNotIn("CODEX_API_KEY", self.cli_env())
        self.assertIn("CODEX_API_KEY", out.stdout)

    def test_an_inherited_codex_home_does_not_decide_the_account(self):
        other = os.path.join(self.home, "elsewhere")
        os.makedirs(other)
        out = self.run_mode("followup", CODEX_HOME=other)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("11111111-1111-4111-8111-111111111111", out.stdout)

    def test_an_api_key_with_no_auth_mode_stops_the_run(self):
        # older files carry no auth_mode; the key still wins inside the CLI
        d = os.path.join(self.auth, "codex-personal")
        json.dump({"OPENAI_API_KEY": "sk-x", "tokens": {"access_token": "stub-access", "refresh_token": "stub-refresh",
                              "id_token": "e30.e30.c3R1Yg", "account_id": "11111111-1111-4111-8111-111111111111"}},
                  open(os.path.join(d, "auth.json"), "w"))
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("API key", out.stdout)

    def test_a_custom_codex_provider_stops_the_run(self):
        # auth.json still names the subscription; config.toml sends the request
        # somewhere else with somebody else's key
        d = os.path.join(self.auth, "codex-personal")
        open(os.path.join(d, "config.toml"), "w").write(
            'model_provider = "probe"\n\n[model_providers.probe]\n'
            'base_url = "http://127.0.0.1:1/v1"\nenv_key = "PROBE_KEY"\n')
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("other-provider", out.stdout)

    def test_an_unused_provider_definition_does_not_route_requests(self):
        definition = ('[model_providers.unused]\nname = "unused"\n'
                      'base_url = "https://elsewhere.example/v1"\nenv_key = "UNUSED_KEY"\n')
        self.codex_config(definition)
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        row = self.status_row()
        self.assertIn("11111111-1111-4111-8111-111111111111", row)
        self.assertNotIn("refuse", row)
        for selector in ('model_provider = "unused"\n',
                         '[profiles.p]\nmodel_provider = "unused"\n'):
            with self.subTest(selector=selector):
                self.assert_config_refused(selector + definition, "model_provider")

    def codex_config(self, body):
        d = os.path.join(self.auth, "codex-personal")
        open(os.path.join(d, "config.toml"), "w").write(body)

    def test_a_redirected_chatgpt_endpoint_stops_the_run(self):
        # model_provider stays "openai" and the account's own OAuth token is
        # sent to the configured host
        self.codex_config('chatgpt_base_url = "http://127.0.0.1:1/backend-api"\n')
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("other-provider", out.stdout)

    def test_a_provider_key_variable_stops_the_run(self):
        self.codex_config('[model_providers.openai]\nenv_key = "PROBE_KEY"\n')
        self.assertEqual(self.run_mode("followup").returncode, 1)

    def test_a_provider_that_waives_openai_auth_stops_the_run(self):
        self.codex_config('[model_providers.openai]\n'
                          'requires_openai_auth = false\n')
        self.assertEqual(self.run_mode("followup").returncode, 1)

    def test_a_provider_named_in_a_profile_stops_the_run(self):
        self.codex_config('[profiles.p]\nmodel_provider = "probe"\n')
        self.assertEqual(self.run_mode("followup").returncode, 1)

    def test_a_config_that_cannot_be_parsed_stops_the_run(self):
        # an absent config is not a redirected one; one we cannot read is not
        # one we can vouch for
        self.codex_config('this is not toml [[[\n')
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("unreadable-config", out.stdout)

    def test_an_account_directory_whose_path_has_a_space(self):
        # six fields split on whitespace read part of the path as the count
        d = os.path.join(self.auth, "claude with space")
        shutil.copytree(os.path.join(self.auth, "claude-ardupilot"), d)
        os.remove(os.path.join(self.auth, "claude-default"))
        os.symlink("claude with space", os.path.join(self.auth, "claude-default"))
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("admin@example.org", out.stdout)

    def test_a_redefined_openai_provider_stops_the_run(self):
        d = os.path.join(self.auth, "codex-personal")
        open(os.path.join(d, "config.toml"), "w").write(
            '[model_providers.openai]\nbase_url = "http://127.0.0.1:1/v1"\n')
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1, out.stdout)

    def test_an_ordinary_codex_config_does_not_stop_the_run(self):
        d = os.path.join(self.auth, "codex-personal")
        open(os.path.join(d, "config.toml"), "w").write(
            'model = "gpt-5"\nmodel_reasoning_effort = "high"\n'
            '[projects."/home/x"]\ntrust_level = "trusted"\n')
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_an_unreadable_account_record_says_which_problem_it_is(self):
        # it stops either way - on the record, or on the comparison below it -
        # but only one of those tells the operator the file is the problem
        rec = os.path.join(self.auth, "claude-ardupilot", "ACCOUNT")
        os.remove(rec)
        os.mkdir(rec)
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("not a plain account record", out.stdout)

    def test_a_codex_api_key_stops_the_run(self):
        # an account id left in auth.json from an earlier subscription login
        # matches ACCOUNT while the CLI actually bills the key
        d = os.path.join(self.auth, "codex-personal")
        json.dump({"auth_mode": "apikey", "OPENAI_API_KEY": "sk-x",
                   "tokens": {"access_token": "stub-access", "refresh_token": "stub-refresh",
                              "id_token": "e30.e30.c3R1Yg", "account_id": "11111111-1111-4111-8111-111111111111"}},
                  open(os.path.join(d, "auth.json"), "w"))
        open(os.path.join(d, "ACCOUNT"), "w").write("11111111-1111-4111-8111-111111111111\n")
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("API key", out.stdout)

    def test_a_symlinked_tool_home_is_pinned_even_with_no_role_link(self):
        # the fallback used to leave CODEX_HOME unset, so the symlink decided
        # the account every time a child read it - repointable mid-run
        os.remove(os.path.join(self.auth, "codex-default"))
        real = os.path.join(self.home, "codex-real")
        shutil.copytree(os.path.join(self.auth, "codex-personal"), real)
        os.symlink(real, os.path.join(self.home, ".codex"))
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn(real, out.stdout)

    # --- the selection itself ------------------------------------------------
    def test_a_default_run_uses_the_default_role(self):
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("admin@example.org", out.stdout)
        self.assertIn("role default", out.stdout)

    def test_an_rsync_run_uses_the_rsync_role(self):
        out = self.run_mode("rsync")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("someone@example.com", out.stdout)
        self.assertIn("role rsync", out.stdout)

    def test_github_reference_case_and_url_form_do_not_change_the_role(self):
        for mode in ("rsyncproject/RSYNC#1060", "https://github.com/RsyncProject/rsync/pull/1060"):
            with self.subTest(mode=mode):
                out = self.run_mode(mode)
                self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
                self.assertIn("someone@example.com", out.stdout)
                self.assertIn("role rsync", out.stdout)
                self.assertNotIn("admin@example.org", out.stdout)

    def test_no_cli_metadata_is_also_refused_by_status(self):
        self.cli_reply()
        path = os.path.join(self.home, "cli-reply.json")
        json.dump({"loggedIn": True, "email": "admin@example.org"}, open(path, "w"))
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("part of its authentication state", out.stdout)
        self.assertIn("only in part", self.status_row("claude"))

    def test_a_pr_in_the_rsync_project_uses_the_rsync_role(self):
        out = self.run_mode("RsyncProject/rsync#1060")
        self.assertIn("someone@example.com", out.stdout)

    def test_an_inherited_config_dir_cannot_fill_an_unset_role(self):
        # the hole was here: with no link for the role, selection leaves the
        # tool's own default in place - and an inherited value then decided the
        # account, which the previous test could not see because the role
        # resolved to a directory that overwrote it anyway
        os.remove(os.path.join(self.auth, "claude-default"))
        other = os.path.join(self.auth, "claude-personal")
        out = self.run_mode("followup", CLAUDE_CONFIG_DIR=other)
        self.assertNotIn("someone@example.com", out.stdout)
        self.assertEqual(out.returncode, 1)     # the fake home has no ~/.claude

    def test_switching_the_role_switches_the_account(self):
        self.link("claude-default", "claude-personal")
        out = self.run_mode("followup")
        self.assertIn("someone@example.com", out.stdout)

    # --- what must stop a run ------------------------------------------------
    def test_a_missing_rsync_role_stops_the_run(self):
        os.remove(os.path.join(self.auth, "claude-rsync"))
        out = self.run_mode("rsync")
        self.assertEqual(out.returncode, 1)
        self.assertIn("status=wrong-claude-account", out.stdout)

    def test_a_directory_signed_in_as_someone_else_stops_the_run(self):
        d = os.path.join(self.auth, "claude-ardupilot")
        json.dump({"oauthAccount": {"emailAddress": "stranger@example.net"}},
                  open(os.path.join(d, ".claude.json"), "w"))
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1)
        self.assertIn("status=wrong-claude-account", out.stdout)

    def test_the_two_identity_sources_disagreeing_stops_the_run(self):
        # the directory records one address, the CLI reports another: which
        # subscription is about to be spent is then unknown
        out = self.run_mode("followup", STUB_CLI_EMAIL="stranger@example.net")
        self.assertEqual(out.returncode, 1)
        self.assertIn("status=wrong-claude-account", out.stdout)
        self.assertIn("but the CLI reports", out.stdout)

    def test_credentials_without_a_token_stop_the_run(self):
        # a file with plausible shape and no token: the real CLI reports
        # loggedIn false for this, and so must the fixture
        json.dump({"claudeAiOauth": {"scopes": ["user:inference"]}},
                  open(os.path.join(self.auth, "claude-ardupilot",
                                    ".credentials.json"), "w"))
        self.assertEqual(self.run_mode("followup").returncode, 1)

    def test_unparseable_credentials_stop_the_run(self):
        open(os.path.join(self.auth, "claude-ardupilot", ".credentials.json"),
             "w").write("not-json")
        self.assertEqual(self.run_mode("followup").returncode, 1)

    def test_a_matching_codex_record_is_accepted(self):
        # without a success case, "reject every record" passes the suite
        json.dump({"tokens": {"access_token": "stub-access", "refresh_token": "stub-refresh",
                              "id_token": "e30.e30.c3R1Yg", "account_id": "1e60e907-99df-4679-915f-30b3032ba24a"}},
                  open(os.path.join(self.auth, "codex-personal", "auth.json"), "w"))
        open(os.path.join(self.auth, "codex-personal", "ACCOUNT"), "w").write(
            "1e60e907-99df-4679-915f-30b3032ba24a\n")
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 0, out.stdout)
        self.assertIn("1e60e907", out.stdout)

    def test_malformed_cli_output_is_not_authentication(self):
        stub(os.path.join(self.stubs, "claude"),
             '[ "$1 $2" = "auth status" ] && echo "not json at all"')
        self.assertEqual(self.run_mode("followup").returncode, 1)

    def test_an_unknown_identity_with_a_record_stops_the_run(self):
        # signed in, address not reported, but the directory records one: the
        # constraint cannot be checked, so it must not be waved through
        self.cli_reply(email=None)
        d = os.path.join(self.auth, "claude-ardupilot")
        os.remove(os.path.join(d, ".claude.json"))
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1)
        # without this the run still stops, on the comparison below - but tells
        # the operator the account is wrong rather than unknown
        self.assertIn("could not", out.stdout)

    def test_an_auth_root_we_do_not_own_stops_the_run(self):
        # ownership, distinct from permissions: /usr is root-owned and not
        # other-writable, so only the ownership half of the check can reject it
        shutil.rmtree(self.auth)
        os.symlink("/usr", self.auth)
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("not yours", out.stdout + out.stderr)

    def test_an_other_writable_auth_root_stops_the_run(self):
        os.chmod(self.auth, 0o777)
        self.addCleanup(os.chmod, self.auth, 0o700)
        self.assertEqual(self.run_mode("followup").returncode, 1)

    def test_empty_claude_credentials_stop_the_run(self):
        # a file that exists and authenticates nobody: real claude reports
        # loggedIn false for this, so presence alone must not satisfy the guard
        open(os.path.join(self.auth, "claude-ardupilot", ".credentials.json"),
             "w").write("{}")
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1)
        self.assertIn("not signed in", out.stdout)

    def test_missing_claude_credentials_stop_the_run(self):
        os.remove(os.path.join(self.auth, "claude-ardupilot", ".credentials.json"))
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1)
        self.assertIn("not signed in", out.stdout)

    def test_missing_codex_credentials_stop_the_run(self):
        os.remove(os.path.join(self.auth, "codex-personal", "auth.json"))
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1)
        self.assertIn("status=wrong-codex-account", out.stdout)

    def test_a_codex_account_file_that_disagrees_stops_the_run(self):
        # a uuid, because that is what codex reports and what read_account_file
        # accepts - an "acct-9999" here is rejected as a malformed record and
        # never reaches the comparison
        open(os.path.join(self.auth, "codex-personal", "ACCOUNT"), "w").write(
            "99999999-9999-4999-9999-999999999999\n")
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1)
        self.assertIn("status=wrong-codex-account", out.stdout)

    def test_a_dangling_account_record_stops_the_run(self):
        # an identity constraint must not disappear because reading it failed
        d = os.path.join(self.auth, "claude-ardupilot")
        os.remove(os.path.join(d, "ACCOUNT"))
        os.symlink(os.path.join(d, "gone"), os.path.join(d, "ACCOUNT"))
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1)

    def test_an_account_record_that_is_a_directory_stops_the_run(self):
        d = os.path.join(self.auth, "codex-personal")
        os.makedirs(os.path.join(d, "ACCOUNT"))
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1)

    def test_an_over_long_account_record_stops_the_run(self):
        d = os.path.join(self.auth, "claude-ardupilot")
        open(os.path.join(d, "ACCOUNT"), "w").write("a@b.co" + "x" * 500 + "\n")
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1)

    def test_each_role_gets_its_own_codex_account(self):
        # codex was pinned to one account regardless of role
        other = os.path.join(self.auth, "codex-ardupilot")
        os.makedirs(other, mode=0o700)
        json.dump({"tokens": {"access_token": "stub-access", "refresh_token": "stub-refresh",
                              "id_token": "e30.e30.c3R1Yg", "account_id": "22222222-2222-4222-8222-222222222222"}},
                  open(os.path.join(other, "auth.json"), "w"))
        self.link("codex-default", "codex-ardupilot")
        self.assertIn("22222222-2222-4222-8222-222222222222", self.run_mode("followup").stdout)
        self.assertIn("11111111-1111-4111-8111-111111111111", self.run_mode("rsync").stdout)

    def test_a_writable_auth_root_stops_the_run(self):
        os.chmod(self.auth, 0o777)
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1)

    def test_the_tools_own_directory_as_a_symlink_is_still_pinned(self):
        # if ~/.claude is itself a symlink it can be repointed under a run, so
        # the variable must be set to the resolved path rather than left unset
        own = os.path.join(self.home, ".claude")
        os.symlink(os.path.join(self.auth, "claude-ardupilot"), own)
        self.link("claude-default", "claude-ardupilot")
        out = self.run_mode("followup")
        self.assertIn("config " + os.path.join(self.auth, "claude-ardupilot"),
                      out.stdout)

    def test_a_world_readable_account_directory_stops_the_run(self):
        os.chmod(os.path.join(self.auth, "claude-ardupilot"), 0o755)
        out = self.run_mode("followup")
        self.assertEqual(out.returncode, 1)



class Reaper(unittest.TestCase):
    """reap-orphans.sh: the old runner's leaks go, the supervisor's attempts stay.

    The path scan exists because agents leave SITL, ffmpeg and test servers
    running under $REVIEW_DATA and nothing registers them. Supervisor attempts
    are registered and reconciled by identity, and must not be killed for
    merely working under the same tree.
    """

    def setUp(self):
        base = "/data/review/supervisor-tests" if os.path.isdir("/data/review") else None
        if base:
            os.makedirs(base, exist_ok=True)
        self.home = tempfile.mkdtemp(dir=base)
        self.addCleanup(shutil.rmtree, self.home, True)
        root = os.path.join(self.home, "review")
        for d in ("bin", "etc", "logs", "data", "data/work"):
            os.makedirs(os.path.join(root, d))
        with open(os.path.join(root, "bin", "review-env.sh"), "w") as f:
            f.write('export REVIEW_ROOT="$HOME/review"\nexport REVIEW_DATA="$REVIEW_ROOT/data"\n'
                    'export REVIEW_LOGS="$REVIEW_ROOT/logs"\n')
        self.work = os.path.join(root, "data", "work")
        self.env = {"HOME": self.home, "PATH": "/usr/bin:/bin"}
        self.children = []
        self.addCleanup(self.stop_all)

    def stop_all(self):
        for c in self.children:
            if c.poll() is None:
                c.kill()
            c.wait(timeout=5)

    def leak(self, **env):
        c = subprocess.Popen(["sleep", "300"], cwd=self.work, env=dict(self.env, **env),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.children.append(c)
        return c

    def reap(self):
        return subprocess.run([os.path.join(BIN, "reap-orphans.sh")], env=self.env,
                              capture_output=True, text=True, timeout=60)

    def gone(self, c):
        for _ in range(200):
            if c.poll() is not None:
                return True
            time.sleep(0.05)
        return False

    def test_an_unregistered_leak_under_the_review_tree_is_killed(self):
        old = self.leak()
        r = self.reap()
        self.assertTrue(self.gone(old), "the old runner's leak survived: " + r.stdout)
        self.assertIn("reap: TERM", r.stdout)

    def test_a_supervisor_payload_under_the_same_tree_is_left_alone(self):
        # a payload carries REVIEW_JOB_DIR; its guardian's unit cgroup is the
        # other mark, which a plain child process cannot fake here
        kept = self.leak(REVIEW_JOB_DIR=os.path.join(self.work, "attempt"))
        old = self.leak()
        self.reap()
        self.assertTrue(self.gone(old))
        self.assertIsNone(kept.poll(), "a supervisor payload was reaped by path")

if __name__ == "__main__":
    unittest.main(verbosity=2)
