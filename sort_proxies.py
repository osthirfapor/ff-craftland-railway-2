#!/usr/bin/env python3
"""Test proxies in proxies.txt in parallel, put fastest working proxies at the
top, and move any proxy that fails even once serially to the bottom.

Usage:
  python sort_proxies.py
  python sort_proxies.py --workers 150 --timeout 5
  python sort_proxies.py --limit 500
"""

import argparse
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PROXIES_PATH = os.path.join(BASE_DIR, "proxies.txt")
TEST_URL = "https://100067.connect.garena.com/oauth/guest/token/grant"
DEAD_HEADER = "# --- DEAD / FAILED PROXIES (moved to bottom) ---"


def load_proxies(path: str):
    """Load unique proxies in order, ignoring comments and blank lines."""
    seen = set()
    items = []
    with open(path, encoding="utf-8", errors="ignore") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or line in seen:
                continue
            seen.add(line)
            items.append(line)
    return items


def test_one(proxy: str, url: str, timeout: float):
    """Return (proxy, ok, latency_sec, detail)."""
    t0 = time.monotonic()
    try:
        r = requests.get(
            url,
            proxies={"http": proxy, "https": proxy},
            timeout=timeout,
            verify=False,
        )
        dt = time.monotonic() - t0
        # 407 = proxy auth failure; 5xx/403 from proxy itself treated as fail if not Garena
        if r.status_code in (407, 502, 503, 504):
            return proxy, False, dt, f"HTTP {r.status_code}"
        return proxy, True, dt, f"HTTP {r.status_code}"
    except Exception as exc:
        dt = time.monotonic() - t0
        return proxy, False, dt, type(exc).__name__


def save_proxies_atomic(path: str, alive_sorted, dead_serial, untested_rest):
    """Write working proxies first, then untested (if --limit), then dead at bottom."""
    lines = list(alive_sorted) + list(untested_rest)
    if dead_serial:
        lines.append(DEAD_HEADER)
        lines.extend(dead_serial)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + ("\n" if lines else ""))
    os.replace(tmp_path, path)


def main():
    parser = argparse.ArgumentParser(description="Sort proxies.txt: working on top, dead at bottom")
    parser.add_argument("--file", default=DEFAULT_PROXIES_PATH, help="Path to proxies.txt")
    parser.add_argument("--url", default=TEST_URL, help="Target URL to probe")
    parser.add_argument("--workers", type=int, default=120, help="Parallel worker threads (default: 120)")
    parser.add_argument("--timeout", type=float, default=5.0, help="Per-proxy timeout in seconds (default: 5.0)")
    parser.add_argument("--limit", type=int, default=0, help="Test only first N proxies (0 = all)")
    args = parser.parse_args()

    if not os.path.exists(args.file):
        print(f"[-] File not found: {args.file}")
        return 1

    all_proxies = load_proxies(args.file)
    if not all_proxies:
        print("[-] No proxies found in file.")
        return 1

    to_test = all_proxies[:args.limit] if args.limit > 0 else all_proxies
    untested = all_proxies[args.limit:] if args.limit > 0 else []
    total = len(to_test)
    print(f"[i] Testing {total} proxies (workers={args.workers}, timeout={args.timeout}s)...")

    alive = []
    dead_map = {}
    done = 0
    t_start = time.monotonic()

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(test_one, px, args.url, args.timeout): px for px in to_test}
        for fut in as_completed(futures):
            px, ok, dt, _detail = fut.result()
            done += 1
            if ok:
                alive.append((dt, px))
            else:
                dead_map[px] = True
            if done % 250 == 0 or done == total:
                print(f"[i] Progress: {done}/{total} | working={len(alive)} | dead={len(dead_map)} | elapsed={time.monotonic() - t_start:.1f}s")

    # Fastest working proxies first
    alive.sort(key=lambda item: item[0])
    alive_sorted = [px for _dt, px in alive]
    # Keep failed proxies serially in their original relative order at the bottom
    dead_serial = [px for px in to_test if px in dead_map]

    save_proxies_atomic(args.file, alive_sorted, dead_serial, untested)
    print(f"[+] Done! Saved {args.file}")
    print(f"    Working (top):    {len(alive_sorted)}")
    if untested:
        print(f"    Untested (mid):   {len(untested)}")
    print(f"    Dead (bottom):    {len(dead_serial)}")
    if alive:
        print(f"    Fastest proxy:    {alive[0][1].split('@')[-1]} ({alive[0][0]*1000:.0f}ms)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
