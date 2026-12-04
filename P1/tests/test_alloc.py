"""Pure unit tests for the allocator (no DB needed):  python -m pytest tests/test_alloc.py"""
import itertools, random
from app import alloc


def _inst(spec, dists):
    return spec, dists


def test_brief_example_fewest_shipments():
    caps = {"W1": {"A": 5, "B": 5}, "S7": {"C": 5}, "W2": {"A": 5, "B": 5, "C": 5}}
    dist = {"W1": 10_000, "S7": 5_000, "W2": 40_000}
    demand = {"A": 1, "B": 1, "C": 1}
    greedy = alloc.greedy_nearest_per_line(demand, caps, dist)
    assert sorted(greedy) == ["S7", "W1"]                      # the "wrong" answer in the brief
    res = alloc.solve(demand, caps, dist)
    assert list(res.assignment) == ["W2"] and res.shipments == 1 and res.optimal


def test_safety_stock_forces_other_node():
    # S7 holds 3 of A with safety 2 -> caps already net: 1 online unit. Demand 2 must use W1.
    caps = {"S7": {"A": 1}, "W1": {"A": 10}}
    dist = {"S7": 1_000, "W1": 9_000}
    res = alloc.solve({"A": 2}, caps, dist)
    assert list(res.assignment) == ["W1"]


def test_infeasible_returns_none():
    assert alloc.solve({"A": 5}, {"W1": {"A": 2}}, {"W1": 1}) is None


def test_distance_tiebreak_and_determinism():
    caps = {"N1": {"A": 1}, "N2": {"A": 1}, "N3": {"A": 1}}
    dist = {"N1": 3, "N2": 1, "N3": 1}
    runs = {tuple(alloc.solve({"A": 1}, caps, dist).assignment) for _ in range(50)}
    assert runs == {("N2",)}                                   # nearest, then lowest id


def _brute(demand, caps, dist):
    nodes = list(caps)
    best = None
    for k in range(1, len(nodes) + 1):
        for sub in itertools.combinations(nodes, k):
            plan = alloc.fill(sub, demand, caps, dist)
            if plan:
                c = alloc.cost(plan, dist)
                if best is None or c < best:
                    best = c
        if best:
            return best


def test_matches_bruteforce_and_never_worse_than_greedy():
    rnd = random.Random(7)
    strictly_better = 0
    for _ in range(300):
        skus = [f"S{i}" for i in range(rnd.randint(1, 4))]
        nodes = [f"N{i}" for i in range(rnd.randint(2, 8))]
        caps = {n: {s: rnd.randint(0, 4) for s in skus if rnd.random() < 0.6} for n in nodes}
        caps = {n: {s: q for s, q in c.items() if q > 0} for n, c in caps.items()}
        caps = {n: c for n, c in caps.items() if c}
        dist = {n: rnd.randint(1, 50) * 1000 for n in caps}
        demand = {s: rnd.randint(1, 3) for s in skus}
        res = alloc.solve(demand, caps, dist, time_limit_ms=500)
        bf = _brute(demand, caps, dist) if caps else None
        if bf is None:
            assert res is None
            continue
        assert res.optimal
        assert alloc.cost(res.assignment, dist) == bf
        g = alloc.greedy_nearest_per_line(demand, caps, dist)
        assert (res.shipments, res.distance_m) <= alloc.cost(g, dist)[:2]
        strictly_better += (res.shipments, res.distance_m) < alloc.cost(g, dist)[:2]
    assert strictly_better > 20


def test_time_budget_returns_incumbent_on_large_instance():
    rnd = random.Random(3)
    nodes = [f"N{i}" for i in range(205)]
    skus = [f"S{i}" for i in range(8)]
    caps = {n: {s: rnd.randint(1, 3) for s in skus if rnd.random() < 0.3} for n in nodes}
    caps = {n: c for n, c in caps.items() if c}
    dist = {n: rnd.randint(1, 90) * 1000 for n in caps}
    res = alloc.solve({s: 2 for s in skus}, caps, dist, time_limit_ms=40)
    assert res is not None and res.elapsed_ms < 400
    assert res.shipments <= alloc.cost(alloc.greedy_cover({s: 2 for s in skus}, caps, dist), dist)[0]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn(); print("PASS", name)
