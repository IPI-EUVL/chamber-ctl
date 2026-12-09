from __future__ import annotations

import argparse
import os
from pathlib import Path

from chamber_ctl.data.legacy_batch_migration import (
    DEFAULT_LEGACY_BATCH_INFERENCE_POLICY,
    LegacyBatchInferencePolicy,
    scan_legacy_batch_evidence,
    write_legacy_batch_migration_report,
)


def _default_data_path() -> Path | None:
    root = os.environ.get("EUVL_PATH")
    return None if not root else Path(root) / "datasets"


def _positive_minutes(value: str) -> int:
    minutes = int(value)
    if minutes < 1:
        raise argparse.ArgumentTypeError("minutes must be positive")
    return minutes


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Inventory historical exposure evidence and infer conservative legacy batch cohorts. "
            "The source dataset is always opened read-only."
        ),
        epilog=(
            "No batch UUIDs, tags, registries, or run resources are changed. Without --output, "
            "the command is a dry run and prints only a summary."
        ),
    )
    parser.add_argument(
        "data_path",
        nargs="?",
        type=Path,
        default=_default_data_path(),
        help="Dataset directory containing library.sqlite3 (defaults to %%EUVL_PATH%%\\datasets).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Write a separate versioned JSON analysis product to this path.",
    )
    parser.add_argument(
        "--replace-output",
        action="store_true",
        help="Atomically replace an existing output product; source run evidence remains untouched.",
    )
    parser.add_argument(
        "--max-gap-minutes",
        type=_positive_minutes,
        default=DEFAULT_LEGACY_BATCH_INFERENCE_POLICY.max_gap_seconds // 60,
        help="Maximum gap between adjacent inferred cohort runs (default: 30).",
    )
    args = parser.parse_args()
    if args.data_path is None:
        parser.error("data_path is required when EUVL_PATH is not set")
    if args.replace_output and args.output is None:
        parser.error("--replace-output requires --output")

    policy = LegacyBatchInferencePolicy(max_gap_seconds=args.max_gap_minutes * 60)
    report = scan_legacy_batch_evidence(
        args.data_path,
        policy=policy,
        progress=lambda completed, total: print(
            f"scanned={completed}/{total}",
            flush=True,
        ),
    )
    print(f"source_fingerprint={report.source_fingerprint_sha256}")
    print(
        f"runs={len(report.runs)} authoritative={report.authoritative_run_count} "
        f"inferred_cohorts={len(report.inferred_cohorts)} "
        f"inferred_runs={report.inferred_run_count} ungrouped={report.ungrouped_run_count}"
    )
    print(
        f"policy={policy.policy_id}@{policy.version} policy_hash={policy.policy_hash} "
        f"max_gap_seconds={policy.max_gap_seconds} max_span_seconds={policy.max_cohort_span_seconds}"
    )
    if args.output is None:
        print("Dry run only; pass --output to write the separate migration product.")
    else:
        destination = write_legacy_batch_migration_report(
            report,
            args.output,
            replace_existing=args.replace_output,
        )
        print(f"wrote={destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())