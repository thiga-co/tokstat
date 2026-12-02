#!/usr/bin/env python3
"""
claude-token-usage — Aggregate and display token consumption from Claude Code.

Scans ~/.claude/projects/ JSONL transcripts to extract token usage data and estimates costs.

SPDX-License-Identifier: MIT
Copyright (c) 2026 Olivier Bergeret
"""

from __future__ import annotations

__version__ = "1.45.0"

import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from tokstat._core import (
    BOLD, DIM, RESET, CYAN, GREEN, YELLOW, RED,
    BRED, BYELLOW,
    TOOL_COLORS, PRICING,
    load_pricing, compute_cost,
    resolve_period, period_boundaries, classify_periods,
    normalize_project, _warm_worktree_cache,
    fmt_tokens, fmt_cost, calc_table_width, print_table, shorten_path,
    show_overview_tables, show_prompts, show_anomalies, show_plan,
    show_activity, show_total, show_impact, show_tool_use, tool_target,
    export_conversations, _parse_period, _parse_region, print_update_notice,
    print_retention_alerts, project_matches, context_window, session_matches,
)

# Register Claude Code color
TOOL_COLORS["Claude Code"] = CYAN


# ─── Scanners ────────────────────────────────────────────────────────────────

def decode_project_dir(dirname: str) -> str:
    """Convert Claude Code project dir name back to a path."""
    PLACEHOLDER = "\x00DASH\x00"
    return dirname.replace("---", PLACEHOLDER).replace("-", "/").replace(PLACEHOLDER, "-")


def scan_claude_code() -> list[dict]:
    """Scan Claude Code JSONL transcripts for token usage."""
    records = []
    base = Path.home() / ".claude" / "projects"
    if not base.exists():
        return records
    for proj_dir in base.iterdir():
        if not proj_dir.is_dir():
            continue
        project = decode_project_dir(proj_dir.name)
        for jsonl_file in proj_dir.rglob("*.jsonl"):
            try:
                prev_msg_id = None
                pending = None
                with open(jsonl_file, "r", errors="replace") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        msg = rec.get("message", {})
                        if not isinstance(msg, dict):
                            continue
                        usage = msg.get("usage")
                        if not usage:
                            continue
                        ts_str = rec.get("timestamp")
                        if not ts_str:
                            continue
                        try:
                            ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                        except (ValueError, AttributeError):
                            continue
                        msg_id = msg.get("id", "")
                        model = msg.get("model", "unknown")
                        speed_mode = usage.get("speed", "")
                        if speed_mode and speed_mode != "standard":
                            model = f"{model} [{speed_mode}]"
                        rec_project = rec.get("cwd") or project
                        entry = {
                            "tool":        "Claude Code",
                            "model":       model,
                            "project":     rec_project,
                            "ts":          ts,
                            "session_id":  jsonl_file.stem,
                            "input":       usage.get("input_tokens", 0),
                            "output":      usage.get("output_tokens", 0),
                            "cache_read":  usage.get("cache_read_input_tokens", 0),
                            "cache_write": usage.get("cache_creation_input_tokens", 0),
                        }
                        if msg_id and msg_id == prev_msg_id:
                            pending = entry
                        else:
                            if pending:
                                pending["cost"] = compute_cost(pending, pending["model"], pending.get("ts"))
                                records.append(pending)
                            pending = entry
                        prev_msg_id = msg_id
                if pending:
                    pending["cost"] = compute_cost(pending, pending["model"], pending.get("ts"))
                    records.append(pending)
            except (OSError, IOError):
                continue
    return records


