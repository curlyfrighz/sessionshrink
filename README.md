# sessionshrink

**Surgically strip tool-result bloat from Claude Code `.jsonl` sessions while preserving `parentUuid` chain integrity.**

Lossy in a *predictable* way (the heavy tool I/O), lossless in the way that matters (user/assistant text + thinking). The CLI version of what Anthropic shipped server-side as [`clear_tool_uses_20250919`](https://platform.claude.com/docs/en/build-with-claude/context-editing) — which their team measured at a [**39% performance gain**](https://anthropic.com/news/context-management) on internal evals.

## Why

Long Claude Code sessions accumulate weight from `tool_result` content — image reads, big file reads, web fetches. The image bytes / file contents persist in `~/.claude/projects/<...>/<session_id>.jsonl`. When you `claude --resume`, all of that reloads, even though the assistant's text response that *followed* the tool call already encodes the useful signal.

`/compact` summarizes (LLM-generated, lossy unpredictably). `sessionshrink` is surgical (mechanical, lossy predictably — only the heavy I/O).

The need is real and ongoing:
- [anthropics/claude-code#14245](https://github.com/anthropics/claude-code/issues/14245) — "Feature request: Surgical context compaction (/shrink command)"
- [anthropics/claude-code#23948](https://github.com/anthropics/claude-code/issues/23948) — sessions broken by oversized tool outputs
- [anthropics/claude-code#21067](https://github.com/anthropics/claude-code/issues/21067) — `--resume` hangs on large tool outputs

## Install

```bash
pip install sessionshrink
```

Or run directly without installing:

```bash
uvx sessionshrink path/to/session.jsonl
```

## Usage

```bash
# Default (stub mode): replace heavy tool_results with breadcrumb stubs;
# leave chain intact. Writes session.shrunk.jsonl.
sessionshrink ~/.claude/projects/-Users-you-myrepo/abc-123.jsonl

# Aggressive (drop mode): remove tool_use/result pairs entirely, rewrite chain
sessionshrink session.jsonl --mode drop

# Drop mode + remove thinking blocks too (maximum savings)
sessionshrink session.jsonl --mode drop --no-thinking

# Threshold: only strip tool_results estimated above N tokens (default 2000)
sessionshrink session.jsonl --keep-under-tokens 5000

# Dry-run: see the report without writing
sessionshrink session.jsonl --dry-run
```

Example output:

```
sessionshrink: in.jsonl -> in.shrunk.jsonl
  mode: stub
  entries: 482 in -> 482 out
  tool_results stubbed: 47
  tool_results kept (small): 23
  tool_use/result pairs dropped: 0
  chars: 18,432,109 -> 921,847 (95.0% saved)
```

## Real-world results

Savings vary dramatically by session profile — sessionshrink targets `tool_result` bloat, so sessions with heavy tool I/O (Read on large files, web fetches, codebase analysis) show the biggest wins:

| Session profile | Size | Mode | Saved |
|---|---|---|---|
| **Heavy tool I/O** (1134 entries, 85 tool_results >2k tokens, codebase analysis) | 12.1 MB | stub | **43.6%** |
| same session | 12.1 MB | drop | **89.8%** (12.1 MB → 1.2 MB) |
| same session | 12.1 MB | drop + `--no-thinking` + `--keep-under-tokens 500` | **90.9%** |
| **Coordination session** (1077 entries, mostly small tool calls + thinking) | 5.1 MB | stub | 1.5% |
| same session | 5.1 MB | drop + `--no-thinking` + `--keep-under-tokens 500` | 29.8% |
| **Conversation-dominated** (466 entries, light tool I/O) | 3.3 MB | drop | 4.2% |

Use cases that get the most benefit:
- Sessions where the brain read many large files (codebase analysis, refactoring)
- Sessions with image attachments analyzed via the Read tool
- Sessions doing extensive web research with many WebFetch calls
- Long-running interactive sessions where context has grown stale

If your session is mostly conversation + small file ops, you'll see modest savings — but the trade-off is fine because there's not much bloat to remove in the first place.

## A note on chars vs tokens

The output reports **char savings** (raw file size reduction). For text-heavy sessions, this maps closely to **token savings** (Claude tokenization is ~3.7 chars per token for English text — char savings ≈ token savings).

**Caveat:** sessions with image content inside `tool_result` blocks (e.g., the brain used the Read tool on a PNG) store images as base64 in the `.jsonl`. Base64 inflates to ~1.3× the raw image size in chars, but the model tokenizes those images as **vision tokens** (typically ~1500 per image regardless of base64 length), not as `chars/4`. The char-savings number in that case **overstates** the actual token-context savings.

A future release will report content-type-aware token savings (vision tokens for images, chars/3.7 for text). Tracking in [issue #2](https://github.com/curlyfrighz/sessionshrink/issues/2).

## Modes

### `stub` (default — chain-preserving)

Replaces heavy `tool_result` content with a breadcrumb stub:

> `[sessionshrink: tool_result content stripped — tool_use_id=tool_abc, was 245,891 chars / ~61,472 tokens. The assistant's response that followed this result is preserved and encodes the relevant takeaways.]`

- Never deletes entries
- Never touches `parentUuid`
- Lowest risk — resume just sees a smaller version of the same conversation

### `drop` (chain-rewriting)

Removes `tool_use` + `tool_result` pairs entirely. Rewrites `parentUuid` on downstream entries to point at the latest surviving ancestor. Optionally also drops `thinking`-only entries (`--no-thinking`).

- Maximum savings
- Mechanical chain repair guarantees a valid schema for `claude --resume`
- Risk: assistant text in the surviving context may reference removed tool calls deictically ("the file I just read") which loses anchor — usually fine because the assistant text itself encodes the takeaway

## Library API

```python
from sessionshrink import shrink_jsonl

report = shrink_jsonl(
    "in.jsonl", "out.jsonl",
    mode="stub",                # or "drop"
    keep_under_tokens=2000,
    keep_thinking=True,
)
print(f"saved {report.pct_saved:.1f}% ({report.chars_saved:,} chars)")
```

## How resume works after shrinking

`claude --resume <session_id>` reads the `.jsonl` line by line and reconstitutes session state. Both modes keep the schema valid:

- **Stub mode:** tool_use/tool_result pairing intact (tool_result entries keep their `tool_use_id`, just with smaller content). Chain untouched.
- **Drop mode:** tool_use and matching tool_result removed as pairs (never one without the other). `parentUuid` rewritten to skip dropped entries.

The model sees the shrunk session as a coherent conversation history.

## When `/compact` vs `sessionshrink`

| | `/compact` | `sessionshrink` |
| --- | --- | --- |
| How | LLM-generated summary | Mechanical content strip |
| Cost | API call | None |
| Predictability | Lossy, content decided by the model | Lossy, exactly what you tell it to strip |
| What survives | A summary | All user/assistant text + thinking, only tool I/O stripped |
| Best for | Compressing the *whole* conversation | Removing tool-call bloat without losing turn-by-turn |

They're complementary. `sessionshrink` first, then `/compact` if you still need more.

## Schema fidelity

sessionshrink is validated against the actual Claude Code `.jsonl` format. Schema rules empirically observed:

- Each `tool_use` is its OWN `assistant` entry (single content block, `type: "tool_use"`, with `id` and `input`)
- Each `tool_result` is its OWN `user` entry (single content block, `type: "tool_result"`, with `tool_use_id` and `content`)
- `thinking` is its OWN `assistant` entry (single content block, `type: "thinking"`)
- `parentUuid` chains each entry to its immediate predecessor

Tests in `tests/test_strip.py` verify chain integrity, pair-locked dropping, and content rewriting.

## Status

`0.1.0` — alpha. The mechanism is sound and tested; treat backup-before-overwrite as standard hygiene until I've battle-tested it on a wider variety of real sessions. PRs and issue reports welcome.

## License

MIT.

## See also

- Anthropic's server-side equivalent: [`clear_tool_uses_20250919` context editing strategy](https://platform.claude.com/docs/en/build-with-claude/context-editing)
- Anthropic's announcement: [Context management on the Claude Developer Platform (39% perf gain)](https://anthropic.com/news/context-management)
- Adjacent community tools:
  - [DannyAziz/claude-prune](https://github.com/DannyAziz/claude-prune) — truncate by message count
  - [rocketlabs-ai/infinite-context](https://github.com/rocketlabs-ai/infinite-context) — LLM-summarized compact boundaries
  - [FlineDev/Recall](https://github.com/FlineDev/Recall) — read-only transcript export
  - [claude-context-repair gist](https://gist.github.com/neilopet/e9b5a01f57ab2ebec9e08806d1c39fde) — parentUuid chain repair
