"""Core stripping logic. Walks a Claude Code .jsonl, replaces heavy
tool_result content with breadcrumb stubs, leaves parentUuid chain
intact. Optional aggressive `drop` mode removes tool_use/tool_result
pairs entirely and rewrites the chain.

Schema notes (empirically verified from real .jsonl):
  - Each tool_use is its OWN assistant entry. Its message.content is a
    list containing one block of type "tool_use".
  - Each tool_result is its OWN user entry. Its message.content is a
    list containing one block of type "tool_result".
  - thinking is its OWN assistant entry.
  - Real human prompts are user entries with message.content as a string
    OR a list with "text" blocks.
  - Real assistant text responses have message.content as a list with
    "text" blocks (and sometimes mixed with tool_use; we handle both).

This module is mechanism-only. Callers decide thresholds and mode.
"""
from __future__ import annotations

import json
import pathlib
from dataclasses import dataclass, field
from typing import Iterable


# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------

@dataclass
class ShrinkReport:
    """Summary of what shrink_jsonl did."""
    input_path: str
    output_path: str
    mode: str
    entries_in: int = 0
    entries_out: int = 0
    tool_results_stubbed: int = 0
    tool_results_kept_small: int = 0
    tool_use_results_dropped: int = 0  # drop-mode only
    chars_in: int = 0
    chars_out: int = 0

    @property
    def chars_saved(self) -> int:
        return self.chars_in - self.chars_out

    @property
    def pct_saved(self) -> float:
        if not self.chars_in:
            return 0.0
        return 100.0 * self.chars_saved / self.chars_in

    def __str__(self) -> str:
        return (
            f"sessionshrink: {self.input_path} -> {self.output_path}\n"
            f"  mode: {self.mode}\n"
            f"  entries: {self.entries_in} in -> {self.entries_out} out\n"
            f"  tool_results stubbed: {self.tool_results_stubbed}\n"
            f"  tool_results kept (small): {self.tool_results_kept_small}\n"
            f"  tool_use/result pairs dropped: {self.tool_use_results_dropped}\n"
            f"  chars: {self.chars_in:,} -> {self.chars_out:,} "
            f"({self.pct_saved:.1f}% saved)"
        )


# ---------------------------------------------------------------------------
# Token estimation (rough — Claude tokenization ≈ 3.7 chars/token; rounding
# up to 4 is conservative for threshold math)
# ---------------------------------------------------------------------------

def _content_chars(content) -> int:
    """Char count of message.content, handling string OR list-of-blocks."""
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        total = 0
        for blk in content:
            if not isinstance(blk, dict):
                continue
            t = blk.get("type")
            if t == "text":
                total += len(blk.get("text") or "")
            elif t == "thinking":
                total += len(blk.get("thinking") or "")
            elif t == "tool_use":
                inp = blk.get("input")
                total += len(json.dumps(inp)) if inp else 0
            elif t == "tool_result":
                inner = blk.get("content")
                if isinstance(inner, str):
                    total += len(inner)
                elif isinstance(inner, list):
                    for b in inner:
                        if isinstance(b, dict):
                            if b.get("type") == "text":
                                total += len(b.get("text") or "")
                            elif b.get("type") == "image":
                                src = b.get("source") or {}
                                # base64 image bytes — count the data length
                                total += len(src.get("data") or "")
        return total
    return 0


def estimate_tokens(content) -> int:
    """Char-to-token estimate. Conservative."""
    return _content_chars(content) // 4


# ---------------------------------------------------------------------------
# Block-level classification
# ---------------------------------------------------------------------------

def _is_tool_result_block(blk: dict) -> bool:
    return isinstance(blk, dict) and blk.get("type") == "tool_result"


def _is_tool_use_block(blk: dict) -> bool:
    return isinstance(blk, dict) and blk.get("type") == "tool_use"


def _is_thinking_block(blk: dict) -> bool:
    return isinstance(blk, dict) and blk.get("type") == "thinking"