def scan_speed_claude_code() -> list[dict]:
    """Extract output speed (tokens/sec) from Claude Code JSONL transcripts."""
    results = []
    base = Path.home() / ".claude" / "projects"
    if not base.exists():
        return results
    for proj_dir in base.iterdir():
        if not proj_dir.is_dir():
            continue
        for jsonl_file in proj_dir.rglob("*.jsonl"):
            try:
                msgs = []
                with open(jsonl_file, "r", errors="replace") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        msg = rec.get("message", {})
                        if not isinstance(msg, dict) or not msg.get("role"):
                            continue
                        ts_str = rec.get("timestamp")
                        if not ts_str:
                            continue
                        try:
                            ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                        except (ValueError, AttributeError):
                            continue
                        usage = msg.get("usage") or {}
                        model = msg.get("model", "unknown")
                        speed_mode = usage.get("speed", "")
                        if speed_mode and speed_mode != "standard":
                            model = f"{model} [{speed_mode}]"
                        msgs.append({
                            "role":   msg["role"],
                            "ts":     ts,
                            "output": usage.get("output_tokens", 0),
                            "model":  model,
                        })
                for i, m in enumerate(msgs):
                    if m["role"] != "user":
                        continue
                    assistants = []
                    for j in range(i + 1, len(msgs)):
                        if msgs[j]["role"] == "assistant":
                            assistants.append(msgs[j])
                        else:
                            break
                    if not assistants:
                        continue
                    last = assistants[-1]
                    if last["output"] < 10:
                        continue
                    if len(assistants) >= 2:
                        dt = (last["ts"] - assistants[0]["ts"]).total_seconds()
                        ttft = (assistants[0]["ts"] - m["ts"]).total_seconds()
                    else:
                        dt = (last["ts"] - m["ts"]).total_seconds()
                        ttft = dt
                    if dt < 0.5 or dt > 300:
                        continue
                    results.append({
                        "tool":       "Claude Code",
                        "model":      last["model"],
                        "ts":         last["ts"],
                        "session_id": jsonl_file.stem,
                        "tokens":     last["output"],
                        "duration":   dt,
                        "speed":      last["output"] / dt,
                        "ttft":       ttft if len(assistants) >= 2 else None,
                    })
            except (OSError, IOError):
                continue
    return results


