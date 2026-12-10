#!/usr/bin/env python3
"""
Pull/sync all Friday metrics (`metrics.json`) and chat histories (`trajectory.jsonl`)
from Jarvis/logs/daily_20_runs and ~/.friday/runs into friday-metrics-server/data/.
"""

import argparse
import shutil
from pathlib import Path
from typing import List

HERE = Path(__file__).resolve().parent
DEFAULT_SOURCES = [
    ("daily_20_runs", HERE.parent / "Jarvis" / "logs" / "daily_20_runs"),
    ("friday_runs", Path.home() / ".friday" / "runs"),
]
TARGET_FILES = ("metrics.json", "trajectory.jsonl", "report.json")


def pull_all(dest_dir: Path, sources: List[tuple[str, Path]]) -> tuple[int, int]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    copied_runs = 0
    copied_files = 0

    for source_name, src_root in sources:
        if not src_root.exists():
            continue
        for metrics_file in sorted(src_root.rglob("metrics.json")):
            run_dir = metrics_file.parent
            rel = run_dir.relative_to(src_root)
            # Preserve session/task hierarchy; prefix with source if flat
            parts = rel.parts
            if len(parts) == 1:
                out_dir = dest_dir / source_name / parts[0]
            else:
                out_dir = dest_dir / rel
            out_dir.mkdir(parents=True, exist_ok=True)
            copied_runs += 1

            for fname in TARGET_FILES:
                src_file = run_dir / fname
                if src_file.is_file():
                    dst_file = out_dir / fname
                    if not dst_file.exists() or src_file.stat().st_mtime > dst_file.stat().st_mtime:
                        shutil.copy2(src_file, dst_file)
                        copied_files += 1

    return copied_runs, copied_files


def main() -> int:
    parser = argparse.ArgumentParser(description="Pull Friday metrics and trajectories into data/")
    parser.add_argument("--dest", default=str(HERE / "data"), help="Destination directory")
    args = parser.parse_args()

    dest = Path(args.dest).expanduser().resolve()
    runs, files = pull_all(dest, DEFAULT_SOURCES)
    print(f"Synced {runs} run(s) ({files} updated file(s)) -> {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
