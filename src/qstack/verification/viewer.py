"""Command-line entry point for Docket."""

from __future__ import annotations

import argparse
from pathlib import Path

from qstack.compilation import CompilationResult
from qstack.verification.docket import _DEFAULT_OUTPUT, generate_docket as generate_docket
from qstack.verification.verifier import VerificationError, verify


def main() -> None:
    parser = argparse.ArgumentParser(description="Check a saved compilation step and export it to Docket.")
    parser.add_argument("artifact", type=Path, help="saved qstack compilation step")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=_DEFAULT_OUTPUT,
        help="HTML destination (default: %(default)s)",
    )
    parser.add_argument(
        "--witness-only",
        action="store_true",
        help="export without verification verdicts",
    )
    args = parser.parse_args()
    try:
        step = CompilationResult.load(args.artifact)
        if not args.witness_only:
            # A step read from disk has no report: check it, and render a refuted step with its report.
            try:
                step = verify(step)
            except VerificationError as error:
                step = error.result
        generate_docket(step, args.output, witness_only=args.witness_only)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")
    print(Path(args.output).resolve())


if __name__ == "__main__":
    main()
