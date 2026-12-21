"""
Hourly aggregator for dynamic `road_restrictions.json` used by GpsNav (no app recompile needed).

Combines 3 sources gracefully (if one upstream times out, others still succeed):
  1. Manual rules (`tools/data-prep/manual_restrictions.json`)
  2. Kyiv City Open Data GeoJSON API (КМДА — roadClosures ArcGIS REST endpoint)
  3. OpenStreetMap Overpass API (Ukraine `oneway:conditional` / `access:conditional`)

Output schema consumed by Android `RoadRestrictionsStore.kt`:
  {
    "id": "...",
    "type": "CLOSED" | "REVERSIBLE_ONEWAY" | "ROADWORK",
    "street": "...",
    "lat": 50.4501,
    "lon": 30.5234,
    "radiusM": 150,
    "allowedBearingDeg": null | 0..360,
    "schedule": { "days": [1..7], "from": "07:00", "to": "11:00" },   // optional
    "expiresAt": "2027-01-15T23:59:00Z",                               // optional
    "reason": "..."
  }
"""
from __future__ import annotations

import argparse
import json
import re
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

KYIV_CLOSURES_URL = (
    "https://gisserver.kyivcity.gov.ua/mayno/rest/services/KYIV_API/"
    "%D0%9F%D0%B5%D1%80%D0%B5%D0%BA%D1%80%D0%B8%D1%82%D1%82%D1%8F/MapServer/0/query"
    "?where=1%3D1&outFields=*&outSR=4326&f=geojson"
)

OVERPASS_URL = "https://overpass-api.de/api/interpreter"
OVERPASS_QUERY = """
[out:json][timeout:25];
area["ISO3166-1"="UA"]->.ua;
(
  way(area.ua)["oneway:conditional"];
  way(area.ua)["access:conditional"];
);
out center 250;
""".strip()

DAY_MAP = {"Mo": 1, "Tu": 2, "We": 3, "Th": 4, "Fr": 5, "Sa": 6, "Su": 7}
TIME_RE = re.compile(r"(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})")
DAY_RANGE_RE = re.compile(r"\b(Mo|Tu|We|Th|Fr|Sa|Su)-(Mo|Tu|We|Th|Fr|Sa|Su)\b")
SINGLE_DAY_RE = re.compile(r"\b(Mo|Tu|We|Th|Fr|Sa|Su)\b")


