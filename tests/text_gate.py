"""Verify the pinned unmodified-agent scoreboard without updating it in place."""

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument(
        "--output",
        type=Path,
        help="Write a candidate scoreboard for inspection instead of comparing with docs/corpus.json",
    )
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        report = Path(folder) / "corpus.json"
        for script, flag in [
            ("text_score", "--output"),
            ("cloudflare_selection", "--record"),
            ("rag_score", "--record"),
            ("survey_score", "--record"),
            ("offline_score", "--record"),
        ]:
            subprocess.run(
                [
                    sys.executable,
                    ROOT / "tests" / (script + ".py"),
                    args.archive.resolve(),
                    flag,
                    report,
                ],
                cwd=ROOT,
                check=True,
            )
        scored = json.loads(report.read_text())
        counts = scored["counts"]
        print(
            f"{counts['any_engine']}/{counts['text_meaningful']} text agents. {counts['e2e']} matched both engines. {counts['sdk_only']} SDK only. {counts['offline_sdk']} offline SDK only."
        )
        if args.output:
            args.output.write_bytes(report.read_bytes())
        elif scored != json.loads((ROOT / "docs/corpus.json").read_text()):
            raise SystemExit(
                "Corpus differs from the pinned report. Run with --output for review."
            )


if __name__ == "__main__":
    main()