def _extract_exchanges(jsonl_path: str) -> list[dict]:
    """Parse a Claude Code JSONL transcript into exchanges."""
    try:
        with open(jsonl_path, "r", errors="replace") as f:
            lines = [json.loads(raw.strip()) for raw in f
                     if raw.strip() and _safe_json(raw.strip())]
    except (OSError, IOError):
        return []

    exchanges = []
    current = None
    pending_compactions: list[dict] = []

    for rec in lines:
        rec_type = rec.get("type")
        msg = rec.get("message", {})
        if not isinstance(msg, dict):
            msg = {}
        content = msg.get("content", "")

        _ts_str = rec.get("timestamp")
        try:
            rec_ts = (datetime.fromisoformat(_ts_str.replace("Z", "+00:00"))
                      if _ts_str else None)
        except (ValueError, AttributeError):
            rec_ts = None

        # Context-compaction boundary (Claude Code auto-compact or /compact).
        if rec_type == "system" and rec.get("subtype") == "compact_boundary":
            cm = rec.get("compactMetadata") or {}
            ev = {
                "trigger":     cm.get("trigger"),          # "auto" | "manual"
                "pre_tokens":  cm.get("preTokens"),        # context size before
                "post_tokens": cm.get("postTokens"),       # context size after
                "duration_ms": cm.get("durationMs"),
                "timestamp":   rec.get("timestamp"),
            }
            # Attribute to the exchange whose context overflowed (the open one);
            # if none is open yet, hold it for the next exchange.
            if current is not None:
                current["compactions"].append(ev)
            else:
                pending_compactions.append(ev)
            continue

        if rec_type == "user":
            is_tool_result = (isinstance(content, list) and
                              any(isinstance(c, dict) and c.get("type") == "tool_result"
                                  for c in content))
            if not is_tool_result:
                if current:
                    exchanges.append(current)
                text = ""
                n_prompt_img = 0
                if isinstance(content, str):
                    text = content.strip()
                elif isinstance(content, list):
                    for c in content:
                        if not isinstance(c, dict):
                            continue
                        if c.get("type") == "text" and not text:
                            text = c.get("text", "").strip()
                        elif c.get("type") == "image":
                            n_prompt_img += 1
                ts = rec_ts
                current = {
                    "user_text": text, "assistant_texts": [], "tool_errors": [],
                    "tools_used": defaultdict(int), "num_turns": 0, "model": None,
                    "project": rec.get("cwd"), "ts": ts, "last_ts": ts,
                    "first_assistant_ts": None,
                    "tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0},
                    "cost": 0.0,
                    "context_peak": 0, "context_first": None, "context_last": 0,
                    "compactions": pending_compactions,
                    "tool_calls": [],
                    # Chars added to the context this exchange, by section — turned
                    # into estimated tokens at finalize (for --prompts/--export).
                    "_sections": {"files": 0, "tool_output": 0, "thinking": 0,
                                  "messages": len(text), "images": n_prompt_img},
                    "_name_by_id": {},
                }
                pending_compactions = []
            elif current and isinstance(content, list):
                if rec_ts:
                    current["last_ts"] = rec_ts       # tool_result — mid-exchange
                for c in content:
                    if not isinstance(c, dict) or c.get("type") != "tool_result":
                        continue
                    # Attribute the result's size to a context section: a Read's
                    # output is "files", anything else is "tool output".
                    nm = current["_name_by_id"].get(c.get("tool_use_id"))
                    clen, nimg = _result_size(c.get("content"))
                    key = "files" if nm == "Read" else "tool_output"
                    current["_sections"][key] += clen
                    current["_sections"]["images"] += nimg
                    if c.get("is_error"):
                        err = c.get("content", "")
                        if isinstance(err, list):
                            err = " ".join(str(e) for e in err)
                        current["tool_errors"].append(str(err)[:200])
                        tuid = c.get("tool_use_id")
                        for call in current["tool_calls"]:
                            if call.get("id") == tuid:
                                call["error"] = True
                                break

        elif rec_type == "assistant" and current is not None:
            if rec_ts:
                current["last_ts"] = rec_ts
                if current.get("first_assistant_ts") is None:
                    current["first_assistant_ts"] = rec_ts   # for TTFT
            if not current["model"]:
                current["model"] = msg.get("model")
            usage = msg.get("usage")
            if usage:
                # Context size at this API call = everything fed in as context
                # (fresh input + cache read + cache write). Track the peak over
                # the exchange — how full the window got during this turn.
                ctx = (usage.get("input_tokens", 0)
                       + usage.get("cache_read_input_tokens", 0)
                       + usage.get("cache_creation_input_tokens", 0))
                if ctx > current.get("context_peak", 0):
                    current["context_peak"] = ctx
                # First/last context fed this turn → growth = how much the
                # prompt grew the window (tool outputs + intermediate messages).
                if ctx:
                    if current.get("context_first") is None:
                        current["context_first"] = ctx
                    current["context_last"] = ctx
                msg_id = msg.get("id", "")
                prev_id = current.get("_prev_msg_id")
                if msg_id and msg_id == prev_id:
                    current["tokens"]["input"]       = current["_prev_tokens"]["input"]       + usage.get("input_tokens", 0)
                    current["tokens"]["output"]      = current["_prev_tokens"]["output"]      + usage.get("output_tokens", 0)
                    current["tokens"]["cache_read"]  = current["_prev_tokens"]["cache_read"]  + usage.get("cache_read_input_tokens", 0)
                    current["tokens"]["cache_write"] = current["_prev_tokens"]["cache_write"] + usage.get("cache_creation_input_tokens", 0)
                    current["cost"] = current["_prev_cost"] + compute_cost({
                        "input":       usage.get("input_tokens", 0),
                        "output":      usage.get("output_tokens", 0),
                        "cache_read":  usage.get("cache_read_input_tokens", 0),
                        "cache_write": usage.get("cache_creation_input_tokens", 0),
                    }, msg.get("model", ""), rec_ts)
                else:
                    current["_prev_msg_id"] = msg_id
                    current["_prev_tokens"] = dict(current["tokens"])
                    current["_prev_cost"] = current["cost"]
                    current["num_turns"] += 1
                    current["tokens"]["input"]       += usage.get("input_tokens", 0)
                    current["tokens"]["output"]      += usage.get("output_tokens", 0)
                    current["tokens"]["cache_read"]  += usage.get("cache_read_input_tokens", 0)
                    current["tokens"]["cache_write"] += usage.get("cache_creation_input_tokens", 0)
                    current["cost"] += compute_cost({
                        "input":       usage.get("input_tokens", 0),
                        "output":      usage.get("output_tokens", 0),
                        "cache_read":  usage.get("cache_read_input_tokens", 0),
                        "cache_write": usage.get("cache_creation_input_tokens", 0),
                    }, msg.get("model", ""), rec_ts)
            if isinstance(content, list):
                for c in content:
                    if isinstance(c, dict):
                        ctype = c.get("type")
                        if ctype == "text":
                            t = c.get("text", "").strip()
                            if t:
                                current["assistant_texts"].append(t)
                                current["_sections"]["messages"] += len(t)
                        elif ctype == "thinking":
                            current["_sections"]["thinking"] += len(
                                json.dumps(c.get("thinking", ""), default=str))
                        elif ctype == "image":
                            current["_sections"]["images"] += 1
                        elif ctype == "tool_use":
                            name = c.get("name", "unknown")
                            current["tools_used"][name] += 1
                            current["_name_by_id"][c.get("id")] = name
                            current["_sections"]["messages"] += len(
                                json.dumps(c.get("input") or {}, default=str))
                            current["tool_calls"].append({
                                "ts": rec_ts, "name": name,
                                "target": tool_target(name, c.get("input") or {}),
                                "id": c.get("id"), "error": False,
                            })

    if current:
        exchanges.append(current)
    for ex in exchanges:
        ex.pop("_prev_msg_id", None)
        ex.pop("_prev_tokens", None)
        ex.pop("_prev_cost", None)
        start, end = ex.get("ts"), ex.pop("last_ts", None)
        if start and end:
            ex["duration_s"] = max((end - start).total_seconds(), 0.0)
        first_a = ex.pop("first_assistant_ts", None)
        if start and first_a:
            ex["ttft_s"] = max((first_a - start).total_seconds(), 0.0)
        first = ex.pop("context_first", None)
        if first is not None:
            ex["context_growth"] = max(ex.get("context_last", 0) - first, 0)
        ex.pop("context_last", None)
        # Context added this exchange, by section (estimated tokens).
        sec = ex.pop("_sections", None) or {}
        ex.pop("_name_by_id", None)
        parts = [
            ("files read",  _tok(sec.get("files", 0))),
            ("tool output", _tok(sec.get("tool_output", 0))),
            ("thinking",    _tok(sec.get("thinking", 0))),
            ("messages",    _tok(sec.get("messages", 0))),
            ("images",      sec.get("images", 0) * _IMG_TOK),
        ]
        parts = [(lbl, tk) for lbl, tk in parts if tk > 0]
        parts.sort(key=lambda x: -x[1])
        ex["context_sections"] = parts
        ex["context_added"] = sum(tk for _, tk in parts)
    return exchanges