def _stub_text_for_tool_result(orig: dict, *, original_chars: int,
                               original_tokens: int) -> str:
    """Build a breadcrumb stub describing the removed tool_result. Tries to
    name the tool that produced it (when discoverable from sibling tool_use)
    — but the tool_result block itself doesn't carry the tool name, only
    the tool_use_id, so we just report sizes here.
    """
    tu_id = orig.get("tool_use_id", "?")
    return (
        f"[sessionshrink: tool_result content stripped — tool_use_id={tu_id}, "
        f"was {original_chars:,} chars / ~{original_tokens:,} tokens. "
        f"The assistant's response that followed this result is preserved "
        f"and encodes the relevant takeaways.]"
    )


# ---------------------------------------------------------------------------
# Stub-mode rewrite (chain-preserving)
# ---------------------------------------------------------------------------

def _shrink_entry_stub_mode(entry: dict, *, keep_under_tokens: int,
                            report: ShrinkReport) -> dict:
    """Return the (possibly rewritten) entry. Stub mode only modifies the
    content of tool_result blocks over the token threshold; never deletes
    entries; never touches parentUuid."""
    msg = entry.get("message")
    if not isinstance(msg, dict):
        return entry
    content = msg.get("content")
    if not isinstance(content, list):
        return entry

    new_blocks = []
    rewritten = False
    for blk in content:
        if _is_tool_result_block(blk):
            inner = blk.get("content")
            inner_chars = 0
            if isinstance(inner, str):
                inner_chars = len(inner)
            elif isinstance(inner, list):
                for b in inner:
                    if isinstance(b, dict):
                        if b.get("type") == "text":
                            inner_chars += len(b.get("text") or "")
                        elif b.get("type") == "image":
                            inner_chars += len((b.get("source") or {}).get("data") or "")
            inner_tokens = inner_chars // 4
            if inner_tokens >= keep_under_tokens:
                stub_text = _stub_text_for_tool_result(
                    blk, original_chars=inner_chars, original_tokens=inner_tokens)
                new_blk = dict(blk)
                new_blk["content"] = [{"type": "text", "text": stub_text}]
                new_blocks.append(new_blk)
                rewritten = True
                report.tool_results_stubbed += 1
            else:
                new_blocks.append(blk)
                report.tool_results_kept_small += 1
        else:
            new_blocks.append(blk)

    if rewritten:
        new_msg = dict(msg)
        new_msg["content"] = new_blocks
        new_entry = dict(entry)
        new_entry["message"] = new_msg
        return new_entry
    return entry


# ---------------------------------------------------------------------------
# Drop-mode rewrite (chain-rewriting)
# ---------------------------------------------------------------------------

