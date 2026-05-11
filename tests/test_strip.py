"""Unit tests for sessionshrink.strip.

Covers:
- Stub mode preserves entry count + parentUuid chain, only mutates
  heavy tool_result content
- Drop mode removes tool_use/result pairs in lockstep + rewrites parentUuid
- Small tool_results (below threshold) are left alone
- Thinking blocks: kept by default in drop mode, dropped with keep_thinking=False
- estimate_tokens handles string AND list-of-blocks content
"""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import uuid

# Allow running as `python3 tests/test_strip.py` from repo root
_REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO))

from sessionshrink.strip import (  # noqa: E402
    shrink_jsonl,
    estimate_tokens,
)


def _u():
    return str(uuid.uuid4())


def _user_entry(uid, parent_uid, content):
    return {
        "type": "user",
        "uuid": uid,
        "parentUuid": parent_uid,
        "sessionId": "test-session",
        "timestamp": "2026-05-10T00:00:00.000Z",
        "message": {"role": "user", "content": content},
    }


def _assistant_entry(uid, parent_uid, content):
    return {
        "type": "assistant",
        "uuid": uid,
        "parentUuid": parent_uid,
        "sessionId": "test-session",
        "timestamp": "2026-05-10T00:00:00.000Z",
        "message": {"role": "assistant", "content": content},
    }


def _build_test_jsonl(path: pathlib.Path):
    """Forge a small but representative session:
      1. user prompt (text)
      2. assistant thinking
      3. assistant tool_use (Read of a big file)
      4. user tool_result (BIG — should get stripped)
      5. assistant text response
      6. assistant tool_use (Grep, small result)
      7. user tool_result (SMALL — should be kept)
      8. assistant text final response
    """
    u1, u2, u3, u4, u5, u6, u7, u8 = (_u() for _ in range(8))
    big_content = "X" * 50_000  # ~12500 tokens, way over default 2000

    entries = [
        _user_entry(u1, None, "Please read the file"),
        _assistant_entry(u2, u1, [{"type": "thinking", "thinking": "Reading..."}]),
        _assistant_entry(u3, u2, [{
            "type": "tool_use", "id": "tool_A", "name": "Read",
            "input": {"file_path": "/x.png"},
        }]),
        _user_entry(u4, u3, [{
            "type": "tool_result", "tool_use_id": "tool_A",
            "content": [{"type": "text", "text": big_content}],
        }]),
        _assistant_entry(u5, u4, [{"type": "text", "text": "I see the file."}]),
        _assistant_entry(u6, u5, [{
            "type": "tool_use", "id": "tool_B", "name": "Grep",
            "input": {"pattern": "foo"},
        }]),
        _user_entry(u7, u6, [{
            "type": "tool_result", "tool_use_id": "tool_B",
            "content": [{"type": "text", "text": "small match"}],
        }]),
        _assistant_entry(u8, u7, [{"type": "text", "text": "Found it."}]),
    ]
    with open(path, "w") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")
    return [e["uuid"] for e in entries]


def test_stub_mode_preserves_chain_and_count():
    with tempfile.TemporaryDirectory() as td:
        td = pathlib.Path(td)
        in_path = td / "in.jsonl"
        out_path = td / "out.jsonl"
        uuids = _build_test_jsonl(in_path)

        report = shrink_jsonl(in_path, out_path, mode="stub", keep_under_tokens=2000)
        assert report.entries_in == 8
        assert report.entries_out == 8, "stub mode must NEVER drop entries"
        assert report.tool_results_stubbed == 1, "big tool_result should be stubbed"
        assert report.tool_results_kept_small == 1, "small tool_result should be kept"

        out_entries = [json.loads(ln) for ln in out_path.read_text().splitlines()]
        # Chain: every parentUuid (except the first) must point to a uuid in the file
        for e in out_entries:
            parent = e.get("parentUuid")
            if parent is not None:
                assert parent in uuids, f"chain broken — parent {parent!r} not in original uuids"

        # The big tool_result entry's content should now hold a breadcrumb stub
        big_tr = next(e for e in out_entries if e["uuid"] == uuids[3])
        stub_text = big_tr["message"]["content"][0]["content"][0]["text"]
        assert "sessionshrink" in stub_text, stub_text
        assert "tool_use_id=tool_A" in stub_text, stub_text

        # The small tool_result entry's content is untouched
        small_tr = next(e for e in out_entries if e["uuid"] == uuids[6])
        small_text = small_tr["message"]["content"][0]["content"][0]["text"]
        assert small_text == "small match"

        # Bytes saved
        assert report.chars_out < report.chars_in
        print(f"✓ test_stub_mode_preserves_chain_and_count passed "
              f"({report.pct_saved:.1f}% saved)")