def _safe_json(s):
    try:
        import json as _j
        _j.loads(s)
        return True
    except Exception:
        return False


def _collect_all_exchanges(cutoff: datetime, tool_filter: str | None = None,
                           cutoff_end: datetime | None = None) -> tuple[list[dict], dict[str, int]]:
    """Collect Claude Code exchanges filtered by time."""
    all_exchanges = []
    tool_counts: dict[str, int] = {}

    def _add(tool_name, exchanges):
        if tool_filter and tool_name != tool_filter:
            return
        filtered = [ex for ex in exchanges
                    if ex["ts"] and ex["ts"] >= cutoff
                    and (cutoff_end is None or ex["ts"] < cutoff_end)]
        for ex in filtered:
            ex["tool"] = tool_name
        if filtered:
            all_exchanges.extend(filtered)
            tool_counts[tool_name] = tool_counts.get(tool_name, 0) + len(filtered)

    base = Path.home() / ".claude" / "projects"
    if base.exists():
        for proj_dir in base.iterdir():
            if not proj_dir.is_dir():
                continue
            for jsonl_file in proj_dir.rglob("*.jsonl"):
                exs = _extract_exchanges(str(jsonl_file))
                for ex in exs:                       # session = source transcript
                    ex["session_id"] = jsonl_file.stem
                _add("Claude Code", exs)

    _warm_worktree_cache(set(e.get("project") or "unknown" for e in all_exchanges))
    return all_exchanges, tool_counts


