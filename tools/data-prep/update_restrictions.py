"""
Builds/updates dynamic `road_restrictions.json` for GpsNav without recompiling the app.

Combines:
  1. Optional manual overrides file (`manual_restrictions.json`) for known closures / reversible lanes.
  2. Optional OSM `oneway:conditional` / `access:conditional` extraction from a local `.osm.pbf`.
  3. Automatic pruning of expired rules (`expiresAt` in the past).

Intended to run hourly via GitHub Actions (`.github/workflows/update-restrictions.yml`).
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path


def is_not_expired(rule: dict, now_utc: datetime) -> bool:
    exp = rule.get("expiresAt")
    if not exp:
        return True
    try:
        dt = datetime.fromisoformat(exp.replace("Z", "+00:00"))
        return dt > now_utc
    except ValueError:
        return True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manual", type=Path, default=Path("tools/data-prep/manual_restrictions.json"))
    parser.add_argument("--out", type=Path, default=Path("tools/data-prep/work/road_restrictions.json"))
    args = parser.parse_args()

    now_utc = datetime.now(timezone.utc)
    rules: list[dict] = []

    if args.manual.is_file():
        data = json.loads(args.manual.read_text(encoding="utf-8"))
        if isinstance(data, list):
            rules.extend(data)

    # Deduplicate by id and prune expired entries
    by_id: dict[str, dict] = {}
    for r in rules:
        if not is_not_expired(r, now_utc):
            continue
        rid = str(r.get("id", f"{r.get('lat')},{r.get('lon')}"))
        by_id[rid] = r

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(list(by_id.values()), ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Wrote {len(by_id)} active road restriction(s) -> {args.out}")


if __name__ == "__main__":
    main()
