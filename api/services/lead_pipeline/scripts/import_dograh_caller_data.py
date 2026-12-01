"""Import the standalone dograh_caller's data into the Lead Pipeline.

Stop the old caller first (its dashboard, pull_leads.py and main.py), so it
cannot dial or pull while its files are imported.

Dry run (default) - reads everything, writes nothing, prints what it would do::

    source venv/bin/activate && set -a && source api/.env && set +a \\
        && python -m api.services.lead_pipeline.scripts.import_dograh_caller_data --org-id 1 \\
           --services-yaml ../dograh_caller/services.yaml \\
           --map-service draftliner=2 --map-service paradise=3 \\
           --caller-folder dc=../dograh_caller/output \\
           --caller-folder root=../output \\
           --lead-sheet ../recovered_data_2026-11-17.xlsx

Apply::

    ... same command ... --apply

``--timezone`` is the zone the caller's spreadsheet times were written in
(they carry no zone); default: this computer's time zone.
"""

import argparse
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from api.db import db_client
from api.services.lead_pipeline.legacy_importer import (
    ImportReport,
    import_caller_folder,
    import_lead_sheet,
)
from api.services.lead_pipeline.services_yaml import import_services_yaml


def _pairs(values, what):
    out = {}
    for value in values or []:
        if "=" not in value:
            sys.exit(f"--{what} expects name=value, got {value!r}")
        key, val = value.split("=", 1)
        out[key.strip()] = val.strip()
    return out


async def main(args) -> int:
    org = args.org_id
    if await db_client.get_organization_by_id(org) is None:
        print(f"Organization {org} not found")
        return 2
    report = ImportReport()
    if args.services_yaml:
        text = Path(args.services_yaml).read_text(encoding="utf-8")
        mapping = {
            k: int(v) for k, v in _pairs(args.map_service, "map-service").items()
        }
        if args.apply:
            services = await import_services_yaml(
                db_client, org, text, workflow_map=mapping
            )
            print("Services:", json.dumps(services, indent=2))
        else:
            from api.services.lead_pipeline.services_yaml import parse_services_yaml

            print(
                "Services (dry run):",
                [s["service_key"] for s in parse_services_yaml(text)],
                "mapped to",
                mapping,
            )
    # The caller wrote its spreadsheet times in the local time of the machine it ran on.
    zone = (
        ZoneInfo(args.timezone) if args.timezone else datetime.now().astimezone().tzinfo
    )
    for namespace, folder in _pairs(args.caller_folder, "caller-folder").items():
        await import_caller_folder(
            db_client,
            org,
            Path(folder),
            namespace,
            zone=zone,
            dry_run=not args.apply,
            report=report,
        )
    for sheet in args.lead_sheet or []:
        await import_lead_sheet(
            db_client, org, Path(sheet), dry_run=not args.apply, report=report
        )
    print(("APPLIED" if args.apply else "DRY RUN (nothing written)") + ":")
    print(json.dumps(report.as_dict(), indent=2))
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--org-id", type=int, required=True)
    parser.add_argument("--services-yaml")
    parser.add_argument(
        "--map-service", action="append", help="service_key=workflow_id in this Dograh"
    )
    parser.add_argument(
        "--caller-folder",
        action="append",
        help="namespace=path to a dograh_caller output folder",
    )
    parser.add_argument(
        "--lead-sheet",
        action="append",
        help="a stand-alone lead list (.xlsx/.csv/.json)",
    )
    parser.add_argument(
        "--timezone",
        default=None,
        help="Zone of the caller's spreadsheet times, e.g. Asia/Karachi (default: this computer's zone)",
    )
    parser.add_argument("--apply", action="store_true")
    sys.exit(asyncio.run(main(parser.parse_args())))