# ─── Context composition (for the --watch live dashboard) ─────────────────────

# Rough token-per-image estimate. Images are base64 in the transcript, so their
# char count is meaningless for tokens; Anthropic bills a vision image at a flat
# ~1.1–1.6k tokens depending on size. One honest constant beats a char guess.
_IMG_TOK = 1400
# Characters per token. English prose ≈ 4; structured JSON (tool schemas, tool
# results) is denser (~3.3) but we use one figure and label everything derived
# from it as an estimate.
_CHARS_PER_TOK = 4.0

# Attachment subtypes that are a full re-serialization of the conversation, not a
# separate thing *in* the window — counting them would double the history.
_ATTACH_SKIP = {"prompt_snapshot"}


def _tok(chars: int) -> int:
    return int(round(chars / _CHARS_PER_TOK))


def _result_size(content) -> tuple:
    """(chars, images) of a tool_result's content. Image blocks are base64 in
    the transcript, so their length says nothing about tokens: they are counted
    apart (priced at _IMG_TOK each) and left out of the char total."""
    if isinstance(content, list):
        chars = imgs = 0
        for b in content:
            if isinstance(b, dict) and b.get("type") == "image":
                imgs += 1
            elif isinstance(b, list):
                c, i = _result_size(b)
                chars += c
                imgs += i
            else:
                chars += len(json.dumps(b, default=str))
        return chars, imgs
    if content is None:
        return 0, 0
    return len(json.dumps(content, default=str)), 0


def collect_context(cutoff=None, session_filter=None) -> dict:
    """Per-session context composition for Claude Code sessions, for the live
    dashboard's CONTEXT panel.

    Returns {session_id: info}, where info is:
        {
          "model": str, "project": str, "ts": datetime,
          "total": int,          # EXACT current context tokens (last turn usage)
          "window": int,         # model max input window (0 if unknown)
          "compactions": int,    # compaction events in this session
          "system": int,         # EXACT-source, estimated tokens (system prompt)
          "tools": int,          # EXACT-source, estimated tokens (tool defs)
          "tools_top": [(name, tok), ...],   # biggest tool definitions
          "dynamic": [(label, tok), ...],    # ESTIMATED biggest dynamic buckets,
                                             # scoped to since the last compaction
        }

    The total/window/gauge are exact; system/tools come from the exact
    `api-request-shape` record but are sized with a chars/token estimate; the
    dynamic buckets are estimates (char-based for text, flat per image) and are
    NOT forced to sum to the total — they rank "what's eating the window", not a
    precise pie. Images (base64) and `prompt_snapshot` (a full-history dup) are
    handled specially so they don't blow the numbers up. See the memory note
    `claude-code-context-composition-sources` for why.
    """
    base = Path.home() / ".claude" / "projects"
    if not base.exists():
        return {}
    cutoff_ts = cutoff.timestamp() if cutoff else None
    out: dict = {}

    for proj_dir in base.iterdir():
        if not proj_dir.is_dir():
            continue
        for jsonl_file in proj_dir.rglob("*.jsonl"):
            sid = jsonl_file.stem
            if session_filter and not session_matches(sid, session_filter):
                continue
            try:
                if cutoff_ts and jsonl_file.stat().st_mtime < cutoff_ts:
                    continue
            except OSError:
                continue
            info = _context_of_file(str(jsonl_file))
            if info:
                info["session_id"] = sid
                out[sid] = info
    return out