def test_drop_mode_removes_pairs_and_rewrites_chain():
    with tempfile.TemporaryDirectory() as td:
        td = pathlib.Path(td)
        in_path = td / "in.jsonl"
        out_path = td / "out.jsonl"
        uuids = _build_test_jsonl(in_path)

        report = shrink_jsonl(in_path, out_path, mode="drop", keep_under_tokens=2000)
        assert report.entries_in == 8
        # Dropped: u3 (tool_use Read) + u4 (big tool_result Read).
        # Survivors: u1, u2, u5, u6, u7, u8 = 6 entries.
        assert report.entries_out == 6, f"expected 6 survivors, got {report.entries_out}"
        assert report.tool_use_results_dropped == 1, "one pair dropped"

        out_entries = [json.loads(ln) for ln in out_path.read_text().splitlines()]
        surviving_uuids = {e["uuid"] for e in out_entries}
        assert uuids[2] not in surviving_uuids, "tool_use Read should be gone"
        assert uuids[3] not in surviving_uuids, "big tool_result should be gone"
        assert uuids[5] in surviving_uuids, "tool_use Grep should survive (small result)"

        # u5 (the assistant text after the dropped pair) used to have
        # parentUuid=u4. After rewrite, it should point at u2 (the last
        # surviving ancestor — the thinking block).
        u5_entry = next(e for e in out_entries if e["uuid"] == uuids[4])
        assert u5_entry["parentUuid"] == uuids[1], \
            f"chain rewrite wrong: expected parent={uuids[1]!r}, got {u5_entry['parentUuid']!r}"

        print(f"✓ test_drop_mode_removes_pairs_and_rewrites_chain passed "
              f"({report.pct_saved:.1f}% saved)")


def test_drop_mode_no_thinking():
    with tempfile.TemporaryDirectory() as td:
        td = pathlib.Path(td)
        in_path = td / "in.jsonl"
        out_path = td / "out.jsonl"
        uuids = _build_test_jsonl(in_path)
        report = shrink_jsonl(in_path, out_path, mode="drop",
                              keep_under_tokens=2000, keep_thinking=False)
        # Drops: u2 thinking, u3 tool_use, u4 tool_result → 8 - 3 = 5
        assert report.entries_out == 5, f"got {report.entries_out}"
        out_entries = [json.loads(ln) for ln in out_path.read_text().splitlines()]
        # u5 used to have parent=u4. u4 dropped, u3 dropped, u2 dropped.
        # Latest surviving ancestor is u1.
        u5 = next(e for e in out_entries if e["uuid"] == uuids[4])
        assert u5["parentUuid"] == uuids[0], \
            f"expected parent={uuids[0]!r}, got {u5['parentUuid']!r}"
        print("✓ test_drop_mode_no_thinking passed")


def test_estimate_tokens_handles_string_and_blocks():
    assert estimate_tokens("hello world") == len("hello world") // 4
    assert estimate_tokens([{"type": "text", "text": "hello"}]) == len("hello") // 4
    blocks = [
        {"type": "text", "text": "abc"},
        {"type": "thinking", "thinking": "x" * 8},
        {"type": "tool_use", "input": {"k": "v"}},
        {"type": "tool_result", "content": [{"type": "text", "text": "y" * 12}]},
        {"type": "tool_result", "content": [
            {"type": "image", "source": {"data": "z" * 100}},
        ]},
    ]
    chars = 3 + 8 + len(json.dumps({"k": "v"})) + 12 + 100
    assert estimate_tokens(blocks) == chars // 4
    print("✓ test_estimate_tokens_handles_string_and_blocks passed")


if __name__ == "__main__":
    test_stub_mode_preserves_chain_and_count()
    test_drop_mode_removes_pairs_and_rewrites_chain()
    test_drop_mode_no_thinking()
    test_estimate_tokens_handles_string_and_blocks()
    print("\nall tests passed.")
