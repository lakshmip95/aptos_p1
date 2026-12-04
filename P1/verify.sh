#!/usr/bin/env bash
# Runs every check in order and stops at the first failure.
#   ./verify.sh           unit + integration + load + invariants
#   ./verify.sh --hot     also the hot-SKU benchmark (re-seeds the DB, so it runs last)
#   ./verify.sh --chaos   also kill -9 a replica mid-load and wait 6 min
set -euo pipefail
export PYTHONPATH=.
HOT=0; CHAOS=0
for a in "$@"; do [ "$a" = "--hot" ] && HOT=1; [ "$a" = "--chaos" ] && CHAOS=1; done

echo "== 1. allocator unit tests";   python tests/test_alloc.py
echo "== 2. allocator vs greedy";    python -m harness.alloc_bench

echo "== 3. start stack";            docker compose up -d --build
for i in $(seq 1 60); do curl -fs localhost:8080/health >/dev/null && break; sleep 1; done
curl -fs localhost:8080/health >/dev/null || { echo "stack did not become healthy"; exit 1; }

echo "== 4. integration tests";      pytest -q tests/test_integration.py
echo "== 5. seed + load";            python -m harness.seed && python -m harness.load
echo "== 6. invariants";             python -m harness.invariants

if [ "$HOT" = 1 ];   then echo "== hot SKU"; python -m harness.bench_hotsku --shards 1 16; fi
if [ "$CHAOS" = 1 ]; then
  echo "== chaos"; python -m harness.seed && python -m harness.chaos
fi
echo "ALL CHECKS PASSED"