def _context_of_file(path: str) -> dict | None:
    last_model = None
    last_usage = None
    last_ts = None
    project = None
    sys_chars = 0
    tool_chars: list = []      # [(name, chars)]
    compactions = 0
    name_by_id: dict = {}
    # Dynamic buckets (chars), reset at every compaction boundary so they reflect
    # the *current* window, not the whole session.
    buckets = {"files": 0, "tool_output": 0, "thinking": 0,
               "messages": 0, "injected": 0}
    images = 0
    tools_called: dict = {}     # tool name -> call count (this window)
    trend: list = []            # context size per assistant turn (this window)

    def _reset_dynamic():
        for k in buckets:
            buckets[k] = 0
        name_by_id.clear()
        tools_called.clear()
        del trend[:]

    try:
        with open(path, "r", errors="replace") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    r = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                t = r.get("type")

                if t == "system" and r.get("subtype") == "compact_boundary":
                    compactions += 1
                    images = 0
                    _reset_dynamic()
                    continue

                if t == "api-request-shape":
                    shape = r.get("shape") or {}
                    sysb = shape.get("system") or []
                    sys_chars = len(json.dumps(sysb, default=str))
                    tools = shape.get("tools") or []
                    tool_chars = [(tl.get("name", "?"),
                                   len(json.dumps(tl, default=str)))
                                  for tl in tools if isinstance(tl, dict)]
                    continue

                if t == "attachment":
                    a = r.get("attachment") or {}
                    if a.get("type") in _ATTACH_SKIP:
                        continue
                    buckets["injected"] += len(json.dumps(a, default=str))
                    continue

                if t not in ("assistant", "user"):
                    continue

                ts_str = r.get("timestamp")
                try:
                    rts = (datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                           if ts_str else None)
                except (ValueError, AttributeError):
                    rts = None
                if rts:
                    last_ts = rts
                if r.get("cwd"):
                    project = r.get("cwd")

                msg = r.get("message") or {}
                if not isinstance(msg, dict):
                    continue
                u = msg.get("usage")
                if u:
                    last_usage = u
                    last_model = msg.get("model") or last_model
                    ctx_now = (u.get("input_tokens", 0)
                               + u.get("cache_read_input_tokens", 0)
                               + u.get("cache_creation_input_tokens", 0))
                    # Context is constant within a turn (streaming re-logs the
                    # same usage); collapse consecutive equals → one per turn.
                    if ctx_now and (not trend or trend[-1] != ctx_now):
                        trend.append(ctx_now)
                content = msg.get("content")
                if isinstance(content, str):
                    buckets["messages"] += len(content)
                    continue
                if not isinstance(content, list):
                    continue
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    if bt == "tool_use":
                        nm = b.get("name") or "?"
                        name_by_id[b.get("id")] = nm
                        tools_called[nm] = tools_called.get(nm, 0) + 1
                        buckets["messages"] += len(json.dumps(b.get("input") or {}, default=str))
                    elif bt == "tool_result":
                        nm = name_by_id.get(b.get("tool_use_id"))
                        clen, nimg = _result_size(b.get("content"))
                        images += nimg
                        if nm == "Read":
                            buckets["files"] += clen
                        else:
                            buckets["tool_output"] += clen
                    elif bt == "thinking":
                        buckets["thinking"] += len(json.dumps(b.get("thinking", ""), default=str))
                    elif bt == "text":
                        buckets["messages"] += len(b.get("text", ""))
                    elif bt == "image":
                        images += 1
    except (OSError, IOError):
        return None

    if not last_usage:
        return None
    total = (last_usage.get("input_tokens", 0)
             + last_usage.get("cache_read_input_tokens", 0)
             + last_usage.get("cache_creation_input_tokens", 0))
    if total <= 0:
        return None

    tool_chars.sort(key=lambda x: -x[1])
    dynamic = [
        ("files read",   _tok(buckets["files"])),
        ("tool output",  _tok(buckets["tool_output"])),
        ("instructions", _tok(buckets["injected"])),
        ("thinking",     _tok(buckets["thinking"])),
        ("messages",     _tok(buckets["messages"])),
        ("images",       images * _IMG_TOK),
    ]
    dynamic = [(lbl, tk) for lbl, tk in dynamic if tk > 0]
    dynamic.sort(key=lambda x: -x[1])

    return {
        "tool": "Claude Code",
        "model": last_model or "", "project": project or "unknown",
        "ts": last_ts, "total": total,
        "window": context_window(last_model, last_ts),
        "compactions": compactions,
        "system": _tok(sys_chars),
        "tools": _tok(sum(c for _, c in tool_chars)),
        "tools_top": [(n, _tok(c)) for n, c in tool_chars[:4]],
        "dynamic": dynamic,
        "calls": sorted(tools_called.items(), key=lambda x: -x[1]),
        "trend": list(trend),
    }


