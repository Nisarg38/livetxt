"""Combine two full gate logs. Reject incomplete, mixed or failed evidence."""

import hashlib
import json
import sys
from pathlib import Path

from gate import FILES, MEDIA


def read_report(path):
    (report,) = [
        json.loads(line.removeprefix("GATE_REPORT "))
        for line in path.read_text().splitlines()
        if line.startswith("GATE_REPORT ")
    ]
    if report["unexpected_failures"]:
        raise ValueError(f"{path}: unexpected failures")
    if (
        report["gate_sha256"]
        != hashlib.sha256(Path(__file__).with_name("gate.py").read_bytes()).hexdigest()
    ):
        raise ValueError(f"{path}: different gate revision")
    groups = {
        "archive": set(FILES),
        "supplemental": {"state_tracking.py", "agent_transfer.py"},
        "configured": {"frontdesk/agent.py", "healthcare/agent.py"},
    }
    for group, keys in groups.items():
        if set(report[group]) != keys:
            raise ValueError(f"{path}: incomplete {group}")
    for name in MEDIA:
        if report["archive"][name]["outcome"] != "required_media_refusal":
            raise ValueError(f"{path}: media refusal absent for {name}")
    return report


def matrix(first, second):
    reports = [read_report(path) for path in (first, second)]
    if reports[0]["sdk"] == reports[1]["sdk"] or "1.8.11" not in {
        r["sdk"] for r in reports
    }:
        raise ValueError("Need the baseline SDK and a distinct comparison SDK")
    if reports[0]["archive_sha256"] != reports[1]["archive_sha256"]:
        raise ValueError("Different example archives")
    return reports


if __name__ == "__main__":
    print(json.dumps(matrix(*map(Path, sys.argv[1:])), indent=2, sort_keys=True))
