"""Deterministic adaptive search on the reviewed grid-0657 research surface."""

from __future__ import annotations

import hashlib
import json
import math
import random
from itertools import combinations, product

from autoresearch import cross_feed, evaluator, grid0657, research_benchmark
from autoresearch.attempts import PARAMETER_CATEGORIES, parameter_categories
from autoresearch.coach import COACH_MARKER, playbook_guidance
from autoresearch.phase1_validation import policy_profile_sha256

DEFAULTS = grid0657.ResearchConfig()
# Meaningful, bounded increments. The 1R target has no managed-exit variants.
AXES = {
    "ema_slope_lookback": tuple(range(1, 21)),
    "min_efficiency": tuple(i / 40 for i in range(21)),
    "stop_buffer_ticks": (1, 2, 3, 4, 5),
    "stop_mode": ("signal_range", "confirmed_pivot"),
    "session_filter": ("union", "london", "new_york"),
    "confirm_tf": ("off", "h1", "h4"),
    "volatility_filter": ("off", "high", "low"),
    "reward_risk": tuple(i / 20 for i in range(20, 61)),
    "exit_rule": ("fixed", "breakeven", "half", "half_be"),
}


def canonical(parameters):
    """Omit explicit defaults. Keep the original half-tick signal definition."""
    params = dict(grid0657.SEED)
    for key in AXES:
        value = parameters.get(key, getattr(DEFAULTS, key))
        if key == "ema_slope_lookback" or value != getattr(DEFAULTS, key):
            params[key] = value
    if params.get("reward_risk") == 1:
        params.pop("exit_rule", None)
    return params


def fingerprint(parameters):
    # A name, a research label or a redundant default cannot buy another trial.
    return frozenset((k, v) for k, v in parameters.items()
                     if k != "research_track" and getattr(DEFAULTS, k, None) != v)


def parents(records, policy, limit=12):
    """Rank only comparable search records. Never consult later quotes."""
    if limit <= 0:
        return []
    profile = policy_profile_sha256(policy)
    candidates = []
    for row in records:
        if (row.get("validation_profile_sha256") != profile
                or row.get("production_release_sha") != policy["production_baseline_sha"]
                or row["candidate"]["parameters"].get("research_track") != "grid-0657"):
            continue
        obj = row["objective"]
        if (obj["total_net_r"] <= 0
                or obj["total_trades"] < policy["acceptance"]["minimum_total_trades"]):
            continue
        checks = row["acceptance_gates"]["checks"]
        failures = sum(not passed for name, passed in checks.items()
                       if name != "neighbourhood_robustness")
        dd = -obj["negative_overall_drawdown_r"]
        score = (failures, -obj["total_net_r"] / max(1.0, dd),
                 -obj["worst_fold_net_r"], row["run_id"])
        if cross_feed.KEY in policy:
            ranking = research_benchmark.rank(row, policy)
            if row.get("effect") != "trade-changed" or not ranking:
                continue
            score = (-ranking[0], *score)
        candidates.append((score, row))
    # Reserve the first parent slot for the best supported research result.
    # Other slots continue to favour candidates near strict validation.
    leader = research_benchmark.pick((row for _, row in candidates), policy)
    elite = [leader] if leader else []
    outcomes = {leader["outcome_sha256"]} if leader else set()
    for _, row in sorted(candidates, key=lambda item: item[0]):
        if len(elite) >= limit:
            break
        outcome = row["outcome_sha256"]
        if outcome not in outcomes:
            outcomes.add(outcome)
            elite.append(row)
    return elite


def _explore(rng, blocked):
    """Walk distinct mixed-radix indices without materializing the grid."""
    axes = dict(AXES)
    for key in axes:
        if PARAMETER_CATEGORIES[key] in blocked:
            axes[key] = (grid0657.SEED.get(key, getattr(DEFAULTS, key)),)
    targets = [(risk, rule) for risk, rule in product(axes.pop("reward_risk"), axes.pop("exit_rule"))
               if risk > 1 or rule == "fixed"]
    dimensions = [*axes.values(), targets]
    size = math.prod(map(len, dimensions))
    offset = rng.randrange(size)
    stride = rng.randint(1, size)
    while math.gcd(stride, size) != 1:
        stride = rng.randint(1, size)
    for i in range(size):
        index = (offset + stride * i) % size
        params = {}
        for key, values in axes.items():
            index, choice = divmod(index, len(values))
            params[key] = values[choice]
        params["reward_risk"], params["exit_rule"] = targets[index]
        yield canonical(params)


def _leader_variants(parameters, *, triples=False):
    """Visit one to three nearby controls before widening numeric ranges."""
    choices = {}
    for key, values in AXES.items():
        current = parameters.get(key, getattr(DEFAULTS, key))
        pos = values.index(current) if current in values else None
        choices[key] = [(value, abs(i - pos) if pos is not None and not isinstance(value, str) else 1)
                        for i, value in enumerate(values) if value != current]
    # The axes are bounded. Even the full two-control search has only a few
    # thousand settings and is independent of how large the ledger becomes.
    previous = 0
    radius = 2
    while previous < max(map(len, AXES.values())):
        nearby = {key: [(v, d) for v, d in values if d <= radius] for key, values in choices.items()}
        for size in ((1, 2, 3) if triples else (1, 2)):
            for keys in combinations(nearby, size):
                for changes in product(*(nearby[k] for k in keys)):
                    if all(distance <= previous for _, distance in changes):
                        continue
                    updates = {key: change[0] for key, change in zip(keys, changes)}
                    yield canonical({**parameters, **updates})
        previous, radius = radius, radius * 2


