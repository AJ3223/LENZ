from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path

from lenz.config import SOURCES
from lenz.database import HistorianRepository
from lenz.models import TagIdentity

from .analysis import run_analysis
from .models import AnalysisRequest
from .study_config import (
    identity_from_dict,
    load_study,
    metadata_from_dict,
    settings_from_dict,
)


def request_from_study(
    study_path: Path,
    *,
    output: Path,
    start: datetime | None = None,
    end: datetime | None = None,
) -> tuple[object, AnalysisRequest]:
    payload = load_study(study_path)
    source = SOURCES["live"]
    repository = HistorianRepository(source)
    first, last, _rows = repository.coverage()
    if first is None or last is None:
        raise ValueError("The selected historian source contains no data.")
    catalog = {
        tuple(part.casefold() for part in tag.key): tag
        for tag in repository.list_tags()
    }
    roles = {}
    for role, role_payload in payload["roles"].items():
        if role_payload is None:
            roles[role] = None
            continue
        expected = identity_from_dict(role_payload)
        identity = catalog.get(tuple(part.casefold() for part in expected.key))
        if identity is None:
            raise ValueError(
                f"Saved role {role!r} was not found: "
                f"{expected.tag} [{expected.server} | {expected.map_name}]"
            )
        roles[role] = TagIdentity(
            tag=identity.tag,
            server=identity.server,
            map_name=identity.map_name,
            area=identity.area or expected.area,
            description=identity.description or expected.description,
            units=identity.units or expected.units,
        )
    request = AnalysisRequest(
        start=start or first,
        end=end or last,
        inlet_temperature=roles["inlet_temperature"],
        outlet_temperature=roles["outlet_temperature"],
        process_flow=roles["process_flow"],
        wash_signal=roles["wash_signal"],
        demand_signal=roles.get("demand_signal"),
        production_signal=roles.get("production_signal"),
        run_signal=roles.get("run_signal"),
        utility_pressure=roles.get("utility_pressure"),
        controller_output=roles.get("controller_output"),
        utility_path_signal=roles.get("utility_path_signal"),
        settings=settings_from_dict(payload["settings"]),
        metadata=metadata_from_dict(payload["metadata"]),
        output_directory=output,
    )
    return source, request


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a saved LENZ event study.")
    parser.add_argument("study", type=Path, help="Path to a saved study JSON file.")
    parser.add_argument("--output", type=Path, required=True, help="Result folder.")
    parser.add_argument("--start", type=datetime.fromisoformat)
    parser.add_argument("--end", type=datetime.fromisoformat)
    args = parser.parse_args()
    source, request = request_from_study(
        args.study,
        output=args.output,
        start=args.start,
        end=args.end,
    )
    summary = run_analysis(source, request)
    print(f"Status: {summary['status']}")
    print(f"Full washes: {summary['full_washes']}")
    print(f"Cleaning candidate: {summary['selected_clean_threshold']}")
    print(f"Planning candidate: {summary['selected_warning_threshold']}")
    print(f"Median warning lead: {summary['median_warning_lead_hours']}")
    print(f"Report: {request.output_directory / 'report.html'}")


if __name__ == "__main__":
    main()
