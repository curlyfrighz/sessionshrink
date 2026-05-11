"""CLI for sessionshrink.

Usage:
    sessionshrink INPUT.jsonl [-o OUTPUT.jsonl] [--mode stub|drop]
                         [--keep-under-tokens N] [--no-thinking]
                         [--dry-run]

If -o is omitted, writes to INPUT.shrunk.jsonl alongside the input.
"""
from __future__ import annotations

import argparse
import pathlib
import sys

from . import __version__
from .strip import shrink_jsonl


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="sessionshrink",
        description="Strip heavy tool_result bloat from Claude Code .jsonl sessions.",
    )
    p.add_argument("input", help="Path to the .jsonl session file")
    p.add_argument("-o", "--output", default=None,
                   help="Output path (default: <input>.shrunk.jsonl)")
    p.add_argument("--mode", choices=["stub", "drop"], default="stub",
                   help="stub (default) preserves chain + adds breadcrumb; "
                        "drop removes tool_use/result pairs entirely")
    p.add_argument("--keep-under-tokens", type=int, default=2000,
                   help="tool_results below this estimated token size are "
                        "kept untouched (default: 2000)")
    p.add_argument("--no-thinking", action="store_true",
                   help="(drop mode only) also drop thinking-only entries")
    p.add_argument("--dry-run", action="store_true",
                   help="Compute the report without writing the output file")
    p.add_argument("--version", action="version", version=f"sessionshrink {__version__}")
    args = p.parse_args(argv)

    in_path = pathlib.Path(args.input)
    if not in_path.exists():
        sys.exit(f"ERROR: input not found: {in_path}")

    if args.output:
        out_path = pathlib.Path(args.output)
    else:
        out_path = in_path.with_suffix(".shrunk.jsonl")

    if args.dry_run:
        # Write to /tmp, read report, delete.
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".jsonl", delete=False) as tmp:
            tmp_path = pathlib.Path(tmp.name)
        try:
            report = shrink_jsonl(
                in_path, tmp_path,
                mode=args.mode, keep_under_tokens=args.keep_under_tokens,
                keep_thinking=not args.no_thinking,
            )
            print(report)
            print("(dry-run — no output written)")
        finally:
            tmp_path.unlink(missing_ok=True)
        return

    report = shrink_jsonl(
        in_path, out_path,
        mode=args.mode, keep_under_tokens=args.keep_under_tokens,
        keep_thinking=not args.no_thinking,
    )
    print(report)


if __name__ == "__main__":
    main()