def generate(records, policy, playbook, count, *, reserved=()):
    """Refill a batch from parents, then cover the wider space without replacement."""
    if count < 1 or policy.get("research_profile") != grid0657.PROFILE:
        return []
    _, blocked = playbook_guidance(playbook)
    if playbook.exists() and COACH_MARKER in playbook.read_text(encoding="utf8").splitlines():
        blocked = set()  # automatic pauses are advisory, manual exclusions remain binding
    elite = parents(records, policy)
    seen = {fingerprint(row["candidate"]["parameters"]) for row in records}
    seen.update(fingerprint(p) for p in reserved)
    seed = f"{policy_profile_sha256(policy)}:{len(records)}"
    rng = random.Random(seed)
    chosen = []

    def offer(params, method, sources):
        identity = fingerprint(params)
        if identity in seen or blocked.intersection(parameter_categories(params)):
            return
        normalized = evaluator.validate_parameters(params)
        encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":"))
        name = "adapt-" + hashlib.sha256(encoded.encode()).hexdigest()[:16]
        chosen.append({
            "name": name, "parameters": normalized, "selection": method,
            "parents": [row["candidate"]["name"] for row in sources],
            "parent_run_ids": [row["run_id"] for row in sources],
        })
        seen.add(identity)

    # Rotate the strongest distinct parents and favour nearby settings. Every
    # third attempt can inherit a subset of another parent's controls.
    local = count - math.ceil(count * 0.20)
    if cross_feed.KEY in policy and local:
        # The fixed seed is an explicit anchor, even after profile rollover.
        # A profitable descendant can guide the remaining local slots.
        anchor = {"candidate": {"name": cross_feed.SEED_NAME, "parameters": cross_feed.SEED},
                  "run_id": cross_feed.SEED_RUN}
        quota = min(local, math.ceil(count / 2)) if elite else local
        for params in _leader_variants(cross_feed.SEED, triples=True):
            offer(params, "benchmark variation", [anchor])
            if len(chosen) >= quota:
                break
        if not elite:
            elite = [anchor]
    if elite and local:
        if len(chosen) < local and research_benchmark.rank(elite[0], policy) is not None:
            before = len(chosen)
            for params in _leader_variants(elite[0]["candidate"]["parameters"]):
                offer(params, "mutation", [elite[0]])
                if len(chosen) > before:
                    break
        offset = len(chosen)
        for i in range(64 * count):
            if len(chosen) >= local:
                break
            turn = i + offset
            first = elite[turn % len(elite)]
            sources = [first]
            params = dict(first["candidate"]["parameters"])
            method = "mutation"
            if turn % 3 == 2 and len(elite) > 1:
                other = elite[(turn + rng.randrange(1, len(elite))) % len(elite)]
                sources.append(other)
                method = "crossover"
                for key in rng.sample(list(AXES), 3):
                    params[key] = other["candidate"]["parameters"].get(key, getattr(DEFAULTS, key))
            for key in rng.sample(list(AXES), 1 if i % 2 == 0 else 2):
                values = AXES[key]
                current = params.get(key, getattr(DEFAULTS, key))
                if isinstance(current, (int, float)) and current in values:
                    pos = values.index(current)
                    values = values[max(0, pos - 2):pos + 3]
                params[key] = rng.choice([v for v in values if v != current])
            offer(canonical(params), method, sources)
    for params in _explore(rng, blocked):
        offer(params, "exploration", [])
        if len(chosen) == count:
            break
    return chosen


def finalist(summary):
    """A single frozen challenger must clear both search and later FX checks."""
    best = summary.get("best_experiment")
    forward = summary.get("forward_check", {})
    later = forward.get("challenger")
    if not best or not later or best.get("status") != "keep":
        return None
    checks = best["acceptance_gates"]
    year = (best.get("validation") or {}).get(cross_feed.KEY)
    if (year is not None or "calendar_2025_consistency" in checks["checks"]) and (
            not year or not all(year.get(v) for v in cross_feed.VIEWS)
            or not year["consistent"] or not checks["checks"].get("calendar_2025_consistency")):
        return None
    fx = later["fx"]
    if (not checks["passed"] or not checks["checks"] or not all(checks["checks"].values())
            or not checks["checks"].get("neighbourhood_robustness")
            or not best["overall"]["net_r"] > 0
            or best["candidate"] != later["name"] or best["parameters"] != later["parameters"]
            or fx["trades"] <= 0 or not fx["net_r"] > 0 or fx["ambiguous_exits"] != 0):
        return None
    return {
        "candidate": best["candidate"], "run_id": best["run_id"],
        "parameters": best["parameters"], "search": best["overall"], "later_fx": fx,
        "start_utc": forward["start_utc"], "end_utc_exclusive": forward["end_utc_exclusive"],
        "validation_profile_sha256": best["validation_profile_sha256"],
        "status": "paused-for-review",
    }
