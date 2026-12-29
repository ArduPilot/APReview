#!/usr/bin/env python3
"""Build runs.html - a dashboard of recent reviewprs runs on this box.

Data sources, and what is real vs derived:
  * ~/review/logs/reviewprs-*.log - run type, start/finish, duration, outcome,
    lock waits, turns and token counts. All directly recorded.
  * ~/.codex/sessions/**/rollout-*.jsonl - Codex's own rate-limit meter, which
    reports a REAL used_percent for the weekly (10080-minute) window.
  * Claude exposes NO quota meter anywhere - not in the CLI, not in the session
    transcripts. Only token counts. So this page shows Claude tokens and says
    plainly that no percentage is available, rather than inventing one.
"""
import json, os, re, glob, html, socket, datetime, sys, time

HOME = os.path.expanduser('~')
LOGS = os.path.join(HOME, 'review', 'logs')
DAYS = 10
OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HOME, 'review', 'work', 'runs.html')

now = datetime.datetime.now().astimezone()
cutoff = now - datetime.timedelta(days=DAYS)
# How long a log with no end can go unwritten before the run is taken to have
# died. Long enough to cover a quiet stretch - a slow build produces no output -
# and a lock wait is handled separately, by the timeout the run itself states.
STALL_GRACE = datetime.timedelta(minutes=30)

AUTH = os.environ.get('REVIEW_AUTH') or os.path.join(HOME, 'review.auth')


# Account discovery lives in quota.py, which also reads what each account has
# left. Two copies of the rule would drift, and this page is where a drift shows
# up as a meter pointing at the wrong subscription.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from quota import account_dirs                                   # noqa: E402


def role_dir(tool, role='default'):
    """The account directory that role selects - the role link, or the tool's own."""
    link = os.path.join(AUTH, '%s-%s' % (tool, role))
    if os.path.isdir(link):
        return os.path.realpath(link)
    if os.path.lexists(link) or role != 'default':
        return None
    return os.path.realpath(os.path.join(HOME, '.' + tool))

# Site-specific, from the review environment: where published reports live, and
# what to call this runner. Both have safe empty/default behaviour so the page
# still builds on a box that publishes nowhere.
PUBLIC_URL = os.environ.get('REVIEW_PUBLIC_URL', '').rstrip('/')
BOX = os.environ.get('REVIEW_BOX_NAME') or socket.gethostname().split('.')[0]


def parse_iso(s):
    try:
        return datetime.datetime.fromisoformat(s)
    except Exception:
        return None