# ─── Main (aggregated overview) ──────────────────────────────────────────────

def main(period_name: str | None = None, tool_filter: str | None = None,
         by_session: bool = False, by_project: bool = False,
         project_filter: str | None = None):
    print(f"\n{BOLD} Token Usage — Claude Code{RESET}")
    print(f"{DIM}  Loading pricing from LiteLLM...{RESET}")
    load_pricing()
    if PRICING:
        print(f"  {DIM}{len(PRICING)} models loaded{RESET}")
    print(f"{DIM}  Scanning ~/.claude/projects/...{RESET}\n")

    try:
        cutoff, cutoff_end, period_label = resolve_period(period_name)
    except ValueError as e:
        print(f"  {RED}{e}{RESET}\n")
        return

    records = scan_claude_code()
    records = [r for r in records
               if r["ts"] >= cutoff and (cutoff_end is None or r["ts"] < cutoff_end)]
    if project_filter:
        records = [r for r in records if project_matches(r.get("project"), project_filter)]

    data_path = "~/.claude/"
    expanded = Path(data_path.replace("~", str(Path.home())))
    if not expanded.exists():
        print(f"  {DIM}Claude Code not found at {data_path}{RESET}\n")
        return

    if records:
        print(f"  {CYAN}●{RESET} {'Claude Code':<12} {len(records):>6} records from {data_path}")
    print()
    print_retention_alerts(["Claude Code"])
    print(f"  Period: {BOLD}{period_label}{RESET}")
    if project_filter:
        print(f"  Project: {BOLD}{project_filter}{RESET}")

    if not records:
        print(f"\n  {YELLOW}No token usage data found.{RESET}\n")
        return

    speed_records = scan_speed_claude_code()
    speed_records = [sr for sr in speed_records
                     if sr["ts"] >= cutoff and (cutoff_end is None or sr["ts"] < cutoff_end)]

    exchanges, _ = _collect_all_exchanges(cutoff, tool_filter, cutoff_end)
    show_overview_tables(records, speed_records, cutoff, cutoff_end, period_label,
                         tool_filter, all_exchanges=exchanges,
                         by_session=by_session, by_project=by_project,
                         project_filter=project_filter)


# ─── CLI ─────────────────────────────────────────────────────────────────────

_TOOL_ALIASES = {
    "claude": "Claude Code", "claude-code": "Claude Code", "claudecode": "Claude Code",
}

_KNOWN_FLAGS = {
    "--help", "-h", "--version", "-V", "--prompts", "-p", "--anomalies",
    "--plan", "--activity", "--total", "--impact", "--by-session", "--by-project",
    "--tool-use", "--session", "--project",
    "--export", "--period", "--since", "--tool",
}


def _arg_value(args, flag, default=None):
    """Value following `flag` on the command line, or default."""
    if flag in args:
        i = args.index(flag)
        if i + 1 < len(args) and not args[i + 1].startswith("-"):
            return args[i + 1]
    return default


def _parse_tool(args: list[str]) -> str | None:
    if "--tool" not in args:
        return None
    idx = args.index("--tool")
    if idx + 1 >= len(args):
        return None
    raw = args[idx + 1].lower().strip()
    if raw in ("all", "tous", "*"):
        return None
    canonical = _TOOL_ALIASES.get(raw)
    if canonical:
        return canonical
    for alias, name in _TOOL_ALIASES.items():
        if raw in alias or raw in name.lower():
            return name
    valid = ", ".join(sorted(set(_TOOL_ALIASES.values())))
    raise ValueError(f"Unknown tool '{args[idx + 1]}'. Available: {valid}")


