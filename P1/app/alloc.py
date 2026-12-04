"""Fulfilment-node allocation: fewest shipments first, then shortest total distance.

Pure functions, no I/O.  Inputs
  demand: {sku: qty}
  caps:   {node: {sku: online-available units}}   (safety stock already subtracted)
  dist:   {node: metres from the destination}

Objective (lexicographic): (number of nodes used, total distance of nodes used, sorted node ids).
The last component makes ties deterministic.

Algorithm: branch-and-bound set cover.
  * incumbent = best of two greedy heuristics, so the answer is never worse than greedy;
  * branch on the SKU that needs the most nodes (hardest-first); candidates are the nodes
    holding it; after trying candidate i it is *banned* for later siblings, so each node-set
    is enumerated at most once;
  * bound: for every SKU, the number of additional nodes needed even if we took the largest
    holders first is a lower bound on shipments; prune if depth + bound > best (or == best
    with distance already worse);
  * wall-clock budget (default 40 ms).  If it expires we return the incumbent and flag
    optimal=False.  Candidate set is capped (default 80 nodes) for the same reason.
"""
from __future__ import annotations
import math
import time
from dataclasses import dataclass, field

INF = 10 ** 9


def haversine_m(a, b) -> int:
    (la1, lo1), (la2, lo2) = a, b
    p1, p2 = math.radians(la1), math.radians(la2)
    dp, dl = p2 - p1, math.radians(lo2 - lo1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return int(2 * 6371000 * math.asin(math.sqrt(h)))


@dataclass
class Result:
    assignment: dict                      # node -> {sku: qty}
    shipments: int
    distance_m: int
    optimal: bool
    explored: int = 0
    elapsed_ms: float = 0.0
    baseline: dict = field(default_factory=dict)   # {"nearest_per_line": (k, d), "greedy_cover": (k, d)}


def cost(plan: dict, dist: dict):
    return (len(plan), sum(dist[n] for n in plan), tuple(sorted(plan)))


def fill(chosen, demand, caps, dist):
    """Assign each SKU's units to the chosen nodes nearest-first. None if infeasible."""
    order = sorted(chosen, key=lambda n: (dist[n], n))
    used: dict = {}
    for s in sorted(demand):
        need = demand[s]
        for n in order:
            if need <= 0:
                break
            t = min(need, caps[n].get(s, 0))
            if t > 0:
                used.setdefault(n, {})[s] = t
                need -= t
        if need > 0:
            return None
    return used


def greedy_nearest_per_line(demand, caps, dist):
    """The baseline from the brief: every line independently from its nearest stocked node."""
    used: dict = {}
    for s in sorted(demand):
        need = demand[s]
        for n in sorted((n for n in caps if caps[n].get(s, 0) > 0), key=lambda n: (dist[n], n)):
            if need <= 0:
                break
            t = min(need, caps[n][s])
            used.setdefault(n, {})[s] = t
            need -= t
        if need > 0:
            return None
    return used


def greedy_cover(demand, caps, dist):
    """Classic greedy set cover: repeatedly take the node covering the most remaining units."""
    rem = dict(demand)
    chosen = []
    while any(v > 0 for v in rem.values()):
        best = None
        for n in caps:
            if n in chosen:
                continue
            cov = sum(min(r, caps[n].get(s, 0)) for s, r in rem.items() if r > 0)
            if cov > 0:
                key = (-cov, dist[n], n)
                if best is None or key < best:
                    best = key
        if best is None:
            return None
        n = best[2]
        chosen.append(n)
        for s in rem:
            rem[s] -= caps[n].get(s, 0)
    return fill(chosen, demand, caps, dist)


def solve(demand, caps, dist, time_limit_ms=40, max_candidates=80):
    t0 = time.perf_counter()
    deadline = t0 + time_limit_ms / 1000
    skus = sorted(demand)
    nodes = sorted(n for n in caps if any(caps[n].get(s, 0) > 0 for s in skus))
    for s in skus:
        if sum(caps[n].get(s, 0) for n in nodes) < demand[s]:
            return None

    base_line = greedy_nearest_per_line(demand, caps, dist)
    base_cover = greedy_cover(demand, caps, dist)
    best = min((p for p in (base_line, base_cover) if p), key=lambda p: cost(p, dist))
    baseline = {
        "nearest_per_line": cost(base_line, dist)[:2],
        "greedy_cover": cost(base_cover, dist)[:2],
    }

    pruned = False
    if len(nodes) > max_candidates:
        q = max(1, max_candidates // 4)
        keep = set(best)
        for s in skus:
            holders = [n for n in nodes if caps[n].get(s, 0) > 0]
            full = [n for n in holders if caps[n][s] >= demand[s]]
            keep.update(sorted(full, key=lambda n: (dist[n], n))[:q])
            keep.update(sorted(holders, key=lambda n: (dist[n], n))[:q])
            keep.update(sorted(holders, key=lambda n: (-caps[n][s], dist[n], n))[:q])
        nodes, pruned = sorted(keep), True

    sorted_caps = {s: sorted(((caps[n][s], n) for n in nodes if caps[n].get(s, 0) > 0), reverse=True) for s in skus}
    st = {"best": best, "bc": cost(best, dist), "explored": 0, "timeout": False}

    def bound(rem, excluded):
        lb, hard = 0, None
        for s in skus:
            r = rem[s]
            if r <= 0:
                continue
            acc = need = 0
            for c, n in sorted_caps[s]:
                if n in excluded:
                    continue
                acc += c
                need += 1
                if acc >= r:
                    break
            if acc < r:
                return INF, None
            if need > lb:
                lb, hard = need, s
        return lb, hard

    def dfs(rem, chosen, d, banned):
        if st["timeout"]:
            return
        st["explored"] += 1
        if st["explored"] & 31 == 0 and time.perf_counter() > deadline:
            st["timeout"] = True
            return
        if all(v <= 0 for v in rem.values()):
            plan = fill(chosen, demand, caps, dist)
            if plan:
                c = cost(plan, dist)
                if c < st["bc"]:
                    st["best"], st["bc"] = plan, c
            return
        excluded = banned | set(chosen)
        lb, hard = bound(rem, excluded)
        if lb >= INF:
            return
        k, bk, bd = len(chosen), st["bc"][0], st["bc"][1]
        if k + lb > bk or (k + lb == bk and d > bd):
            return
        cands = [n for n in nodes if n not in excluded and caps[n].get(hard, 0) > 0]
        cands.sort(key=lambda n: (-sum(min(rem[s], caps[n].get(s, 0)) for s in skus if rem[s] > 0), dist[n], n))
        local: set = set()
        for n in cands:
            if st["timeout"]:
                return
            dfs({s: rem[s] - caps[n].get(s, 0) for s in skus}, chosen + [n], d + dist[n], banned | local)
            local.add(n)

    dfs(dict(demand), [], 0, frozenset())
    plan = st["best"]
    return Result(plan, len(plan), sum(dist[n] for n in plan), not st["timeout"] and not pruned,
                  st["explored"], (time.perf_counter() - t0) * 1000, baseline)


def explain(demand, caps, dist, res: Result, safety_blocked=()):
    """Human/machine-readable 'why this node' for one allocation."""
    used = res.assignment
    shipments = [{
        "node": n, "distance_m": dist[n], "units": u,
        "why": f"supplies {sum(u.values())} unit(s) of {', '.join(sorted(u))}; part of the "
               f"{res.shipments}-shipment plan with total distance {res.distance_m} m",
    } for n, u in sorted(used.items(), key=lambda kv: (dist[kv[0]], kv[0]))]
    lines = []
    for s in sorted(demand):
        stocked = sorted((n for n in caps if caps[n].get(s, 0) > 0), key=lambda n: (dist[n], n))
        nearest = stocked[0] if stocked else None
        entry = {"sku": s, "qty": demand[s], "nearest_stocked_node": nearest,
                 "nearest_distance_m": dist.get(nearest), "used_nearest": nearest in used}
        if nearest is not None and nearest not in used:
            entry["why_not_nearest"] = ("using it would add a shipment" if res.shipments <= len(used)
                                        else "not in the cheapest feasible node set")
        lines.append(entry)
    return {
        "objective": "fewest shipments, then shortest total distance, then lowest node ids",
        "chosen": {"shipments": res.shipments, "distance_m": res.distance_m},
        "baseline_nearest_per_line": {"shipments": res.baseline["nearest_per_line"][0],
                                      "distance_m": res.baseline["nearest_per_line"][1]},
        "baseline_greedy_cover": {"shipments": res.baseline["greedy_cover"][0],
                                  "distance_m": res.baseline["greedy_cover"][1]},
        "proven_optimal": res.optimal, "search_nodes": res.explored, "search_ms": round(res.elapsed_ms, 2),
        "shipments": shipments, "lines": lines,
        "excluded_by_safety_stock": list(safety_blocked)[:50],
    }