# ---------------------------------------------------------------- runs
runs = []
# Accounts a supervisor run's wrapper recorded, by run directory: the row
# itself comes from the run's records, but only the log names the accounts.
sup_accounts = {}
for path in sorted(glob.glob(os.path.join(glob.escape(LOGS), 'reviewprs-*.log'))):
    try:
        txt = open(path, errors='replace').read()
    except Exception:
        continue
    m = re.search(r'^reviewprs mode=(\S+)\s+host=\S+\s+start=(\S+)', txt, re.M)
    if not m:
        continue
    sv = re.search(r'^supervisor run=(\S+)', txt, re.M)
    if sv:
        meta = {}
        cx = re.search(r'^codex account:  (\S+)  \(role \S+, home (.+)\)$', txt, re.M)
        if cx:
            meta['codex_account'], meta['codex_home'] = cx.groups()
        ac = re.search(r'claude account: (\S+)', txt)
        if ac and ac.group(1) != 'unknown':
            meta['account'] = ac.group(1)
        sup_accounts[os.path.basename(sv.group(1).rstrip('/'))] = meta
        continue  # the atomic summary owns this row and its usage
    mode, start = m.group(1), parse_iso(m.group(2))
    if not start or start < cutoff:
        continue

    r = dict(mode=mode, start=start, finish=None, elapsed=None, status='running',
             rc=None, turns=None, tin=0, tout=0, tcr=0, tcw=0, waited=None, prs=None)

    f = re.search(r'^reviewprs mode=\S+ rc=(\d+) elapsed=(\d+)m finish=(\S+)', txt, re.M)
    if f:
        r['rc'] = int(f.group(1)); r['elapsed'] = int(f.group(2))
        r['finish'] = parse_iso(f.group(3))
        r['status'] = 'ok' if r['rc'] == 0 else 'failed'
    # Every early exit prints "finish=<iso> status=<name>". Parse it for all of
    # them: a run left with finish=None is treated as still running, so its
    # window swallows whatever the next run does.
    ac = re.search(r'claude account: (\S+)', txt)
    if ac and ac.group(1) != 'unknown':
        r['account'] = ac.group(1)
    cx = re.search(r'^codex account:  (\S+)  \(role \S+, home (.+)\)$', txt, re.M)
    if cx:
        r['codex_account'], r['codex_home'] = cx.groups()
    fi_any = re.search(r'finish=(\S+) status=\S+', txt)
    if fi_any:
        r['finish'] = parse_iso(fi_any.group(1))
    if re.search(r'status=(accounts-busy|admission-paused|route-changed)\b', txt):
        # held off at admission: nothing started, nothing failed
        r['status'] = 'skipped'
        r['elapsed'] = 0
    elif 'status=skipped-locked' in txt:
        r['status'] = 'skipped'
        r['elapsed'] = 0
        fi = re.search(r'finish=(\S+) status=skipped-locked', txt)
        if fi: r['finish'] = parse_iso(fi.group(1))
    elif 'status=lock-timeout' in txt:
        r['status'] = 'lock-timeout'
    elif 'status=no-gh-auth' in txt:
        r['status'] = 'no-gh-auth'
    elif re.search(r'status=(preflight-failed|no-work-dir)\b', txt):
        r['status'] = re.search(r'status=(preflight-failed|no-work-dir)\b', txt).group(1)
        r['elapsed'] = 0
    elif re.search(r'status=wrong-\w+-account', txt):
        # the run refused rather than spend the wrong subscription. Matched by
        # shape, not by name: a refusal the dashboard does not recognise shows
        # as a run still going, with an elapsed time that climbs for ever.
        r['status'] = 'wrong-account'
        r['elapsed'] = 0
    elif 'status=deferred-no-quota' in txt:
        # every account the role may use was spent, so the run held its slot and
        # started nothing. Not a failure and not a lock skip: the work is still
        # waiting, and it is quota that is holding it up.
        r['status'] = 'deferred'
        r['elapsed'] = 0
    elif 'status=account-policy-error' in txt:
        r['status'] = 'account-policy'
        r['elapsed'] = 0
    elif 'status=quota-exhausted' in txt:
        r['status'] = 'quota'
        r['elapsed'] = 0
    elif 'hit your weekly limit' in txt or 'hit your usage limit' in txt:
        # runs from before the quota pre-flight existed
        r['status'] = 'quota'
        r['elapsed'] = 0

    acq = re.search(r'lock acquired at (\S+)', txt)
    if acq:
        a = parse_iso(acq.group(1))
        if a:
            r['acquired'] = a
            r['waited'] = int((a - start).total_seconds() // 60)
    elif r['finish'] is None and 'waiting up to' in txt:
        # Still behind the lock: it has run nothing. Saying "running" here, with
        # a duration counting from when the process started, describes a wait as
        # work - and the wait is what the next column is for.
        r['status'] = 'queued'
        r['waited'] = int((now - start).total_seconds() // 60)

    # result line, both old and new formats
    res = re.search(r'\|\s*----\s*\|\s*(\w+).*?turns=(\d+)', txt)
    if res: r['turns'] = int(res.group(2))
    tk = re.search(r'tokens:\s*in=(\d+)\s+out=(\d+)\s+cache_read=(\d+)\s+cache_write=(\d+)', txt)
    if tk:
        r['tin'], r['tout'], r['tcr'], r['tcw'] = (int(tk.group(i)) for i in (1, 2, 3, 4))

    fn = re.search(r'(\d+)\s+re-reviewed', txt)
    if fn: r['prs'] = int(fn.group(1))

    # A run killed mid-flight never reaches its own finish line, and no amount
    # of printing one covers that - the shell does not get there. Without an end
    # the row reads as running for ever and, worse, its token and quota window
    # is [start, now], so it takes credit for everything every later run spends:
    # a two-minute run that died on 2026-09-16 was still claiming 4.3B tokens
    # and 65% of a week three days later. A log nobody has written to is not a
    # run in progress; its last write is when it stopped.
    if r['finish'] is None:
        try:
            last = datetime.datetime.fromtimestamp(os.path.getmtime(path)).astimezone()
        except OSError:
            last = None
        # Waiting for the lock is silent, so a queued run looks identical to a
        # dead one until its own stated timeout has passed.
        grace = STALL_GRACE
        w = re.search(r'waiting up to (\d+)s for the run lock', txt)
        if w and 'lock acquired' not in txt:
            grace = datetime.timedelta(seconds=int(w.group(1))) + STALL_GRACE
        if last and now - last > grace and last > start:
            r['finish'] = last
            r['status'] = 'died'
            r['elapsed'] = int((last - start).total_seconds() // 60)

    runs.append(r)

# Supervisor runs: one row each from the run's own records, in the same
# shape as a wrapper log row. Their wrapper log is skipped above.
from review_dashboard import summaries                         # noqa: E402
DATA = os.environ.get('REVIEW_DATA', os.path.join(HOME, 'review', 'data'))
SUMMARIES = summaries(DATA)


def run_meta(sv):
    """The run's mode and creation time. The summary carries both; one written
    before it did is read from run.json, which costs loading the candidates'
    review inputs: megabytes for a run, and the page reads every run."""
    if sv.get('created'):
        return sv.get('mode'), sv['created']
    try:
        cfg = json.load(open(os.path.join(DATA, 'runs', sv['name'], 'run.json')))
    except Exception:
        return None, None
    return cfg.get('mode'), cfg.get('created')


RUN_META = {sv['name']: run_meta(sv) for sv in SUMMARIES}
for sv in SUMMARIES:
    mode, created = RUN_META[sv['name']]
    if not created:
        continue
    start = datetime.datetime.fromtimestamp(created).astimezone()
    if start < cutoff:
        continue
    beat = sv.get('heartbeat')
    last = datetime.datetime.fromtimestamp(beat).astimezone() if beat else None
    if sv.get('state') == 'complete':
        status, finish = 'ok', last
    elif sv['liveness'] == 'dead':
        status, finish = 'died', last
    else:
        status, finish = 'running', None
    usage = sv.get('usage', {})
    counts = sv.get('counts', {})
    # Passes that reached inference: a CLI session recorded usage, or one is
    # running now. One that waited out an account or permit never started;
    # one that died before its session (a failed worktree or submodule clone)
    # cost nothing either, and is counted apart. A second pass of a kind on
    # one PR is a retry.
    attempts = sv.get('attempts', [])
    ran = [a for a in attempts if a.get('sessions') or a.get('state') == 'running']
    early = [a for a in attempts if a not in ran and a.get('state') == 'terminal'
             and a.get('error') not in ('account deadline', 'permit deadline')]
    retried = len(ran) - len({(a.get('pr'), a.get('kind')) for a in ran})

    def spent(provider):
        total = 0
        for a in attempts:
            if a.get('provider') == provider:
                for used in (a.get('sessions') or {}).values():
                    total += sum(used.get(k, 0) for k in (
                        'input_tokens', 'output_tokens', 'cache_read_input_tokens',
                        'cache_creation_input_tokens'))
        return total
    runs.append(dict(
        mode=mode or sv['name'], start=start, finish=finish,
        elapsed=int((finish - start).total_seconds() // 60) if finish else None,
        status=status, rc=None, turns=None, passes=len(ran), retried=retried, early=len(early),
        own_claude=spent('claude'), own_codex=spent('codex'),
        tin=usage.get('input_tokens', 0), tout=usage.get('output_tokens', 0),
        tcr=usage.get('cache_read_input_tokens', 0) + usage.get('cached_input_tokens', 0),
        tcw=usage.get('cache_creation_input_tokens', 0), waited=None,
        prs=counts.get('accepted', 0), supervisor=True,
        in_review=sum(counts.get(k, 0) for k in ('claimed', 'reviewing', 'reconciling')), **sup_accounts.get(sv['name'], {})))

runs.sort(key=lambda r: r['start'], reverse=True)

# ------------------------------------------------- quotas, as recorded
# From $REVIEW_LOGS/quota.jsonl, written hourly by quota.py - not read live.
# This page is rebuilt every ten minutes, and asking an account for its quota
# starts the CLI: three of those per rebuild would contend with a run for the
# OAuth refresh, which is a failure this system has already had.
from quota import recorded                                     # noqa: E402

quotas = []
for q in recorded(LOGS).values():
    at = parse_iso(q.get('at') or '')
    q['age_min'] = int((now - at).total_seconds() // 60) if at else None
    quotas.append(q)
quotas.sort(key=lambda q: (q['tool'], os.path.basename(q['dir'])))

# ------------------------------------------------- codex weekly quota meter
# Each token_count event carries the live meter. window_minutes 10080 == weekly.
def read_quota(directory):
    quota, reset_epochs, plan = [], set(), None
    _codex_sessions = {}
    for _p in glob.glob(os.path.join(glob.escape(directory), 'sessions', '*', '*', '*',
                                     'rollout-*.jsonl')):
        _codex_sessions.setdefault(os.path.realpath(_p), _p)
    for rp in sorted(_codex_sessions.values()):
        try:
            mt = datetime.datetime.fromtimestamp(os.path.getmtime(rp)).astimezone()
        except Exception:
            continue
        if mt < cutoff:
            continue
        try:
            for line in open(rp, errors='replace'):
                if 'token_count' not in line or 'rate_limits' not in line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                p = d.get('payload') or d
                if p.get('type') != 'token_count':
                    continue
                rl = (p.get('info') or {}).get('rate_limits') or p.get('rate_limits') or {}
                plan = rl.get('plan_type') or plan
                for slot in ('primary', 'secondary'):
                    s = rl.get(slot) or {}
                    if s.get('window_minutes') == 10080 and s.get('used_percent') is not None:
                        ts = None
                        raw = d.get('timestamp')
                        if raw:
                            try:
                                ts = datetime.datetime.fromisoformat(
                                    raw.replace('Z', '+00:00')).astimezone()
                            except Exception:
                                ts = None
                        quota.append((ts or mt, float(s['used_percent']), s.get('resets_at')))
                        if s.get('resets_at'):
                            reset_epochs.add(s['resets_at'])
        except Exception:
            continue
    quota.sort(key=lambda x: x[0])
    return quota, reset_epochs, plan


def codex_identity(directory):
    try:
        return json.load(open(os.path.join(directory, 'auth.json')))['tokens']['account_id']
    except (OSError, ValueError, KeyError, TypeError):
        return None


# Publishing inherits the last run's environment. The headline must still name
# one stable role; historical rows instead use the account recorded by that run.
_codex_pick = role_dir('codex')
codex_quotas = {d: read_quota(d) for d in account_dirs('codex')}
quota, reset_epochs, plan = codex_quotas.get(_codex_pick, ([], set(), None))
quota_role = ('default: ' + os.path.basename(_codex_pick)) if _codex_pick else 'default: unavailable'


def quota_at(t, samples):
    """Weekly used_percent as of time t (latest sample at or before t)."""
    if not t:
        return None
    best = None
    for ts, pct, _r in samples:
        if ts <= t:
            best = pct
        else:
            break
    return best


for r in runs:
    end = r['finish'] or now
    directory = os.path.realpath(r['codex_home']) if r.get('codex_home') else None
    samples = []
    # A directory signed into a different account no longer proves ownership of
    # its old readings. Missing attribution stays blank rather than guessing.
    if directory in codex_quotas and codex_identity(directory) == r.get('codex_account'):
        samples = codex_quotas[directory][0]
    began = r.get('acquired') or r['start']
    a, b = ((None, None) if r['status'] == 'queued'
            else (quota_at(began, samples), quota_at(end, samples)))
    r['q_end'] = b
    r['q_delta'] = (b - a) if (a is not None and b is not None and b >= a) else None

cur_quota = quota[-1][1] if quota else None

# Burn rate. Group samples by which window they belong to - resets_at is the
# natural key, and is stable to within a few seconds - rather than trying to
# detect resets from the values. Concurrent Codex sessions report slightly
# different snapshots of the same meter, so the series jitters by a point or two
# and any "split on a decrease" heuristic shreds it; within a window the meter
# only really goes up, so take min->max across the window.
burn = None      # percentage points per day
windows = {}
for ts, pc, rst in quota:
    key = round(rst / 300.0) if rst else 0      # bucket to 5 minutes
    windows.setdefault(key, []).append((ts, pc))
best = None
for key, pts in windows.items():
    if len(pts) < 2:
        continue
    pts.sort()
    lo, hi = min(p[1] for p in pts), max(p[1] for p in pts)
    days = (pts[-1][0] - pts[0][0]).total_seconds() / 86400.0
    if days > 0.25 and hi > lo:
        rate = (hi - lo) / days
        if best is None or days > best[0]:
            best = (days, rate, key)
if best:
    burn = best[1]

reset_at = None
if reset_epochs:
    reset_at = datetime.datetime.fromtimestamp(max(reset_epochs)).astimezone()

# Projected usage when the current window closes, at the observed burn rate.
projected = None
if burn is not None and cur_quota is not None and reset_at:
    days_left = (reset_at - now).total_seconds() / 86400.0
    if days_left > 0:
        projected = cur_quota + burn * days_left

# ------------------------------------------------- claude token usage
# Claude exposes no quota meter, so tokens are the only real measure. The result
# line in the log counts the MAIN SESSION ONLY; a review run does most of its work
# in subagents, whose usage lives in separate transcripts. Scanning the transcripts
# picks those up - it is roughly an order of magnitude more than the result line.
#
# The weighted "effective" figure uses Anthropic's published price ratios relative
# to input tokens (output 5x, cache write 1.25x, cache read 0.1x). That is a
# documented proxy for how heavily each token type counts, NOT a quota reading.
W_IN, W_OUT, W_CW, W_CR = 1.0, 5.0, 1.25, 0.1
claude = []      # (timestamp, total_tokens, weighted)
_pats = [os.path.join(glob.escape(r), sub) for r in account_dirs('claude')
         for sub in ('projects/*/*.jsonl', 'projects/*/*/*.jsonl',
                     'projects/*/*/*/*.jsonl')]
_files = {}
for _p in _pats:
    for _f in glob.glob(os.path.expanduser(_p)):
        _files.setdefault(os.path.realpath(_f), _f)   # one entry per real file
_files = list(_files.values())
for f in _files:
    try:
        if datetime.datetime.fromtimestamp(os.path.getmtime(f)).astimezone() < cutoff:
            continue
    except Exception:
        continue
    try:
        fh = open(f, errors='replace')
    except Exception:
        continue
    for line in fh:
        if '"usage"' not in line:
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        u = (d.get('message') or {}).get('usage') or {}
        if not u:
            continue
        raw = d.get('timestamp')
        if not raw:
            continue
        try:
            t = datetime.datetime.fromisoformat(raw.replace('Z', '+00:00')).astimezone()
        except Exception:
            continue
        i = u.get('input_tokens', 0) or 0
        o = u.get('output_tokens', 0) or 0
        cr = u.get('cache_read_input_tokens', 0) or 0
        cw = u.get('cache_creation_input_tokens', 0) or 0
        claude.append((t, i + o + cr + cw, i * W_IN + o * W_OUT + cw * W_CW + cr * W_CR))
claude.sort(key=lambda x: x[0])

def claude_between(a, b):
    tot = wt = 0
    for t, n, w in claude:
        if a <= t <= b:
            tot += n; wt += w
    return tot, wt

for r in runs:
    # From the lock, not from the process. Runs are serialised by that lock, so
    # their working windows do not overlap - but a queued run's [start, now]
    # does overlap the run it is waiting for, and it was being credited with
    # that run's tokens: 15.7M against an rsync run that had executed nothing.
    if r['status'] == 'queued':
        r['ctok'], r['cwt'] = 0, 0
    elif r.get('supervisor'):
        # its own sessions: runs overlap now, and a time window credits each
        # with everything spent on the account meanwhile
        r['ctok'], r['cwt'] = r['own_claude'], 0
    else:
        r['ctok'], r['cwt'] = claude_between(r.get('acquired') or r['start'],
                                             r['finish'] or now)

week_ago = now - datetime.timedelta(days=7)
cl_week, cl_week_w = claude_between(week_ago, now)
cl_5h, _ = claude_between(now - datetime.timedelta(hours=5), now)
cl_per_day = None
if claude:
    span = (claude[-1][0] - claude[0][0]).total_seconds() / 86400.0
    if span > 0.5:
        cl_per_day = sum(c[1] for c in claude) / span

# Claude's REAL usage meter. `claude -p /usage` works headlessly and reports the
# actual session and weekly percentages, so claude-usage-probe.sh samples it
# before and after every run and hourly in between. No calibration required.
cl_pct = cl_session = cl_resets = cl_share = None
cl_hist = []
_uf = os.path.join(LOGS, 'claude-usage.jsonl')
try:
    for line in open(_uf, errors='replace'):
        try:
            rec = json.loads(line)
            t = datetime.datetime.fromisoformat(rec['at'])
        except Exception:
            continue
        if t >= cutoff:
            cl_hist.append((t, rec))
except Exception:
    pass
cl_hist.sort(key=lambda x: x[0])

# Readings carry the account they were taken from: rsync reviews run on a
# separate subscription with its own windows. Comparing across the two gives
# nonsense (a 1% rsync run read as +51%), so every lookup is per-account, and
# the headline figures use the account most of the work runs on.
def _acct(rec):
    return rec.get('account') or MAIN_ACCOUNT

_counts = {}
for _t, _rec in cl_hist:
    if _rec.get('account'):
        _counts[_rec['account']] = _counts.get(_rec['account'], 0) + 1
MAIN_ACCOUNT = max(_counts, key=_counts.get) if _counts else None

_main = [(t, rec) for t, rec in cl_hist if _acct(rec) == MAIN_ACCOUNT]
if _main:
    last = _main[-1][1]
    cl_pct = last.get('week_pct')
    cl_session = last.get('session_pct')
    cl_resets = last.get('week_resets')
    cl_share = last.get('reviewprs_share_pct')


def cl_week_at(t, account=None):
    """Weekly percentage for one account as of time t, nearest earlier sample."""
    want = account or MAIN_ACCOUNT
    best = None
    for ts, rec in cl_hist:
        if _acct(rec) != want:
            continue
        if ts <= t and rec.get('week_pct') is not None:
            best = rec['week_pct']
        elif ts > t:
            break
    return best


for r in runs:
    acct = r.get('account')
    a = cl_week_at(r['start'], acct)
    b = cl_week_at(r['finish'] or now, acct)
    r['cl_delta'] = (b - a) if (a is not None and b is not None and b >= a) else None


def share_overlaps(key, account, own):
    """The weekly meters are per account, so a window's rise is shared by the
    supervisor runs overlapping it, in proportion to each run's own tokens."""
    for r in runs:
        if not r.get('supervisor') or r.get(key) is None:
            continue
        end = r['finish'] or now
        peers = [o for o in runs if o.get('supervisor') and o.get(account) == r.get(account)
                 and o['start'] < end and (o['finish'] or now) > r['start']]
        total = sum(o.get(own, 0) for o in peers)
        if len(peers) > 1 and total:
            r[key] = r[key] * r.get(own, 0) / total


share_overlaps('cl_delta', 'account', 'own_claude')
share_overlaps('q_delta', 'codex_home', 'own_codex')

# Claude weekly burn, measured the same way as the Codex one.
cl_burn = None
if len(cl_hist) > 1:
    pts = [(t, rec['week_pct']) for t, rec in cl_hist
           if rec.get('week_pct') is not None and _acct(rec) == MAIN_ACCOUNT]
    segs, cur = [], []
    for t, pc in pts:
        if cur and pc < cur[-1][1] - 5:      # weekly reset
            segs.append(cur); cur = []
        cur.append((t, pc))
    if cur: segs.append(cur)
    bestseg = max(segs, key=len, default=None)
    if bestseg and len(bestseg) > 1:
        days = (bestseg[-1][0] - bestseg[0][0]).total_seconds() / 86400.0
        rise = max(p[1] for p in bestseg) - min(p[1] for p in bestseg)
        if days > 0.2 and rise > 0:
            cl_burn = rise / days

# ---------------------------------------------------------------- summary
by_mode = {}
for r in runs:
    m = by_mode.setdefault(r['mode'], dict(n=0, ok=0, skip=0, fail=0, mins=[], tok=0))
    m['n'] += 1
    if r['status'] == 'ok':
        m['ok'] += 1
        if r['elapsed'] is not None: m['mins'].append(r['elapsed'])
    elif r['status'] == 'skipped': m['skip'] += 1
    # a run still going, one still behind the lock, and one held off because
    # its accounts are spent have all failed at nothing
    elif r['status'] not in ('running', 'queued', 'deferred'): m['fail'] += 1
    m['tok'] += r['tin'] + r['tout'] + r['tcr'] + r['tcw']


def med(v):
    if not v: return None
    v = sorted(v); n = len(v)
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


def fmt_tok(n):
    if not n: return '&mdash;'
    for u, d in (('B', 1e9), ('M', 1e6), ('k', 1e3)):
        if n >= d: return '%.1f%s' % (n / d, u)
    return str(n)


# ------------------------------------------------- label coverage
# DevCallEU and AIReview never appear as their own run rows: they only ever run
# as sub-runs INSIDE an `all` sweep, which writes one combined log. So "which
# labels are actually being swept, and how recently" cannot be read from the run
# logs. The published reports are the ground truth - their manifest is exactly
# what the next run reads to decide what to skip.
import urllib.request
labels = []
# followups: the one followup page, updated in place by every followup sweep
for lab in ('DevCallTopic', 'DevCallEU', 'AIReview', 'followups'):
    url = PUBLIC_URL + '/DevCallReviews/%s/devcall_pr_reviews.html' % lab
    body = None
    try:
        # the page as its last confirmed upload left it, from the store;
        # fetched from the site only when there is no such copy
        from review_render import served_copy
        from review_store import Store
        local = served_copy(Store(DATA), 'page:review/DevCallReviews/%s/devcall_pr_reviews.html' % lab)
        body = local.decode('utf-8', 'replace') if local is not None else None
    except Exception:
        body = None
    if body is None:
        try:
            with urllib.request.urlopen(url, timeout=20) as fh:
                body = fh.read().decode('utf-8', 'replace')
        except Exception:
            labels.append((lab, None, None, None, None, None, None))
            continue
    m = re.search(r'reviewprs-manifest v1[^>]*generated="([^"]*)"', body)
    gen = m.group(1) if m else None
    m = re.search(r'followup="([^"]*)"', body)
    fup = m.group(1) if m else None
    h = re.search(r'heads="([^"]*)"', body)
    npr = len(h.group(1).split()) if h else None
    # exactly one verdict badge per PR section meta line
    a = len(re.findall(r'Verdict: <span class="v-approve"', body))
    c = len(re.findall(r'Verdict: <span class="v-comment"', body))
    rc = len(re.findall(r'Verdict: <span class="v-request"', body))
    labels.append((lab, gen, fup, npr, a, c, rc))

def _mask(ident):
    """Enough to confirm which account a row is, not enough to reuse.

    This page is published. An account id or an address is not a credential,
    but it is a stable identifier, and printing one beside the hour its quota
    returns is more than a dashboard needs to say. The directory name in the
    Account column already says which account this is; `review-auth.sh status`
    on the box gives the whole thing when something needs diagnosing.
    """
    if not ident:
        return None
    if "@" in ident:
        local, _, domain = ident.partition("@")
        return "%s&hellip;%s@%s" % (local[0], local[-1], domain) if len(local) > 2 \
            else "&hellip;@%s" % domain
    return "%s&hellip;" % ident[:8] if len(ident) > 8 else ident


ROLLOVER_NAMES = {'session': '5h', 'weekly_all': 'weekly'}


def _rollover(q):
    """Each window that gates work and when it resets, soonest first, as
    local times: a Claude account has a five-hour and a weekly window and
    either can be the one that stops work."""
    when = []
    for w in q.get('windows') or []:
        if w.get('scoped') or not w.get('resets_at'):
            continue
        t = parse_iso(w['resets_at'])
        if t:
            when.append((t, w.get('kind') or '?'))
    if not when:
        return '&mdash;'
    lines = []
    for t, kind in sorted(when):
        hours = (t - now).total_seconds() / 3600.0
        # The CLIs report these in UTC while every other time on this page is
        # the box's own, written by `date -Is`. Rendering one column in
        # another zone reads as a wrong answer rather than a different one.
        lines.append('%s%s <span class="sub">(%s)</span>' % (
            '%s ' % html.escape(ROLLOVER_NAMES.get(kind, kind)) if len(when) > 1 else '',
            t.astimezone().strftime('%a %d %b %H:%M'),
            'now' if hours < 0 else ('%.0fh' % hours if hours < 48 else '%.0fd' % (hours / 24))))
    return '<br>'.join(lines)


def _age(seconds):
    if seconds is None:
        return '&mdash;'
    m = seconds / 60.0
    return '%.0fm' % m if m < 120 else ('%.0fh' % (m / 60) if m < 48 * 60 else '%.0fd' % (m / 1440))


# How long the page may spend reading the outbox, and again on the journals:
# publish-runs-page.sh kills a build that takes 300 s in all.
QUEUE_SECONDS = float(os.environ.get('REVIEW_QUEUE_SECONDS') or 60)
OUTBOX = []


def outbox():
    """Each outbox entry with when it was created, without the large fields,
    and how many files there was no time to read. Read once for the page."""
    if not OUTBOX:
        from review_store import Store
        deadline = time.monotonic() + QUEUE_SECONDS
        entries, seen, unread = [], set(), 0
        for path, e, _ in Store(DATA).outbox():
            if seen and time.monotonic() >= deadline:
                # this one at least, even if a drain has removed it since
                unread = len({n for n in os.listdir(path.parent) if n.endswith('.json')} - seen) or 1
                break
            seen.add(path.name)
            if isinstance(e, dict):
                created = e.get('created')
                try:
                    # created is fixed; mtime moves with every retry
                    entries.append((e, created if isinstance(created, (int, float)) and created
                                    else path.stat().st_mtime))
                except OSError:
                    pass                # removed by a drain mid-read
        OUTBOX.append((entries, unread))
    return OUTBOX[0]


def queue_rows():
    """Work waiting anywhere in the store: the outbox by kind, journalled
    page operations not yet fanned out, and PRs and passes inside live runs."""
    from review_store import Store
    settled_states = Store.SETTLED
    t = time.time()
    rows = []
    entries, unread = outbox()
    deadline = time.monotonic() + QUEUE_SECONDS
    unchecked = 0
    receipts = {}
    store = Store(DATA)
    store.LEDGER_TIMEOUT = 2            # not a delivery's minute, for each lookup

    def receipt(dep):
        """The receipt's state, or None without one."""
        if dep not in receipts:
            if time.monotonic() >= deadline:
                raise TimeoutError
            try:
                found = store.receipt_of(dep)
                receipts[dep] = None if found is None else found.get('state') or ''
            except Exception as error:      # unknown, which is not absent
                raise TimeoutError from error
        return receipts[dep]

    kinds = {}
    for e, created in entries:
        k = kinds.setdefault(e.get('kind', '?'), dict(n=0, ready=0, waiting=0, retrying=0, failing=0, oldest=None, error=''))
        k['n'] += 1
        # failed five times or more: pages and board rows still retry, at most
        # hourly; GitHub writes wait for a human
        if e.get('failures', 0) >= 5:
            k['failing'] += 1
            k['error'] = k['error'] or str(e.get('error') or '')
        elif e.get('next_attempt', 0) > t:
            k['retrying'] += 1
            k['error'] = k['error'] or str(e.get('error') or '')
        else:
            try:
                k['ready' if all(receipt(d) in settled_states for d in e.get('dependencies', [])) else 'waiting'] += 1
            except TimeoutError:
                unchecked += 1
        k['oldest'] = max(k['oldest'] or 0, t - created)
    order = ['projection', 'publish', 'comment', 'note', 'annotation', 'deprecate', 'board']
    total = dict(n=0, ready=0, waiting=0, retrying=0, failing=0, oldest=None)
    for name in sorted(kinds, key=lambda x: (order.index(x) if x in order else 99, x)):
        k = kinds[name]
        for f in ('n', 'ready', 'waiting', 'retrying', 'failing'):
            total[f] += k[f]
        total['oldest'] = max(total['oldest'] or 0, k['oldest'])
        rows.append(('outbox: %s' % name, k, k['error']))
    total['n'] += unread
    total['unread'] = unread
    rows.insert(0, ('outbox (all)', total, ', '.join(
        ['%d not read in time' % unread] * bool(unread)
        + ['%d of unknown readiness' % unchecked] * bool(unchecked)) or ('' if entries else 'empty')))

    # a drain may have receipted and removed entries since they were looked up
    receipts = {k: v for k, v in receipts.items() if v is not None}
    ops, oldest = 0, None
    journals = glob.glob(os.path.join(DATA, 'operations', '*.json'))
    unexamined = 0
    for i, path in enumerate(journals):
        if time.monotonic() >= deadline:
            unexamined += len(journals) - i
            break
        try:
            op = json.load(open(path))
            mtime = os.path.getmtime(path)
        except Exception:
            continue
        try:
            fanned = all(os.path.exists(os.path.join(DATA, 'outbox', i['id'] + '.json')) or receipt(i['id']) is not None
                         for i in op.get('intents', []))
        except TimeoutError:
            unexamined += 1
            continue
        if not fanned:
            ops += 1
            oldest = max(oldest or 0, t - mtime)
    rows.append(('page operations not yet in the outbox', dict(n=ops, oldest=oldest),
                 '%d not examined' % unexamined if unexamined
                 else 'fanned out by the next drain\'s recovery' if ops else ''))

    pending = review = passes = 0
    live = [sv for sv in SUMMARIES if sv.get('liveness') == 'live' and sv.get('state') != 'complete']
    for sv in live:
        c = sv.get('counts', {})
        pending += c.get('pending', 0)
        review += sum(c.get(x, 0) for x in ('claimed', 'reviewing', 'reconciling'))
        passes += sum(1 for a in sv.get('attempts', [])
                      if a.get('liveness') == 'live' and a.get('state') not in ('terminal', 'done', 'failed', 'starved'))
    names = ', '.join(sv['name'].rsplit('-', 1)[0] for sv in live)
    rows.append(('PRs waiting for admission', dict(n=pending), names))
    rows.append(('PRs in review', dict(n=review), ''))
    rows.append(('AI passes in progress', dict(n=passes), ''))

    try:
        last = json.load(open(os.path.join(DATA, 'drain-last.json')))
        rows.append(('drainer last finished', dict(n=last.get('owed', 0), oldest=t - last['at']),
                     'controllers only enqueue; every delivery waits for it'))
    except Exception:
        rows.append(('drainer last finished', dict(n=0), 'no record yet'))
    gc = None
    try:
        gc = json.load(open(os.path.join(DATA, 'gc', 'last.json')))
    except Exception:
        pass
    if gc and gc.get('areas'):
        files = sum(a['files'] for a in gc['areas'].values())
        waste = sum(a['files'] for k, a in gc['areas'].items() if k in ('litter', 'legacy'))
        rows.append(('store files (last GC)', dict(n=files, oldest=t - gc['at']),
                     '%s; %d files of agent litter and retired work dirs' % (gc.get('summary', ''), waste)))
    out = []
    for name, k, note in rows:
        cell = lambda f: ('<td data-sort="%d">%d</td>' % (k[f], k[f])) if f in k else '<td data-sort="-1">&mdash;</td>'
        bad = k.get('failing') or k.get('unread') or (k.get('n') and name.startswith('outbox') and (k.get('oldest') or 0) > 3600) \
            or (name.startswith('store files') and k['n'] > 1000000) \
            or (name.startswith('drainer') and (k.get('oldest') or 0) > 600)
        out.append('<tr%s><td>%s</td>%s%s%s%s%s<td data-sort="%d">%s</td><td class="wrap"><span class="sub">%s</span></td></tr>' % (
            ' class="bad"' if bad else '', html.escape(name), cell('n'), cell('ready'), cell('waiting'),
            cell('retrying'), cell('failing'), k.get('oldest') or 0,
            _age(k.get('oldest')) if k.get('n') or k.get('oldest') else '&mdash;', html.escape(note[:90])))
    return out


def stopped_writes():
    """GitHub writes that failed five times: nothing retries them, and an
    uncertain comment among them holds every newer one for its PR."""
    from review_store import Store
    t = time.time()
    stopped, others = [], {}
    entries, unread = outbox()
    for e, _ in entries:
        if not isinstance(e.get('pr'), str):
            continue
        others[e['pr']] = others.get(e['pr'], 0) + 1
        try:
            if Store.given_up(e):
                stopped.append(e)
        except TypeError:
            continue                    # a malformed entry; the drain reports it
    missing = ('<p class="sub">%d outbox entries were not read in time: stopped GitHub writes '
               'may be missing here.</p>' % unread) if unread else ''
    if not stopped:
        return missing
    rows = []
    for e in sorted(stopped, key=lambda e: e['created'] if isinstance(e.get('created'), (int, float)) else 0):
        pr = str(e.get('pr', ''))
        m = re.fullmatch(r'pr:([^/#]+)/([^/#]+)#(\d+)', pr)
        link = ('<a href="https://github.com/%s/%s/pull/%s">%s</a>' % (
            html.escape(m[1]), html.escape(m[2]), m[3], html.escape(pr[3:]))) if m else html.escape(pr)
        age = t - e['created'] if isinstance(e.get('created'), (int, float)) else None
        rows.append('<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%d</td><td>%s</td>'
                    '<td class="wrap"><span class="sub">%s</span></td><td><code>%s</code></td></tr>' % (
                        link, html.escape(str(e.get('kind'))), html.escape(str(e.get('generation'))),
                        html.escape(str(e.get('state'))), others.get(e.get('pr'), 1) - 1, _age(age),
                        html.escape(str(e.get('error') or '')[:90]), html.escape(str(e.get('id')))))
    return missing + ('<div class="note"><strong>GitHub writes stopped for a human.</strong> Each of these failed '
            'five times and is not retried, and the PR\'s other outbox entries may be waiting on it. '
            'Fix the cause, then on the box run <code>review-retry.py --data &quot;$REVIEW_DATA&quot; '
            '&lt;entry&gt;</code>; an uncertain comment is checked against the thread before any '
            'repost.<div class="scroll"><table class="sortable"><thead><tr><th>PR</th>'
            '<th>Kind</th><th>Gen</th><th>State</th><th>Others waiting</th><th>Created</th><th>Error</th>'
            '<th>Entry</th></tr></thead><tbody>%s</tbody></table></div></div>' % '\n'.join(rows))


try:
    stopped = stopped_writes()
except Exception as error:                 # the page must still build
    stopped = '<p class="sub">stopped writes unreadable: %s</p>' % html.escape(str(error)[:120])

try:
    queue = queue_rows()
except Exception as error:                 # the page must still build
    queue = ['<tr><td colspan="8">queues unreadable: %s</td></tr>' % html.escape(str(error)[:120])]

qrows = []
for q in quotas:
    free = q.get('free_pct')
    # an account with no figure is not an account with quota: say which it is
    if q.get('error'):
        detail = '<span class="sub">%s</span>' % html.escape(str(q['error'])[:80])
    else:
        detail = ' '.join(
            '%s&nbsp;%s%%%s' % (html.escape(w.get('kind') or '?'), w.get('used_pct'),
                                '*' if w.get('scoped') else '')
            for w in q.get('windows') or []) or '&mdash;'
    age = q.get('age_min')
    qrows.append(
        '<tr><td>%s</td><td>%s</td><td>%s</td>'
        '<td data-sort="%s" class="%s">%s</td><td>%s</td><td>%s</td>'
        '<td data-sort="%s">%s</td></tr>' % (
            html.escape(q.get('tool') or '?'),
            html.escape(os.path.basename(q.get('dir') or '?')),
            _mask(html.escape(q.get('account'))) if q.get('account') else '&mdash;',
            -1 if free is None else free,
            '' if free is None or free > 5 else 'bad',
            '&mdash;' if free is None else '%.0f%%' % free,
            detail, _rollover(q),
            -1 if age is None else age,
            '&mdash;' if age is None else ('%dm ago' % age if age < 120
                                           else '%.0fh ago' % (age / 60.0))))
if not qrows:
    qrows.append('<tr><td colspan="7">no readings yet - quota.py --record '
                 'writes them hourly</td></tr>')

lrows = []
for lab, gen, fup, npr, a, c, rc in labels:
    if gen is None:
        lrows.append('<tr><td>%s</td><td colspan="4">unreachable</td></tr>' % lab)
        continue
    stamp = (html.escape(gen) or '&mdash;') + (' <span class="muted">+ followup %s</span>' % html.escape(fup) if fup else '')
    # This page is served from DevCallReviews/, not the site root: a link
    # starting with / left the Tools/APReview prefix out.
    link = ((PUBLIC_URL + '/DevCallReviews/') if PUBLIC_URL else '') + '%s/devcall_pr_reviews.html' % lab
    lrows.append('<tr><td><a href="%s">%s</a></td>'
                 '<td>%s</td><td>%s</td><td>%s</td>'
                 '<td>%d / %d / %d</td></tr>' % (
                     html.escape(link, quote=True), lab, stamp, npr if npr is not None else '?',
                     'sub-run of <code>all</code>' if lab not in ('DevCallTopic', 'followups') else
                     'sub-run of <code>all</code> + manual' if lab == 'DevCallTopic' else
                     '<code>followup</code> + sub-run of <code>all</code>',
                     a, c, rc))

BADGE = {'ok': 'b-ok', 'skipped': 'b-skip', 'running': 'b-run', 'quota': 'b-quota',
         'failed': 'b-fail', 'lock-timeout': 'b-fail', 'no-gh-auth': 'b-fail',
         'wrong-account': 'b-fail', 'preflight-failed': 'b-fail', 'no-work-dir': 'b-fail',
         'died': 'b-fail', 'queued': 'b-skip', 'deferred': 'b-quota',
         'account-policy': 'b-fail'}

rows = []
for r in runs:
    tot = r['ctok'] or (r['tin'] + r['tout'] + r['tcr'] + r['tcw'])
    rows.append(
        '<tr>'
        '<td data-sort="%d">%s</td>'
        '<td class="wrap">%s</td>'
        '<td data-sort="%s">%s</td>'
        '<td data-sort="%s">%s</td>'
        '<td data-sort="%d" class="wrap">%s</td>'
        '<td data-sort="%s" class="wrap">%s</td>'
        '<td data-sort="%s">%s</td>'
        '<td data-sort="%s">%s</td>'
        '<td data-sort="%s">%s</td>'
        '</tr>' % (
            int(r['start'].timestamp()), r['start'].strftime('%d %b %H:%M'),
            html.escape(r['mode']),
            r['elapsed'] if r['elapsed'] is not None else (
                int((now - r['start']).total_seconds() // 60) if r['status'] == 'running' else -1),
            # a legacy run queued on the old global lock shows its wait here,
            # now that the lock wait column has gone
            ('%dm waiting' % r['waited']) if r['status'] == 'queued' and r.get('waited') else (
            ('%dm' % r['elapsed']) if r['elapsed'] is not None else (
                ('%dm so far' % int((now - r['start']).total_seconds() // 60))
                if r['status'] == 'running' else '&mdash;')),
            {'ok': 0, 'running': 1, 'skipped': 2, 'quota': 3}.get(r['status'], 4), 
            '<span class="badge %s">%s</span>' % (BADGE.get(r['status'], 'b-fail'), r['status']),
            r['prs'] if r['prs'] is not None else -1,
            # PRs part way through show under the count, as Passes does, so
            # the two columns agree while a run is still going
            ('%d%s' % (r['prs'], '<br><span class="sub">+%d in review</span>' % r['in_review']
                       if r.get('in_review') else '')) if r['prs'] is not None else '&mdash;',
            r.get('passes', -1) if r.get('passes') is not None else -1,
            # the count, with any retries and early failures in small print on
            # a second line: on one line this cell widened the whole table
            ('%d%s' % (r['passes'], ('<br><span class="sub">%s</span>' % ', '.join(
                x for x in ('%d retried' % r['retried'] if r.get('retried') else '',
                            '%d failed early' % r['early'] if r.get('early') else '') if x))
                if (r.get('retried') or r.get('early')) else ''))
            if r.get('passes') is not None else '&mdash;',
            tot or -1, fmt_tok(tot),
            ('%.1f' % r['cl_delta']) if r['cl_delta'] is not None else -1,
            ('+%d%%' % r['cl_delta']) if r['cl_delta'] else '&mdash;',
            ('%.1f' % r['q_delta']) if r['q_delta'] is not None else -1,
            ('+%.1f%%' % r['q_delta']) if r['q_delta'] is not None else '&mdash;',
        ))

srows = []
for mode in sorted(by_mode, key=lambda m: -by_mode[m]['n']):
    m = by_mode[mode]
    mm = med(m['mins'])
    srows.append('<tr><td>%s</td><td>%d</td><td>%d</td><td>%d</td><td>%d</td>'
                 '<td>%s</td><td>%s</td><td>%s</td></tr>' % (
        html.escape(mode), m['n'], m['ok'], m['skip'], m['fail'],
        ('%dm' % mm) if mm is not None else '&mdash;',
        ('%dm' % max(m['mins'])) if m['mins'] else '&mdash;',
        fmt_tok(m['tok'])))

# ------------------------------------------------- pass context
# From each finished pass's context.json (review_context.py): how large its
# context grew and how many model requests re-read it. A pass with no
# record, or whose logs could not be read, is counted as unknown.
def quant(v, q):
    v = sorted(v)
    return v[int((len(v) - 1) * q)] if v else None


passctx = {}
for sv in SUMMARIES:
    created = RUN_META[sv['name']][1]
    if not created or datetime.datetime.fromtimestamp(created).astimezone() < cutoff:
        continue
    for a in sv.get('attempts', []):
        # every pass whose guardian ran, as the baseline counts them: one
        # that died before its final usage record is unknown, not absent
        if not a.get('pid') or (a.get('state') != 'terminal' and a.get('liveness') != 'dead'):
            continue
        key = '%s %s' % (a.get('provider', '?'), a.get('kind', '?'))
        passctx.setdefault(key, []).append(a.get('context'))


def tokn(n):
    return fmt_tok(n) if n is not None else '&mdash;'


from review_context import known as ctx_known, readback as ctx_readback   # noqa: E402
crows = []
for key in sorted(passctx):
    recs = passctx[key]
    good = [c for c in recs if ctx_known(c)]
    def col(field, q):
        return quant([c[field] for c in good], q)
    crows.append('<tr><td>%s</td><td>%d</td><td>%d</td><td>%s / %s</td><td>%s</td>'
                 '<td>%s / %s / %s</td><td>%s</td><td>%s</td></tr>' % (
        html.escape(key), len(recs), len(recs) - len(good),
        col('requests', .5) if good else '&mdash;', col('requests', .9) if good else '&mdash;',
        tokn(col('peak_input', .5)), tokn(col('sum_input', .5)), tokn(col('sum_input', .9)),
        tokn(col('sum_input', .95)), tokn(col('tool_output_chars', .5)),
        tokn(sum(ctx_readback(c) for c in good)) if good else '&mdash;'))

qline = ('<strong>%.1f%%</strong> of the weekly window used' % cur_quota) if cur_quota is not None \
        else 'no sample available'

doc = """<!doctype html>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>reviewprs runs &mdash; __BOX__</title>
<style>
:root{--bg:#f7f8fa;--panel:#fff;--ink:#16191d;--muted:#5b6570;--line:#dfe3e8;
--ok:#0f7b3d;--warn:#a15c00;--bad:#b3261e;--run:#1d4ed8;--code:#f0f2f5}
@media (prefers-color-scheme:dark){:root{--bg:#14171a;--panel:#1c2024;--ink:#e6e9ec;
--muted:#9aa4ad;--line:#2c3238;--ok:#4ec97f;--warn:#e0a53d;--bad:#f2837a;--run:#7aa2f7;--code:#23282d}}
*{box-sizing:border-box}body{margin:0;padding:24px;background:var(--bg);color:var(--ink);
font:14px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
.wrap{max-width:1180px;margin:0 auto}
h1{font-size:20px;margin:0 0 4px}h2{font-size:15px;margin:28px 0 8px;color:var(--muted);
text-transform:uppercase;letter-spacing:.04em}
.sub{color:var(--muted);margin:0 0 18px}
.cards{display:flex;flex-wrap:wrap;gap:12px;margin:16px 0}
.card{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:12px 16px;min-width:150px}
.card .k{color:var(--muted);font-size:12px}.card .v{font-size:20px;font-weight:600;margin-top:2px}
table{width:100%;border-collapse:collapse;background:var(--panel);border:1px solid var(--line);
border-radius:8px;overflow:hidden}
th,td{text-align:left;padding:7px 10px;border-bottom:1px solid var(--line);white-space:nowrap}
th{background:var(--code);font-weight:600;cursor:pointer;user-select:none}
th::after{content:"\\2195";opacity:.35;margin-left:5px;font-size:11px}
th[aria-sort=ascending]::after{content:"\\25B2";opacity:1}
th[aria-sort=descending]::after{content:"\\25BC";opacity:1}
tr:last-child td{border-bottom:0}
td .sub{font-size:12px;margin:0}
td.wrap{white-space:normal}
table.runs th{white-space:normal}
.badge{padding:1px 7px;border-radius:10px;font-size:12px;font-weight:600}
/* an account at or below the threshold a run would ask for */
td.bad,tr.bad td{color:#b42318;font-weight:600}
.b-ok{background:rgba(15,123,61,.14);color:var(--ok)}
.b-skip{background:rgba(161,92,0,.14);color:var(--warn)}
.b-run{background:rgba(29,78,216,.14);color:var(--run)}
.b-fail{background:rgba(179,38,30,.14);color:var(--bad)}
.b-quota{background:rgba(161,92,0,.22);color:var(--warn);font-weight:700}
.muted{color:var(--muted);font-weight:400}
.note{background:var(--panel);border:1px solid var(--line);border-left:3px solid var(--warn);
border-radius:6px;padding:10px 14px;margin:14px 0;color:var(--muted)}
.scroll{overflow-x:auto}code{background:var(--code);padding:1px 5px;border-radius:4px}
</style>
<div class="wrap">
<h1>reviewprs runs &mdash; __BOX__</h1>
<p class="sub">Last __DAYS__ days &middot; generated __GEN__ &middot; regenerated after every run</p>

<div class="cards">
  <div class="card"><div class="k">Runs (__DAYS__d)</div><div class="v">__NRUNS__</div></div>
  <div class="card"><div class="k">Completed</div><div class="v">__NOK__</div></div>
  <div class="card"><div class="k">Skipped (lock)</div><div class="v">__NSKIP__</div></div>
  <div class="card"><div class="k">Failed</div><div class="v">__NFAIL__</div></div>
  <div class="card"><div class="k">Blocked on quota</div><div class="v">__NQUOTA__</div></div>
  <div class="card"><div class="k">Claude week__CLRESET__</div><div class="v">__CLPCT__</div></div>
  <div class="card"><div class="k">Claude session</div><div class="v">__CLSESS__</div></div>
  <div class="card"><div class="k">Claude burn rate</div><div class="v">__CLBURN__</div></div>
  <div class="card"><div class="k">Claude tokens (7d)</div><div class="v">__CLWEEK__</div></div>
  <div class="card"><div class="k">Codex weekly quota__PLAN__<br>__CODEX_ROLE__</div><div class="v">__QUOTA__</div></div>
  <div class="card"><div class="k">Codex burn rate</div><div class="v">__BURN__</div></div>
  <div class="card"><div class="k">At reset (__RESET__)</div><div class="v">__PROJ__</div></div>
</div>

<h2>Quotas</h2>
<p class="sub">What each account has left, and when it rolls over. Recorded hourly
by <code>quota.py</code> from the tools&#39; own meters, not read when this page is
built. <em>Free</em> is the least remaining of the windows that gate ordinary work;
a per-model window is shown but does not count towards it.</p>
<div class="scroll"><table class="sortable">
<thead><tr><th>Tool</th><th>Account</th><th>Signed in as</th><th>Free</th>
<th>Windows</th><th>Rolls over</th><th>Reading</th></tr></thead>
<tbody>__QROWS__</tbody></table></div>

<h2>Queues</h2>
<p class="sub">Work waiting in the review store when this page was built. The outbox
holds page updates, comments, annotations and board syncs; <em>Waiting</em> entries
need another delivery first, <em>Retrying</em> ones failed and back off, and an
entry that has failed five times or more is <em>Failing</em>: page updates and board
syncs keep retrying, at most hourly; comments, notes and deprecations stop until
someone looks at them, and are listed under the table.</p>
<div class="scroll"><table class="sortable">
<thead><tr><th>Queue</th><th>Items</th><th>Ready</th><th>Waiting</th><th>Retrying</th>
<th>Failing</th><th>Oldest</th><th>Note</th></tr></thead>
<tbody>__QUEUES__</tbody></table></div>
__STOPPED__

<h2>Label coverage</h2>
<p class="sub">Only <code>followup</code>, <code>all</code> and <code>rsync</code> appear as run rows.
The three labels are swept <em>inside</em> each <code>all</code> run, which writes one combined log,
so their state is read from the published reports instead.</p>
<div class="scroll"><table class="sortable">
<thead><tr><th>Label</th><th>Report generated</th><th>PRs</th><th>Swept by</th>
<th>APPROVE / COMMENT / REQUEST</th></tr></thead>
<tbody>__LROWS__</tbody></table></div>

<h2>By run type</h2>
<div class="scroll"><table class="sortable">
<thead><tr><th>Mode</th><th>Runs</th><th>OK</th><th>Skipped</th><th>Failed</th>
<th>Median</th><th>Longest</th><th>Tokens</th></tr></thead>
<tbody>__SROWS__</tbody></table></div>

<h2>Pass context</h2>
<p class="sub">Per pass kind over the runs shown: model requests, the largest context one
request sent, and the context summed over all requests, which is what each pass re-reads.
Tool output is what commands returned into context; read-back is saved oversized output
read again. Unknown: no record, or logs that could not be read.</p>
<div class="scroll"><table class="sortable">
<thead><tr><th>Pass</th><th>Passes</th><th>Unknown</th><th>Requests p50 / p90</th>
<th>Peak context p50</th><th>Summed context p50 / p90 / p95</th><th>Tool output chars p50</th>
<th>Read-back chars</th></tr></thead>
<tbody>__CROWS__</tbody></table></div>

<h2>Runs</h2>
<div class="scroll"><table class="runs sortable">
<thead><tr><th>Started</th><th>Mode</th><th>Duration</th><th>Status</th>
<th>PRs</th><th>Passes</th><th>Claude tokens</th><th>Claude wk &Delta;</th><th>Codex wk &Delta;</th></tr></thead>
<tbody>__ROWS__</tbody></table></div>

<div class="note">
<strong>About the quota columns.</strong> The Codex figure is real: the CLI records its own
rate-limit meter (<code>used_percent</code> for the 10080-minute weekly window) in every session
rollout. The card follows the default role; each <em>Codex weekly &Delta;</em> uses the
account and home recorded in that run. Runs without matching account records have no delta.
<strong>Both figures are now real measurements.</strong> Codex records its own rate-limit meter
(<code>used_percent</code>, 10080-minute weekly window) in every session rollout. Claude's
<code>/usage</code> works headlessly, so <code>claude-usage-probe.sh</code> reads the true session
and weekly percentages before and after every run, and hourly in between &mdash; the
<em>&Delta;</em> columns are the difference the run itself made, not an estimate.
<br><br>
<em>Claude tokens</em> is taken from the session transcripts <strong>including every subagent</strong>.
That matters: the <code>result</code> line in the log counts only the main session, which understates
a review run by roughly an order of magnitude, since most of the work happens in subagents. A run's
<code>api-equiv $</code> figure in the logs is list-price arithmetic &mdash; not a charge, and not
plan usage.</div>
</div>
<script>
document.querySelectorAll('table.sortable').forEach(function(t){
  var tb=t.tBodies[0], coll=new Intl.Collator(undefined,{numeric:true});
  Array.prototype.forEach.call(t.tHead.rows[0].cells,function(th,i){
    th.tabIndex=0; th.setAttribute('role','button');
    function key(tr){var c=tr.cells[i];return c.dataset.sort!==undefined?c.dataset.sort:c.textContent.trim();}
    function go(){
      var asc=th.getAttribute('aria-sort')!=='ascending';
      Array.prototype.forEach.call(t.tHead.rows[0].cells,function(o){o.removeAttribute('aria-sort');});
      th.setAttribute('aria-sort',asc?'ascending':'descending');
      var rows=Array.prototype.slice.call(tb.rows);
      rows.forEach(function(r,n){r._i=n;});
      rows.sort(function(a,b){
        var x=key(a),y=key(b),nx=parseFloat(x),ny=parseFloat(y),d;
        if(!isNaN(nx)&&!isNaN(ny)&&x.trim()!==''&&y.trim()!=='') d=nx-ny; else d=coll.compare(x,y);
        return (d||a._i-b._i)*(asc?1:-1);
      });
      rows.forEach(function(r){tb.appendChild(r);});
    }
    th.addEventListener('click',go);
    th.addEventListener('keydown',function(e){if(e.key==='Enter'||e.key===' '){e.preventDefault();go();}});
  });
});
</script>
"""

nok = sum(1 for r in runs if r['status'] == 'ok')
nskip = sum(1 for r in runs if r['status'] == 'skipped')
nfail = sum(1 for r in runs if r['status'] in ('failed', 'lock-timeout', 'no-gh-auth',
                                               'wrong-account', 'preflight-failed',
                                               'no-work-dir', 'account-policy'))
nquota = sum(1 for r in runs if r['status'] in ('quota', 'deferred'))

doc = (doc.replace('__DAYS__', str(DAYS))
          .replace('__GEN__', now.strftime('%a %d %b %Y %H:%M %Z'))
          .replace('__NRUNS__', str(len(runs)))
          .replace('__NOK__', str(nok))
          .replace('__NSKIP__', str(nskip))
          .replace('__NFAIL__', str(nfail))
          .replace('__NQUOTA__', str(nquota))
          .replace('__CODEX_ROLE__', html.escape(quota_role))
          .replace('__PLAN__', (' (%s)' % html.escape(plan)) if plan else '')
          .replace('__CLPCT__', ('%d%%' % cl_pct) if cl_pct is not None else '&mdash;')
          .replace('__CLSESS__', ('%d%%' % cl_session) if cl_session is not None else '&mdash;')
          .replace('__CLBURN__', ('%.1f%%/day' % cl_burn) if cl_burn is not None else '&mdash;')
          .replace('__CLRESET__', (' (resets %s)' % html.escape(cl_resets)) if cl_resets else '')
          .replace('__CLWEEK__', fmt_tok(cl_week))
          .replace('__QUOTA__', ('%.0f%%' % cur_quota) if cur_quota is not None else '&mdash;')
          .replace('__BURN__', ('%.1f%%/day' % burn) if burn is not None else '&mdash;')
          .replace('__RESET__', reset_at.strftime('%a %d %b') if reset_at else '?')
          .replace('__PROJ__', ('~%.0f%%' % projected) if projected is not None else '&mdash;')
          .replace('__QROWS__', '\n'.join(qrows))
          .replace('__QUEUES__', '\n'.join(queue))
          .replace('__STOPPED__', stopped)
          .replace('__LROWS__', '\n'.join(lrows))
          .replace('__SROWS__', '\n'.join(srows))
          .replace('__CROWS__', '\n'.join(crows))
          .replace('__ROWS__', '\n'.join(rows))
          .replace('__BOX__', html.escape(BOX)))

os.makedirs(os.path.dirname(OUT), exist_ok=True)
open(OUT, 'w').write(doc)
print("wrote %s (%d bytes, %d runs, codex weekly %s)" % (
    OUT, len(doc), len(runs), ('%.1f%%' % cur_quota) if cur_quota is not None else 'n/a'))