def show_help():
    print(f"""
{BOLD}claude-token-usage{RESET} — Aggregate and analyze Claude Code token consumption.

{BOLD}MODES{RESET}
  claude-token-usage                            Aggregated overview (period, project, model, speed)
  claude-token-usage --prompts  [-p]            Per-exchange detail (text, model, turns, tokens, tools)
  claude-token-usage --anomalies                Technical anomaly detection (cost, cache, tool storms)
  claude-token-usage --activity                 Activity calendar (GitHub-style, by day)
  claude-token-usage --total                    Compact totals (tokens + cost + data span)
  claude-token-usage --impact                   Energy & CO₂ estimate (EcoLogits)
  claude-token-usage --by-session               Overview + per-session table (all sessions)
  claude-token-usage --by-project               Overview + a project → sessions drill-down
  claude-token-usage --project <name>           Scope every view to one project (substring)
  claude-token-usage --tool-use                 Timeline of tool calls (file/command + time)
  claude-token-usage --plan                     Cost breakdown + plan recommendation + optimization tips
  claude-token-usage --export   [file.json]     Export all exchanges to JSON
  claude-token-usage --help     [-h]            This help

{BOLD}FILTERS{RESET}  {DIM}(apply to all modes){RESET}
  --period <period>      Time filter — all, hour, "5 hours", today, yesterday, "7 days", "30 days", "3 months", "6 months", year

  Default period: today. Partial match works ("7" → "Last 7 days").

{BOLD}DATA SOURCE{RESET}
  {CYAN}Claude Code{RESET}    {DIM}~/.claude/projects/{RESET}    ✓ Tokens ✓ Text ✓ Tools ✓ Speed

{BOLD}QUICK START{RESET}
  claude-token-usage                              # Full overview, today
  claude-token-usage --period all                 # All time

{BOLD}PER-EXCHANGE DETAIL{RESET}
  claude-token-usage --prompts                    # Today's exchanges
  claude-token-usage -p --period "7 days"         # Last 7 days

{BOLD}ANALYSIS MODES{RESET}
  claude-token-usage --anomalies                  # Technical anomalies (high cost, tool storms)
  claude-token-usage --anomalies --period "30 days"
  claude-token-usage --plan                       # Cost breakdown + plan recommendation
  claude-token-usage --plan --period all          # Projection based on all-time usage

{BOLD}EXPORT{RESET}
  claude-token-usage --export                     # Save to conversations.json
  claude-token-usage --export out.json --period "7 days"
""")


def cli():
    args = sys.argv[1:]
    if "--version" in args or "-V" in args:
        print(f"tokstat {__version__}")
        return
    if "--help" in args or "-h" in args:
        show_help()
        return

    unknown = [a for a in args if a.startswith("-") and a not in _KNOWN_FLAGS]
    if unknown:
        print(f"\n  {RED}Unknown option(s): {', '.join(unknown)}{RESET}")
        print(f"  Run {BOLD}claude-token-usage --help{RESET} for usage.\n")
        sys.exit(1)

    period = _parse_period(args)
    try:
        tool = _parse_tool(args)
    except ValueError as e:
        print(f"\n  {RED}{e}{RESET}\n")
        sys.exit(1)

    project = _arg_value(args, "--project")

    if "--prompts" in args or "-p" in args:
        show_prompts(_collect_all_exchanges, period, tool,
                     session_filter=_arg_value(args, "--session"),
                     project_filter=project)
    elif "--anomalies" in args:
        show_anomalies(_collect_all_exchanges, period, tool)
    elif "--activity" in args:
        show_activity(_collect_all_exchanges, period, tool)
    elif "--total" in args:
        show_total(_collect_all_exchanges, period, tool)
    elif "--impact" in args:
        show_impact(_collect_all_exchanges, period, tool, _parse_region(args),
                    project_filter=project)
    elif "--tool-use" in args:
        show_tool_use(_collect_all_exchanges, period, tool,
                      session_filter=_arg_value(args, "--session"),
                      project_filter=project)
    elif "--plan" in args:
        show_plan(_collect_all_exchanges, period, tool)
    elif "--export" in args:
        idx = args.index("--export")
        out = "conversations.json"
        if idx + 1 < len(args) and not args[idx + 1].startswith("--"):
            out = args[idx + 1]
        export_conversations(_collect_all_exchanges, out, period, tool,
                             project_filter=project,
                             session_filter=_arg_value(args, "--session"))
    else:
        main(period, tool, by_session="--by-session" in args,
             by_project="--by-project" in args, project_filter=project)

    print_update_notice(__version__)


if __name__ == "__main__":
    cli()
