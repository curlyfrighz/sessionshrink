"""sessionshrink — surgically strip tool-result bloat from Claude Code .jsonl
sessions while preserving parentUuid chain integrity.

Public API:
    shrink_jsonl(input_path, output_path, *, mode="stub",
                 keep_under_tokens=2000, keep_thinking=True) -> ShrinkReport
"""
from .strip import shrink_jsonl, ShrinkReport, estimate_tokens  # noqa: F401

__version__ = "0.1.0"
