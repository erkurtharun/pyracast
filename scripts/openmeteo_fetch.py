import argparse
import json
import os
import sys
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime

import django
import httpx

from pyracast.openmeteo.access import configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.fetch import fetch_by_lead, fetch_newest, fetch_run
from pyracast.openmeteo.series import (
    REQUIRED,
    VARIABLES,
    HourWindow,
    IncompleteSeries,
    Model,
    ModelSeries,
    Point,
    validate_utc_hour,
)


def _point(raw: str) -> Point:
    try:
        latitude, longitude = raw.split(",")
        return Point(float(latitude), float(longitude))
    except ValueError:
        raise argparse.ArgumentTypeError("Use latitude,longitude in decimal degrees.") from None


def _hour(raw: str) -> datetime:
    try:
        value = datetime.fromisoformat(raw)
        validate_utc_hour(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Use a UTC hour such as 2026-11-30T12:00Z.") from None
    return value


def _report(result: ModelSeries | IncompleteSeries) -> dict[str, object]:
    report: dict[str, object] = {
        "mode": result.mode,
        "model": result.model,
        "window": asdict(result.window),
        "requests": [
            asdict(record) | {"params": dict(record.params)} for record in result.requests
        ],
        "missing": [asdict(cell) for cell in result.missing],
        "cell": None,
        "hours": 0,
        "runs": None,
        "lead_days": None,
        "run": None,
        "ranges": {},
    }
    if isinstance(result, ModelSeries):
        ranges = {}
        for variable in VARIABLES:
            values = [
                value for hour in result.hours if (value := hour.values[variable]) is not None
            ]
            ranges[variable] = {"min": min(values, default=None), "max": max(values, default=None)}
        report.update(
            cell=asdict(result.cell),
            hours=len(result.hours),
            runs=None if result.runs is None else [asdict(run) for run in result.runs],
            lead_days=result.lead_days,
            run=result.run,
            ranges=ranges,
        )
    return report


def main(argv: Sequence[str] | None = None, *, transport: httpx.BaseTransport | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch hourly Open-Meteo values for one model.")
    parser.add_argument("--model", type=Model, choices=list(Model), required=True)
    parser.add_argument("--point", type=_point, metavar="LAT,LON", required=True)
    parser.add_argument("--start", type=_hour, required=True)
    parser.add_argument("--end", type=_hour, required=True)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--lead", type=int, choices=range(1, 8))
    selection.add_argument("--run", type=_hour)
    args = parser.parse_args(argv)

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "pyracast.settings")
    django.setup()

    def now() -> datetime:
        return datetime.now(UTC)

    try:
        access = configured_access()
        window = HourWindow(args.start, args.end)
        if args.lead is not None:
            result = fetch_by_lead(
                access, args.model, args.point, window, args.lead, now=now, transport=transport
            )
        elif args.run is not None:
            result = fetch_run(
                access, args.model, args.point, args.run, window, now=now, transport=transport
            )
        else:
            result = fetch_newest(
                access, args.model, args.point, window, now=now, transport=transport
            )
    except ValueError as error:
        parser.error(str(error))
    except OpenMeteoError as error:
        print(f"{error.code} {error.reason}" if error.reason else error.code, file=sys.stderr)
        return 2

    incomplete = any(cell.variable in REQUIRED for cell in result.missing)
    report = (
        IncompleteSeries(result.model, result.mode, result.window, result.missing, result.requests)
        if incomplete
        else result
    )
    print(json.dumps(_report(report), default=datetime.isoformat, indent=2))
    return int(incomplete)


if __name__ == "__main__":
    raise SystemExit(main())