def _walk_drop_mode(entries: list[dict], *, keep_under_tokens: int,
                    keep_thinking: bool, report: ShrinkReport) -> list[dict]:
    """Build the set of (tool_use_id, tool_use_entry_uuid, tool_result_entry_uuid)
    triples where the result exceeds the threshold. Drop both entries for those
    pairs. Rewrite parentUuid on the next surviving entry to point upstream.

    Optionally also drop thinking entries.
    """
    # First pass: gather tool_use_id -> (use_idx, result_idx, result_chars)
    pairs: dict[str, dict] = {}
    for idx, entry in enumerate(entries):
        msg = entry.get("message")
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for blk in content:
            if _is_tool_use_block(blk):
                tu_id = blk.get("id")
                if tu_id:
                    pairs.setdefault(tu_id, {})["use_idx"] = idx
            elif _is_tool_result_block(blk):
                tu_id = blk.get("tool_use_id")
                if tu_id:
                    inner = blk.get("content")
                    chars = 0
                    if isinstance(inner, str):
                        chars = len(inner)
                    elif isinstance(inner, list):
                        for b in inner:
                            if isinstance(b, dict):
                                if b.get("type") == "text":
                                    chars += len(b.get("text") or "")
                                elif b.get("type") == "image":
                                    chars += len((b.get("source") or {}).get("data") or "")
                    pairs.setdefault(tu_id, {})["result_idx"] = idx
                    pairs[tu_id]["result_chars"] = chars

    # Drop set: indices to drop
    drop_idx: set[int] = set()
    for tu_id, info in pairs.items():
        rc = info.get("result_chars", 0)
        ri = info.get("result_idx")
        ui = info.get("use_idx")
        if rc // 4 >= keep_under_tokens and ri is not None and ui is not None:
            drop_idx.add(ri)
            drop_idx.add(ui)
            report.tool_use_results_dropped += 1

    if not keep_thinking:
        for idx, entry in enumerate(entries):
            msg = entry.get("message") or {}
            content = msg.get("content")
            if isinstance(content, list) and all(_is_thinking_block(b) for b in content):
                drop_idx.add(idx)

    # Second pass: emit survivors, rewriting parentUuid to skip dropped ancestors
    # Build a map uuid -> entry to look up the closest surviving ancestor
    uuid_to_idx = {e.get("uuid"): i for i, e in enumerate(entries) if e.get("uuid")}

    def latest_surviving_ancestor(start_uuid):
        cur = start_uuid
        while cur is not None and cur in uuid_to_idx:
            i = uuid_to_idx[cur]
            if i not in drop_idx:
                return cur
            cur = entries[i].get("parentUuid")
        return cur  # may be None at the root

    out = []
    for idx, entry in enumerate(entries):
        if idx in drop_idx:
            continue
        new_parent = latest_surviving_ancestor(entry.get("parentUuid"))
        if new_parent != entry.get("parentUuid"):
            entry = dict(entry)
            entry["parentUuid"] = new_parent
        out.append(entry)
    return out


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def _iter_jsonl(path: pathlib.Path) -> Iterable[dict]:
    with open(path) as f:
        for ln in f:
            ln = ln.strip()
            if not ln:
                continue
            try:
                yield json.loads(ln)
            except json.JSONDecodeError:
                continue


def shrink_jsonl(
    input_path: str | pathlib.Path,
    output_path: str | pathlib.Path,
    *,
    mode: str = "stub",
    keep_under_tokens: int = 2000,
    keep_thinking: bool = True,
) -> ShrinkReport:
    """Shrink a Claude Code .jsonl by stripping heavy tool_result content.

    mode:
      "stub" — chain-preserving (default). Replaces heavy tool_result content
               with a breadcrumb stub. Original entries (and parentUuids)
               stay intact. Lowest risk.
      "drop" — chain-rewriting. Drops heavy tool_use + tool_result pairs
               entirely. Rewrites parentUuid on downstream entries to point
               at the latest surviving ancestor. Optionally also drops
               thinking entries (`keep_thinking=False`).

    keep_under_tokens: tool_results estimated below this token count are
                      left alone. Default 2000. Set to 0 to strip all.
    """
    in_path = pathlib.Path(input_path)
    out_path = pathlib.Path(output_path)
    if mode not in ("stub", "drop"):
        raise ValueError(f"unknown mode: {mode!r} (expected 'stub' or 'drop')")

    report = ShrinkReport(
        input_path=str(in_path), output_path=str(out_path), mode=mode,
    )
    entries = list(_iter_jsonl(in_path))
    report.entries_in = len(entries)

    if mode == "stub":
        out_entries = [
            _shrink_entry_stub_mode(e, keep_under_tokens=keep_under_tokens,
                                    report=report)
            for e in entries
        ]
    else:  # drop
        out_entries = _walk_drop_mode(
            entries, keep_under_tokens=keep_under_tokens,
            keep_thinking=keep_thinking, report=report,
        )

    report.entries_out = len(out_entries)

    # Compute char totals.
    report.chars_in = in_path.stat().st_size
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    with open(tmp, "w") as f:
        for e in out_entries:
            f.write(json.dumps(e) + "\n")
    tmp.replace(out_path)
    report.chars_out = out_path.stat().st_size
    return report
