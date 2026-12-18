"""Collect Tokyo public-coordinate provider samples; never auto-approve a provider."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import json
from pathlib import Path

from core.journey_providers import NavitimeProvider, SAMPLE_IDS, TRANSIT_VERSION, utc_now
from core.service_errors import ServiceError
from core.trip import TOKYO, minutes
from core.trip_transport import connection


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=Path("docs/journey-transport-cases.json"))
    parser.add_argument("--date", default=datetime.now(TOKYO).date().isoformat())
    parser.add_argument("--live", action="store_true", help="Explicitly issue up to six charged NAVITIME queries")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    cases = json.loads(args.cases.read_text())
    if len(cases) != 6 or {c["id"] for c in cases} != SAMPLE_IDS:
        parser.error("Requires all six distinct Tokyo sample scenarios")
    provider = NavitimeProvider()
    if args.live and not provider.capability()["configured"]:
        parser.error("NAVITIME_RAPIDAPI_KEY is not configured; no requests sent")
    start = datetime.fromisoformat(args.date).date()
    reviewed = utc_now()
    report = {"provider": "navitime", "policy_version": TRANSIT_VERSION, "status": "pending",
              "review_id": "", "reviewed_at": reviewed.isoformat(),
              "expires_at": (reviewed + timedelta(days=30)).isoformat(),
              "mode": "live" if args.live else "dry_run", "samples": []}
    for case in cases:
        day = start + timedelta(days=(5 - start.weekday()) % 7) if case.get("weekend") else start
        origin = {"id": "sample_start", "lat": case["from_coord"][0], "lon": case["from_coord"][1]}
        destination = {"id": "sample_goal", "lat": case["to_coord"][0], "lon": case["to_coord"][1]}
        leg = connection(origin, destination, "transit", {}, day_date=day.isoformat(), departure_min=minutes(case["departure"]))
        sample = {"id": case["id"], "passed": False, "evidence": "", "request": leg, "result": None,
                  "review_note": "需人工对照提供方、官方时刻表与现场条件；失败／无路线需记录降级行为"}
        if args.live:
            try:
                sample["result"] = provider.query(leg)
            except ServiceError as exc:
                sample["result"] = {"error": exc.payload()}
        report["samples"].append(sample)
    value = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(value + "\n")
        print(f"Collected {len(cases)} {report['mode']} scenarios; status remains pending. Report: {args.output}")
    else:
        print(value)


if __name__ == "__main__":
    main()