def fetch_json(url: str, data: bytes | None = None, timeout: int = 20) -> dict | None:
    req = urllib.request.Request(
        url,
        data=data,
        headers={"User-Agent": "ua-road-data/1.0 (+https://github.com/Takatochi/ua-road-data)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        print(f"[warn] fetch failed ({url[:60]}...): {exc}")
        return None


def geometry_center(geom: dict | None) -> tuple[float, float] | None:
    if not geom:
        return None
    gtype = geom.get("type")
    coords = geom.get("coordinates")
    if not coords:
        return None
    if gtype == "Point":
        return float(coords[1]), float(coords[0])
    pts: list[tuple[float, float]] = []

    def walk(node: object) -> None:
        if isinstance(node, list) and len(node) >= 2 and isinstance(node[0], (int, float)) and isinstance(node[1], (int, float)):
            pts.append((float(node[1]), float(node[0])))
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(coords)
    if not pts:
        return None
    return sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)


def fetch_kyiv_closures() -> list[dict]:
    data = fetch_json(KYIV_CLOSURES_URL, timeout=20)
    if not data:
        return []
    out: list[dict] = []
    for idx, feat in enumerate(data.get("features", [])):
        center = geometry_center(feat.get("geometry"))
        if not center:
            continue
        props = feat.get("properties") or {}
        street = str(
            props.get("address")
            or props.get("ADDRESS")
            or props.get("street")
            or props.get("NAME")
            or props.get("name")
            or "Перекриття (Київ)"
        ).strip()
        reason = str(
            props.get("description")
            or props.get("DESCRIPTION")
            or props.get("reason")
            or props.get("TYPE")
            or "Дорожні роботи (КМДА)"
        ).strip()
        raw_type = (street + " " + reason).lower()
        rtype = "ROADWORK" if ("ремонт" in raw_type or "робот" in raw_type) else "CLOSED"
        fid = props.get("OBJECTID") or props.get("id") or idx
        out.append(
            {
                "id": f"kyiv-{fid}",
                "type": rtype,
                "street": street[:100],
                "lat": round(center[0], 6),
                "lon": round(center[1], 6),
                "radiusM": 150,
                "reason": reason[:140],
            }
        )
    print(f"[ok] Kyiv City GIS: {len(out)} item(s)")
    return out


def parse_osm_schedule(cond_value: str) -> dict | None:
    m_time = TIME_RE.search(cond_value)
    if not m_time:
        return None
    days: set[int] = set()
    for d1, d2 in DAY_RANGE_RE.findall(cond_value):
        a, b = DAY_MAP[d1], DAY_MAP[d2]
        if a <= b:
            days.update(range(a, b + 1))
        else:
            days.update(range(a, 8))
            days.update(range(1, b + 1))
    if not days:
        for d in SINGLE_DAY_RE.findall(cond_value):
            days.add(DAY_MAP[d])
    return {"days": sorted(days), "from": m_time.group(1), "to": m_time.group(2)}


def fetch_osm_conditionals() -> list[dict]:
    payload = urllib.parse.urlencode({"data": OVERPASS_QUERY}).encode("utf-8")
    data = fetch_json(OVERPASS_URL, data=payload, timeout=30)
    if not data:
        return []
    out: list[dict] = []
    for el in data.get("elements", []):
        center = el.get("center")
        if not center:
            continue
        tags = el.get("tags") or {}
        oneway_cond = tags.get("oneway:conditional")
        access_cond = tags.get("access:conditional")
        raw_cond = oneway_cond or access_cond
        if not raw_cond:
            continue
        schedule = parse_osm_schedule(raw_cond)
        street = str(tags.get("name") or tags.get("name:uk") or "Обмеження за розкладом")
        rtype = "REVERSIBLE_ONEWAY" if oneway_cond else "CLOSED"
        entry: dict = {
            "id": f"osm-way-{el.get('id')}",
            "type": rtype,
            "street": street[:100],
            "lat": round(float(center["lat"]), 6),
            "lon": round(float(center["lon"]), 6),
            "radiusM": 120,
            "reason": f"OSM: {raw_cond[:120]}",
        }
        if schedule:
            entry["schedule"] = schedule
        out.append(entry)
    print(f"[ok] OSM Overpass conditionals: {len(out)} item(s)")
    return out


def is_not_expired(rule: dict, now_utc: datetime) -> bool:
    exp = rule.get("expiresAt")
    if not exp:
        return True
    try:
        dt = datetime.fromisoformat(str(exp).replace("Z", "+00:00"))
        return dt > now_utc
    except ValueError:
        return True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manual", type=Path, default=Path("tools/data-prep/manual_restrictions.json"))
    parser.add_argument("--out", type=Path, default=Path("tools/data-prep/work/road_restrictions.json"))
    parser.add_argument("--skip-remote", action="store_true")
    args = parser.parse_args()

    now_utc = datetime.now(timezone.utc)
    collected: list[dict] = []

    if args.manual.is_file():
        raw = json.loads(args.manual.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            collected.extend(raw)
            print(f"[ok] Manual overrides: {len(raw)} item(s)")

    if not args.skip_remote:
        collected.extend(fetch_kyiv_closures())
        collected.extend(fetch_osm_conditionals())

    by_id: dict[str, dict] = {}
    for r in collected:
        if not is_not_expired(r, now_utc):
            continue
        rid = str(r.get("id", f"{r.get('lat')},{r.get('lon')}"))
        by_id[rid] = r

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(list(by_id.values()), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {len(by_id)} active road restriction(s) -> {args.out}")


if __name__ == "__main__":
    main()
