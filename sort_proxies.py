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
DEFAULT_WORKING_PATH = os.path.join(BASE_DIR, "working_proxies.txt")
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


def save_proxies_atomic(path: str, alive_sorted, untested_rest=()):
    """Write only working proxies (and any untested tail if --limit was used)."""
    lines = list(alive_sorted) + list(untested_rest)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + ("\n" if lines else ""))
    os.replace(tmp_path, path)


def merge_proxies(existing, new_items):
    """Merge new_items into existing, skipping duplicates. Returns (merged, added, skipped)."""
    seen = set(existing)
    merged = list(existing)
    added = 0
    skipped = 0
    for item in new_items:
        if item in seen:
            skipped += 1
        else:
            seen.add(item)
            merged.append(item)
            added += 1
    return merged, added, skipped


def main():
    parser = argparse.ArgumentParser(description="Sort proxies.txt: working on top, dead at bottom")
    parser.add_argument("--file", default=DEFAULT_PROXIES_PATH, help="Path to proxies.txt")
    parser.add_argument("--out", default=DEFAULT_WORKING_PATH, help="Separate output file for working proxies only")
    parser.add_argument("--add", default="", help="Optional file of new proxies to import (skips duplicates)")
    parser.add_argument("--url", default=TEST_URL, help="Target URL to probe")
    parser.add_argument("--workers", type=int, default=120, help="Parallel worker threads (default: 120)")
    parser.add_argument("--timeout", type=float, default=5.0, help="Per-proxy timeout in seconds (default: 5.0)")
    parser.add_argument("--limit", type=int, default=0, help="Test only first N proxies (0 = all)")
    args = parser.parse_args()

    all_proxies = load_proxies(args.file) if os.path.exists(args.file) else []
    if args.add:
        if not os.path.exists(args.add):
            print(f"[-] Add file not found: {args.add}")
            return 1
        new_items = load_proxies(args.add)
        all_proxies, added_cnt, skipped_cnt = merge_proxies(all_proxies, new_items)
        print(f"[+] Imported from {args.add}: added={added_cnt}, skipped_duplicates={skipped_cnt}, total={len(all_proxies)}")

    if not all_proxies:
        print("[-] No proxies found.")
        return 1

    existing_working = load_proxies(args.out) if (args.out and os.path.exists(args.out)) else []
    existing_working_set = set(existing_working)
    if existing_working_set:
        to_test_all = [px for px in all_proxies if px not in existing_working_set]
        print(f"[i] Resume mode: {len(existing_working)} already in {args.out} — skipping them, {len(to_test_all)} remaining to test")
    else:
        to_test_all = all_proxies

    to_test = to_test_all[:args.limit] if args.limit > 0 else to_test_all
    untested = to_test_all[args.limit:] if args.limit > 0 else []
    total = len(to_test)
    if total == 0:
        print("[+] Nothing new to test — all proxies are already in working_proxies.txt!")
        return 0
    print(f"[i] Testing {total} proxies (workers={args.workers}, timeout={args.timeout}s)...")

    alive = []
    dead_map = {}
    done = 0
    t_start = time.monotonic()
    last_live_save = 0.0

    def _flush_working_live():
        if not args.out:
            return
        alive_sorted_live = [px for _dt, px in sorted(alive, key=lambda item: item[0])]
        merged_live, _a, _s = merge_proxies(existing_working, alive_sorted_live)
        save_proxies_atomic(args.out, merged_live)

    try:
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futures = {pool.submit(test_one, px, args.url, args.timeout): px for px in to_test}
            for fut in as_completed(futures):
                px, ok, dt, _detail = fut.result()
                done += 1
                if ok:
                    alive.append((dt, px))
                    now = time.monotonic()
                    if now - last_live_save >= 2.0:
                        _flush_working_live()
                        last_live_save = now
                else:
                    dead_map[px] = True
                if done % 250 == 0 or done == total:
                    print(f"[i] Progress: {done}/{total} | working={len(alive)} | dead={len(dead_map)} | elapsed={time.monotonic() - t_start:.1f}s")
    except KeyboardInterrupt:
        _flush_working_live()
        print(f"\n[!] Cancelled! Saved {len(alive)} working proxies to {args.out}")
        return 130

    # Fastest working proxies first; merge with existing working_proxies.txt.
    alive.sort(key=lambda item: item[0])
    alive_sorted = [px for _dt, px in alive]
    merged_working, _added_w, _skip_w = merge_proxies(existing_working, alive_sorted)

    save_proxies_atomic(args.file, merged_working, untested)
    if args.out:
        save_proxies_atomic(args.out, merged_working)
    print(f"[+] Done! Saved {args.file} (kept working only)")
    if args.out:
        print(f"    Working file:     {args.out} ({len(merged_working)} proxies)")
    print(f"    Working (kept):   {len(merged_working)}")
    if untested:
        print(f"    Untested (kept):  {len(untested)}")
    print(f"    Dead (removed):   {len(dead_map)}")
    if alive:
        print(f"    Fastest proxy:    {alive[0][1].split('@')[-1]} ({alive[0][0]*1000:.0f}ms)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
