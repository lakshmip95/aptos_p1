"""Allocation quality vs the greedy baseline on generated split-shipment instances (no DB needed).
  python -m harness.alloc_bench"""
import random, statistics
from app import alloc


def trap(rnd):
    """Classic set-cover trap: a decoy covers the most units (greedy takes it) but the cheapest cover is two other nodes."""
    skus = [f"S{i}" for i in range(6)]
    nodes = [f"N{i}" for i in range(205)]
    dist = {n: rnd.randint(1, 80) * 1000 for n in nodes}
    caps = {n: {s: 1 for s in skus if rnd.random() < 0.05} for n in nodes}
    p1, p2, decoy = rnd.sample(nodes, 3)
    caps[p1] = {s: 1 for s in skus[:3]}
    caps[p2] = {s: 1 for s in skus[3:]}
    caps[decoy] = {s: 1 for s in skus[1:5]}
    caps = {n: c for n, c in caps.items() if c}
    return {s: 1 for s in skus}, caps, dist


def instance(rnd):
    if rnd.random() < 0.5:
        return trap(rnd)
    n_nodes, n_skus = 205, rnd.randint(3, 6)
    skus = [f"S{i}" for i in range(n_skus)]
    nodes = [f"N{i}" for i in range(n_nodes)]
    dist = {n: rnd.randint(1, 80) * 1000 for n in nodes}
    caps = {n: {s: rnd.randint(1, 3) for s in skus if rnd.random() < 0.08} for n in nodes}
    # plant a far-away "one stop shop" so a 1-shipment answer exists, like W2 in the brief
    hub = rnd.choice(nodes); dist[hub] = rnd.randint(60, 90) * 1000
    caps[hub] = {s: 3 for s in skus}
    caps = {n: c for n, c in caps.items() if c}
    return {s: rnd.randint(1, 2) for s in skus}, caps, dist


def main(n=500, seed=11):
    rnd = random.Random(seed)
    gl_k, gc_k, ex_k, strict, ms = [], [], [], 0, []
    for _ in range(n):
        demand, caps, dist = instance(rnd)
        r = alloc.solve(demand, caps, dist, time_limit_ms=40)
        gl, gc = r.baseline["nearest_per_line"], r.baseline["greedy_cover"]
        gl_k.append(gl[0]); gc_k.append(gc[0]); ex_k.append(r.shipments); ms.append(r.elapsed_ms)
        strict += (r.shipments, r.distance_m) < gl
        assert (r.shipments, r.distance_m) <= gl
    ms.sort()
    print(f"{n} instances | split-shipment rate (>1 shipment): nearest-per-line {sum(k > 1 for k in gl_k) / n:.1%}, "
          f"greedy-cover {sum(k > 1 for k in gc_k) / n:.1%}, solver {sum(k > 1 for k in ex_k) / n:.1%}")
    print(f"avg shipments: nearest-per-line {statistics.mean(gl_k):.2f}  greedy-cover {statistics.mean(gc_k):.2f}  solver {statistics.mean(ex_k):.2f}")
    print(f"solver strictly better than nearest-per-line on {strict}/{n}; solve ms p50={ms[n // 2]:.1f} p95={ms[int(n * .95)]:.1f} max={ms[-1]:.1f}")


if __name__ == "__main__":
    main()
