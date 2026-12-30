"""What a run writes to disk of the PRs it looked at.

A candidate carries all a review is made from: the diff, the discussion, the
rules and the run's whole configuration. A run needs that until it claims the
PR, and the claim then has its own copy."""

# a candidate's review inputs; the rest says which PR, at what head, and how it was classified
INPUTS = ("configuration", "thread", "diff", "previous_comment", "previous_section", "rules")
SHARED = "run"          # in place of a configuration that is the run's own


def light(candidate):
    return {k: v for k, v in candidate.items() if k not in INPUTS}


def light_states(states):
    """state.json: written at every change of any PR. A resumed run takes a
    PR's inputs from run.json or its claim, never from here."""
    return {pr: dict(state, candidate=light(state["candidate"]))
            if isinstance(state, dict) and isinstance(state.get("candidate"), dict) else state
            for pr, state in states.items()}


def packed(config, finished=False):
    """run.json: the configuration once, not once for each candidate, and of
    a finished run no review inputs at all."""
    own, candidates = config.get("configuration"), config.get("candidates") or []
    if finished:
        candidates = [light(c) for c in candidates]
    elif own:
        # discovery gives out this very object; 1 and 1.0 are equal, but not to a claim's digest
        candidates = [dict(c, configuration=SHARED) if c.get("configuration") is own else c for c in candidates]
    phases = {name: {k: strip(v) if k in ("outcomes", "summaries") else v for k, v in phase.items()}
              for name, phase in (config.get("phases") or {}).items()}
    for phase in phases.values() if finished else ():       # older runs kept these whole
        phase["snapshots"] = {mode: [light(c) for c in rows] for mode, rows in phase.get("snapshots", {}).items()}
    out = dict(config, candidates=candidates, phases=phases)
    return dict(out, thin=True) if finished else out


def strip(outcomes):
    """Without the claimed candidates, at whatever depth."""
    if isinstance(outcomes, dict):
        return {k: strip(v) for k, v in outcomes.items() if k != "candidate"}
    return outcomes


def unpacked(config):
    """run.json as read, each candidate whole again."""
    for candidate in (config or {}).get("candidates") or []:
        if candidate.get("configuration") == SHARED:
            candidate["configuration"] = config["configuration"]
    return config
