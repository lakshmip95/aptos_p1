"""Kill a replica with SIGKILL in the middle of a load run, restart it, wait for expiry, check invariants.
Requires docker compose.   python -m harness.chaos [--wait 360]"""
import argparse, asyncio, subprocess, sys, time


def sh(cmd):
    print("$", cmd); return subprocess.run(cmd, shell=True)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--victim", default="api1")
    ap.add_argument("--kill-after", type=float, default=3.0)
    ap.add_argument("--wait", type=int, default=360, help="seconds to let TTLs / sagas drain (spec: 6 min)")
    a = ap.parse_args()
    load = subprocess.Popen([sys.executable, "-m", "harness.load"])
    await asyncio.sleep(a.kill_after)
    sh(f"docker compose kill -s KILL {a.victim}")
    await asyncio.sleep(5)
    sh(f"docker compose start {a.victim}")
    load.wait()
    print(f"load finished (rc={load.returncode}); waiting {a.wait}s for holds to expire and sagas to resume")
    time.sleep(a.wait)
    rc = sh(f"{sys.executable} -m harness.invariants --expect-reserved-zero").returncode
    sys.exit(rc)


if __name__ == "__main__":
    asyncio.run(main())
