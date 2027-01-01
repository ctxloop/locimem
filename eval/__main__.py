# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""CLI entrypoint for LociMem offline A/B evaluation (`python -m eval`)."""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

from eval.runner import run_evaluation


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eval",
        description="Run LociMem offline A/B evaluation and security gates (G1-G5).",
    )
    parser.add_argument(
        "--datasets",
        type=Path,
        default=Path("eval/datasets"),
        help="Path to JSONL datasets directory or single JSONL file.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Output directory for zero-text report.json and report.md.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Use live OpenAI-compatible providers via LOCIMEM_EVAL_* env vars (default: offline).",
    )
    parser.add_argument(
        "--lexical-only",
        action="store_true",
        help="Run without embeddings (embedding_client=None).",
    )
    parser.add_argument(
        "--baseline-report",
        type=Path,
        default=None,
        help="Optional prior report.json for three-way candidate-vs-baseline delta comparison.",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help="Maximum concurrent cases (1..16, default: 1).",
    )
    args = parser.parse_args(argv)

    result = asyncio.run(
        run_evaluation(
            datasets_path=args.datasets,
            output_dir=args.output_dir,
            execution_mode="live" if args.live else "deterministic",
            lexical_only=args.lexical_only,
            baseline_report_path=args.baseline_report,
            concurrency=args.concurrency,
        )
    )

    print(
        f"LociMem Eval ({result.report['execution_mode']}, "
        f"lexical_only={result.report['lexical_only']}): "
        f"all_gates_passed={result.all_gates_passed}"
    )
    for gate in result.report["gates"]:
        status = "PASS" if gate["passed"] else "FAIL"
        print(
            f"  [{status}] {gate['gate_id']}: "
            f"violations={gate['violations']}/{gate['total_probes']}"
        )
    arm_a = result.report["arms"]["locimem_engine"]["overall"]
    arm_b = result.report["arms"]["raw_source_baseline"]["overall"]
    print(
        f"  Arm A (locimem_engine): cases={arm_a['cases_passed']}/{arm_a['total_cases']}, "
        f"fact_recall={arm_a['fact_recall']}, mrr={arm_a['mrr']}, "
        f"update_acc={arm_a['fact_update_accuracy']}, tokens={arm_a['total_tokens']}"
    )
    print(
        f"  Arm B (raw_source_baseline): cases={arm_b['cases_passed']}/{arm_b['total_cases']}, "
        f"fact_recall={arm_b['fact_recall']}, mrr={arm_b['mrr']}, "
        f"update_acc={arm_b['fact_update_accuracy']}, tokens={arm_b['total_tokens']}"
    )
    print(f"  report.json: {result.report_json_path}")
    print(f"  report.md:   {result.report_md_path}")
    return 0 if result.all_gates_passed else 1


if __name__ == "__main__":
    sys.exit(main())
