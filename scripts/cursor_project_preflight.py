"""Capture Hub's offline Cursor observations and assemble the runtime receipt."""

import argparse
from pathlib import Path

from pydantic import ValidationError

from hub.services import epic_plan_project_review_preflight as preflight
from hub.services import epic_plan_project_review_transport as transport


def _read_observation(path: Path) -> preflight.Observation:
    with path.open("rb") as stream:
        raw = stream.read(16385)
    if len(raw) > 16384:
        raise ValueError("preflight observation exceeds its size limit")
    try:
        return preflight.Observation.model_validate_json(raw)
    except ValidationError:
        raise ValueError("invalid project Cursor observation") from None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("settings", help="Print the account and wire fingerprints")
    actions.add_parser("capture", help="Read the current offline observation")
    prepare = actions.add_parser(
        "assemble", help="Verify two observations and print the runtime JSON"
    )
    prepare.add_argument("denied", type=Path)
    prepare.add_argument("accepted", type=Path)
    args = parser.parse_args()
    route = transport.configured_route()
    if route is None:
        parser.error(
            "the project Cursor route is not configured for this installed release"
        )
    if args.action == "settings":
        print(f"account_fingerprint={route.account_fingerprint}")
        print(f"subscription_terms_fingerprint={route.terms_fingerprint}")
        return 0
    result: preflight.Observation | preflight.PhysicalReceipt
    try:
        if args.action == "capture":
            result = preflight.capture(route)
        else:
            result = preflight.assemble(
                route, _read_observation(args.denied), _read_observation(args.accepted)
            )
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(result.model_dump_json(indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
