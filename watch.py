#!/usr/bin/env python3
"""
Gov Contract Watcher: alerts when a publicly traded company wins a federal
contract, ranked so small caps with material wins come first.

  python3 watch.py --dry-run            # check now, print + save report, send nothing
  python3 watch.py                      # check now, alert on anything new
  python3 watch.py --sources usaspending --dry-run   # slower government backfill

Run it every 15 minutes (see README.md) for near-real-time alerts.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time

from core import (CACHE_DIR, REPORTS_DIR, CompanyIndex, enrich, load_config, load_dotenv, load_state, log,
                  notify, render, save_state)
from sources import SOURCES, dod_daily_link


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="don't send alerts or mark anything as seen")
    ap.add_argument("--sources", help=f"comma-separated, from: {', '.join(SOURCES)} (default from config.json)")
    ap.add_argument("--include-seen", action="store_true", help="include items already alerted on")
    ap.add_argument("--open", action="store_true", help="open the HTML report when done (macOS)")
    args = ap.parse_args()

    load_dotenv()
    cfg = load_config()
    wanted = [s.strip() for s in (args.sources.split(",") if args.sources else cfg["sources"])]
    unknown = [s for s in wanted if s not in SOURCES]
    if unknown:
        ap.error(f"unknown source(s): {', '.join(unknown)}")

    index = CompanyIndex(cfg)
    signals, failed = [], []
    # Slow-moving sources (FPDS) don't need checking every 5 minutes; skip them until they're due.
    last_file = CACHE_DIR / "last_checked.json"
    try:
        last = json.loads(last_file.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        last = {}
    for name in wanted:
        every = (cfg.get("min_minutes_between_checks") or {}).get(name, 0)
        ago = (time.time() - last.get(name, 0)) / 60
        if every and not args.sources and ago < every - 0.5:
            log(f"{name}: checked {ago:.0f} min ago, next check in {every - ago:.0f} min")
            continue
        try:
            signals += SOURCES[name](cfg, index)
            last[name] = time.time()
        except Exception as e:  # noqa: BLE001 - one broken source shouldn't stop the others
            log(f"{name} failed: {e}")
            failed.append(name)
    if not args.dry_run:
        CACHE_DIR.mkdir(exist_ok=True)
        last_file.write_text(json.dumps(last))

    state = load_state()
    fresh, keys = [], set()
    for s in signals:
        if s["key"] in keys or (s["key"] in state["seen"] and not args.include_seen):
            continue
        keys.add(s["key"])
        fresh.append(s)
    rows = enrich(fresh, cfg)

    now = dt.datetime.now()
    summary = (f"Checked {', '.join(wanted)} at {now:%Y-%m-%d %H:%M}. "
               f"{len(signals)} public-company signals, {len(rows)} new and worth a look."
               + (f" Failed: {', '.join(failed)}." if failed else ""))
    subject, html_body, text_body = render(rows, cfg, summary, dod_daily_link())

    REPORTS_DIR.mkdir(exist_ok=True)
    stem = REPORTS_DIR / f"{now:%Y-%m-%d_%H%M}"
    stem.with_suffix(".html").write_text(html_body)
    stem.with_suffix(".json").write_text(json.dumps(
        [{k: v for k, v in r.items() if k != "company"} for r in rows], indent=2, default=str))
    (REPORTS_DIR / "latest.html").write_text(html_body)
    print("\n" + text_body + "\n")
    log(f"Report saved: {stem.with_suffix('.html')}")

    if args.open:
        os.system(f"open '{REPORTS_DIR / 'latest.html'}'")
    if not rows:
        log("Nothing new.")
        return 0
    if args.dry_run:
        log("Dry run: nothing sent, nothing marked as seen.")
        return 0
    sent = notify(subject, html_body, text_body, rows)
    if sent is None:
        return 0  # no channel set up yet: keep everything unseen so it alerts once one is
    if sent:
        today = dt.date.today().isoformat()
        for r in rows:
            state["seen"][r["key"]] = today
        save_state(state)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
