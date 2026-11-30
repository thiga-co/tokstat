#!/usr/bin/env python3
"""
codex-token-usage — Aggregate and display token consumption from OpenAI Codex.

Scans ~/.codex/sessions/ JSONL files to extract token usage data and estimates costs.

SPDX-License-Identifier: MIT
Copyright (c) 2026 Olivier Bergeret
"""

from __future__ import annotations

from tokstat.cli import __version__

import json
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from tokstat._core import (
    BOLD, DIM, RESET, GREEN, YELLOW, RED, CYAN,
    TOOL_COLORS, PRICING,
    load_pricing, compute_cost,
    resolve_period,
    normalize_project, _warm_worktree_cache,
    show_overview_tables, show_prompts, show_anomalies, show_plan,
    show_activity, show_total, show_impact, show_tool_use, tool_target,
    export_conversations, _parse_period, _parse_region, print_update_notice,
    print_retention_alerts, project_matches, context_window, session_matches,
)

# Register Codex color
TOOL_COLORS["Codex"] = GREEN


# ─── Scanners ────────────────────────────────────────────────────────────────

_CODEX_CHARS_PER_TOK = 4.0


def _ctok(obj) -> int:
    try:
        return int(round(len(json.dumps(obj, default=str)) / _CODEX_CHARS_PER_TOK))
    except (TypeError, ValueError):
        return 0


def collect_context(cutoff=None, session_filter=None) -> dict:
    """Per-session context composition for Codex rollouts, for the --watch
    CONTEXT panel and the sessions table's gauge.

    Exact parts: `total` (last_token_usage.input_tokens — already includes cache,
    the Codex token family) and `window` (model_context_window, logged verbatim).

    Composition: Codex logs the full conversation (messages, reasoning, tool
    calls, tool outputs) AND re-sends a pinned prefix (system instructions + tool
    schemas) each turn, but the running total of logged content can exceed the
    window — Codex keeps the pinned prefix plus the most recent items that fit.
    So we reconstruct the *current* window by keeping the pinned prefix and
    walking conversation items newest-first until we reach the exact `total`,
    then bucket those by kind. Token sizes are chars/≈4 estimates (no tokenizer),
    labelled estimated; the gauge/total/window are exact. (This replaces the
    earlier, wrong "truncates silently → n/a" verdict.)
    """
    base = Path.home() / ".codex" / "sessions"
    if not base.exists():
        return {}
    cutoff_ts = cutoff.timestamp() if cutoff else None
    out: dict = {}
    for jsonl_file in base.rglob("*.jsonl"):
        sid = jsonl_file.stem
        if session_filter and not session_matches(sid, session_filter):
            continue
        try:
            if cutoff_ts and jsonl_file.stat().st_mtime < cutoff_ts:
                continue
        except OSError:
            continue
        window = 0
        total = 0
        model = ""
        project = "unknown"
        last_ts = None
        tools_tok = 0            # pinned: tool/function schemas
        instr_tok = 0            # pinned: developer/system instructions
        convo: list = []         # [(category, tokens)] in file order
        tools_called: dict = {}  # tool name -> call count
        trend: list = []         # context size per turn (last_token_usage.input)
        try:
            with open(jsonl_file, "r", errors="replace") as fh:
                for raw in fh:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        r = json.loads(raw)
                    except (ValueError, TypeError):
                        continue
                    ts_str = r.get("timestamp")
                    try:
                        if ts_str:
                            last_ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                    except (ValueError, AttributeError):
                        pass
                    if r.get("type") == "turn_context":
                        tc = r.get("payload") or r
                        model = tc.get("model") or model
                        project = tc.get("cwd") or project
                        continue
                    p = r.get("payload")
                    if not isinstance(p, dict):
                        continue
                    pt = p.get("type")
                    if pt == "task_started":
                        window = p.get("model_context_window") or window
                    elif pt == "token_count":
                        info = p.get("info") or {}
                        window = window or info.get("model_context_window") or 0
                        ltu = info.get("last_token_usage") or {}
                        if ltu.get("input_tokens"):
                            total = ltu["input_tokens"]
                            if not trend or trend[-1] != total:
                                trend.append(total)
                    # Content items (response_item.*). event_msg/item_completed
                    # wraps the same items — skip it so we don't double-count.
                    elif pt == "additional_tools":
                        tools_tok += _ctok(p.get("tools") or p)
                    elif pt == "message":
                        if p.get("role") == "developer":
                            instr_tok += _ctok(p.get("content"))
                        else:
                            convo.append(("messages", _ctok(p.get("content"))))
                    elif pt == "reasoning":
                        convo.append(("thinking", _ctok(p.get("summary") or p.get("content"))))
                    elif pt in ("function_call", "custom_tool_call"):
                        nm = p.get("name") or p.get("tool_name") or "tool"
                        tools_called[nm] = tools_called.get(nm, 0) + 1
                        convo.append(("tool calls", _ctok(p.get("arguments") or p.get("input"))))
                    elif pt in ("function_call_output", "custom_tool_call_output"):
                        convo.append(("tool output", _ctok(p.get("output"))))
        except (OSError, IOError):
            continue
        if total <= 0:
            continue

        # Keep the pinned prefix + most-recent conversation that fits the window.
        budget = max(0, total - tools_tok - instr_tok)
        kept: dict = {}
        acc = 0
        for cat, tok in reversed(convo):
            if acc >= budget:
                break
            take = min(tok, budget - acc)
            if take > 0:
                kept[cat] = kept.get(cat, 0) + take
                acc += take
        dynamic = sorted(kept.items(), key=lambda x: -x[1])

        out[sid] = {
            "session_id": sid, "tool": "Codex",
            "model": model or "", "project": project,
            "ts": last_ts, "total": total,
            "window": int(window) if window else context_window(model, last_ts),
            "compactions": 0,
            "system": instr_tok, "tools": tools_tok, "tools_top": [],
            "dynamic": dynamic,
            "calls": sorted(tools_called.items(), key=lambda x: -x[1]),
            "trend": list(trend),
        }
    return out


def scan_codex() -> list[dict]:
    """Scan Codex session JSONL files for token usage.

    Token data is in event_msg records with payload.type == "token_count".
    Project cwd comes from the session_meta record in the same file.
    """
    records = []
    base = Path.home() / ".codex" / "sessions"
    if not base.exists():
        return records
    for jsonl_file in base.rglob("*.jsonl"):
        project = "unknown"
        current_model = "codex-unknown"
        current_effort = ""
        try:
            with open(jsonl_file, "r", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    payload = rec.get("payload", {})
                    if not isinstance(payload, dict):
                        continue
                    if rec.get("type") == "session_meta":
                        project = payload.get("cwd", "unknown")
                        continue
                    if rec.get("type") == "turn_context":
                        if payload.get("model"):
                            current_model = payload["model"]
                        current_effort = payload.get("effort", "")
                        continue
                    if rec.get("type") == "event_msg" and payload.get("type") == "token_count":
                        info = payload.get("info") or {}
                        usage = info.get("last_token_usage") or info.get("total_token_usage") or {}
                        if not usage:
                            continue
                        ts_str = rec.get("timestamp", "")
                        try:
                            ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                        except (ValueError, AttributeError):
                            continue
                        # Codex's input_tokens is the FULL prompt and already
                        # includes cached_input_tokens; subtract so the cached
                        # portion isn't billed at the full input rate too.
                        cached = usage.get("cached_input_tokens", 0) or 0
                        raw_in = usage.get("input_tokens", 0) or 0
                        tokens = {
                            "input":       max(raw_in - cached, 0),
                            "output":      usage.get("output_tokens", 0),
                            "cache_read":  cached,
                            "cache_write": 0,
                        }
                        model = current_model
                        if current_effort and current_effort != "medium":
                            model = f"{model} [{current_effort}]"
                        records.append({
                            "tool":       "Codex",
                            "model":      model,
                            "project":    project,
                            "ts":         ts,
                            "session_id": jsonl_file.stem,
                            **tokens,
                            "cost":       compute_cost(tokens, model, ts),
                        })
        except (OSError, IOError):
            continue
    return records


def scan_speed_codex() -> list[dict]:
    """Extract output speed (tokens/sec) from Codex session JSONL files."""
    results = []
    base = Path.home() / ".codex" / "sessions"
    if not base.exists():
        return results
    for jsonl_file in base.rglob("*.jsonl"):
        try:
            events = []
            with open(jsonl_file, "r", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        events.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue

            last_user_ts = None
            last_tc_ts = None
            current_model = "codex-unknown"
            current_effort = ""
            after_tool_call = False

            for rec in events:
                p = rec.get("payload") or {}
                if not isinstance(p, dict):
                    continue
                ts_str = rec.get("timestamp", "")
                rtype = rec.get("type", "")
                ptype = p.get("type", "")

                if rtype == "turn_context":
                    if p.get("model"):
                        current_model = p["model"]
                    current_effort = p.get("effort", "")
                    continue
                if ptype == "user_message":
                    try:
                        last_user_ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                    except (ValueError, AttributeError):
                        pass
                    last_tc_ts = None
                    after_tool_call = False
                    continue
                if ptype == "task_started":
                    last_tc_ts = None
                    after_tool_call = False
                    continue
                if ptype in ("function_call_output", "custom_tool_call_output"):
                    after_tool_call = True
                    continue
                if ptype == "token_count" and p.get("info"):
                    info = p["info"]
                    last_usage = info.get("last_token_usage") or {}
                    # output_tokens already includes reasoning_output_tokens.
                    out = last_usage.get("output_tokens", 0) or 0
                    if out < 10:
                        after_tool_call = False
                        continue
                    try:
                        tc_ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                    except (ValueError, AttributeError):
                        continue
                    if after_tool_call:
                        last_tc_ts = tc_ts
                        after_tool_call = False
                        continue
                    start = last_tc_ts or last_user_ts
                    if start is None:
                        continue
                    dt = (tc_ts - start).total_seconds()
                    if 0.3 < dt < 120:
                        speed = out / dt
                        if speed > 500:
                            last_tc_ts = tc_ts
                            continue
                        model = current_model
                        if current_effort and current_effort != "medium":
                            model = f"{model} [{current_effort}]"
                        results.append({
                            "tool":       "Codex",
                            "model":      model,
                            "ts":         tc_ts,
                            "session_id": jsonl_file.stem,
                            "tokens":     out,
                            "duration":   dt,
                            "speed":      speed,
                            "ttft":     ((tc_ts - last_user_ts).total_seconds() - dt
                                         if last_tc_ts is None and last_user_ts else None),
                        })
                    last_tc_ts = tc_ts
                    after_tool_call = False
        except (OSError, IOError):
            continue
    return results


# Codex stores several synthetic messages with role=user that aren't real
# prompts: environment/context injections, shell-command echoes, AGENTS.md
# instructions, etc. They must not be counted as exchanges.
_CODEX_SYNTHETIC_PREFIXES = (
    "<environment_context>", "<user_shell_command>", "<user_instructions>",
    "<context>", "# AGENTS.md", "<editor_context>", "<attached_files>",
)


def _is_synthetic_user_text(text: str) -> bool:
    t = (text or "").lstrip()
    return any(t.startswith(p) for p in _CODEX_SYNTHETIC_PREFIXES)


_CODEX_CMD_RE = re.compile(r'"cmd"\s*:\s*"((?:[^"\\]|\\.)*)"')
_CODEX_PATCH_RE = re.compile(r'\*\*\* (?:Add|Update|Delete) File:\s*([^\\\n"]+)')


def _codex_input_target(s: str) -> str:
    """Pull a readable target from a newer Codex tool `input` JS snippet:
    the shell command, or the file a patch touches."""
    m = _CODEX_CMD_RE.search(s)
    if m:
        cmd = m.group(1).replace('\\"', '"').replace("\\n", " ").replace("\\t", " ")
        return " ".join(cmd.split())
    m = _CODEX_PATCH_RE.search(s)
    if m:
        return "patch " + m.group(1).strip()
    return " ".join(s.split())[:100]


def _extract_exchanges_codex(jsonl_path: str) -> list[dict]:
    """Parse a Codex rollout JSONL transcript into exchanges."""
    try:
        with open(jsonl_path, "r", errors="replace") as f:
            lines = []
            for raw in f:
                raw = raw.strip()
                if raw:
                    try:
                        lines.append(json.loads(raw))
                    except json.JSONDecodeError:
                        pass
    except (OSError, IOError):
        return []

    exchanges = []
    current = None
    current_model = None
    current_effort = ""
    current_cwd = None
    last_ctx = 0                       # most recent context size (token_count)
    awaiting_post: list[dict] = []     # compaction events waiting for post_tokens
    pending_compactions: list[dict] = []

    def _label(model, effort):
        """Same display name scan_codex uses, so token rows and prompt/turn
        rows land on a single model line."""
        m = model or "codex-unknown"
        if effort and effort != "medium":
            m = f"{m} [{effort}]"
        return m

    for rec in lines:
        rec_type = rec.get("type")
        payload = rec.get("payload", {})
        if not isinstance(payload, dict):
            continue
        ts_str = rec.get("timestamp")
        try:
            ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00")) if ts_str else None
        except (ValueError, AttributeError):
            ts = None

        # Context-compaction event. Codex's record has no pre/post token
        # counts, so derive them: pre = last context size seen, post = the
        # context size at the next token_count. No trigger/duration exposed.
        if rec_type == "compacted":
            ev = {"trigger": None, "pre_tokens": last_ctx or None,
                  "post_tokens": None, "duration_ms": None, "timestamp": ts_str}
            if current is not None:
                current["compactions"].append(ev)
            else:
                pending_compactions.append(ev)
            awaiting_post.append(ev)
            continue

        if rec_type == "session_meta":
            # cwd is established once per session here; turn_context may or
            # may not repeat it. Use it as the baseline project so exchanges
            # before the first turn_context aren't attributed to "unknown".
            if payload.get("cwd"):
                current_cwd = payload["cwd"]

        elif rec_type == "turn_context":
            if payload.get("model"):
                current_model = payload["model"]
            current_effort = payload.get("effort", "") or ""
            if payload.get("cwd"):
                current_cwd = payload["cwd"]
            # A real prompt can precede the first turn_context, so its model
            # was unknown at creation. Backfill it once the model is known.
            if (current is not None and current_model
                    and current["model"].startswith("codex-unknown")):
                current["model"] = _label(current_model, current_effort)

        elif rec_type == "response_item" and payload.get("role") == "user":
            text = ""
            for c in payload.get("content", []):
                if isinstance(c, dict) and c.get("type") == "input_text":
                    text = c.get("text", "").strip()
                    break
            # Skip Codex's synthetic context/shell/AGENTS injections — they
            # carry role=user but aren't real prompts. Tokens from later
            # turn_context turns still accrue to the current real exchange.
            if _is_synthetic_user_text(text):
                continue
            if current:
                exchanges.append(current)
            current = {
                "user_text": text, "assistant_texts": [], "tool_errors": [],
                "tools_used": {}, "num_turns": 0,
                "model": _label(current_model, current_effort),
                "project": current_cwd, "ts": ts, "last_ts": ts,
                "first_assistant_ts": None,
                "tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0},
                "cost": 0.0,
                "context_peak": 0, "context_first": None, "context_last": 0,
                "compactions": pending_compactions,
                "tool_calls": [],
                "_sections": {"files": 0, "tool_output": 0, "thinking": 0,
                              "messages": _ctok(text), "images": 0},
            }
            pending_compactions = []

        elif (rec_type == "response_item"
              and payload.get("type") in ("function_call", "custom_tool_call",
                                          "local_shell_call")
              and current):
            if ts:
                current["last_ts"] = ts
            name = payload.get("name") or payload.get("type")
            target = ""
            raw = payload.get("arguments")
            if isinstance(raw, str):
                try:
                    target = tool_target(name, json.loads(raw))
                except (json.JSONDecodeError, TypeError):
                    pass
            elif isinstance(raw, dict):
                target = tool_target(name, raw)
            # Newer Codex wraps the call in a JS snippet under `input`, e.g.
            # tools.exec_command({"cmd":"…"}) or an apply_patch heredoc.
            if not target and isinstance(payload.get("input"), str):
                target = _codex_input_target(payload["input"])
            if "_sections" in current:
                current["_sections"]["messages"] += _ctok(
                    payload.get("arguments") or payload.get("input"))
            current["tool_calls"].append({
                "ts": ts, "name": name, "target": target, "error": False,
            })

        elif (rec_type == "response_item"
              and payload.get("type") in ("function_call_output",
                                          "custom_tool_call_output")
              and current and "_sections" in current):
            current["_sections"]["tool_output"] += _ctok(payload.get("output"))

        elif (rec_type == "response_item" and payload.get("type") == "reasoning"
              and current and "_sections" in current):
            current["_sections"]["thinking"] += _ctok(
                payload.get("summary") or payload.get("content"))

        elif rec_type == "response_item" and payload.get("role") == "assistant" and current:
            if ts:
                current["last_ts"] = ts
                if current.get("first_assistant_ts") is None:
                    current["first_assistant_ts"] = ts   # for TTFT
            current["num_turns"] += 1
            for c in payload.get("content", []):
                if isinstance(c, dict) and c.get("type") == "output_text":
                    t = c.get("text", "").strip()
                    if t:
                        current["assistant_texts"].append(t)
                        if "_sections" in current:
                            current["_sections"]["messages"] += _ctok(t)

        elif rec_type == "event_msg" and payload.get("type") == "token_count" and current:
            if ts:
                current["last_ts"] = ts
            info = payload.get("info") or {}
            last = info.get("last_token_usage") or {}
            if last:
                cached  = last.get("cached_input_tokens", 0) or 0
                # input_tokens includes cached → subtract; output_tokens
                # already includes reasoning_output_tokens → don't re-add.
                inp     = max((last.get("input_tokens", 0) or 0) - cached, 0)
                out     = last.get("output_tokens", 0) or 0
                current["tokens"]["input"]      += inp
                current["tokens"]["output"]     += out
                current["tokens"]["cache_read"] += cached
                current["cost"] += compute_cost(
                    {"input": inp, "output": out, "cache_read": cached, "cache_write": 0},
                    current_model or "", current.get("ts"),
                )
                # Context size at this call = full input sent (incl. cached).
                # Codex logs a zero-usage token_count right after a compaction
                # (a reset artifact); ignore those so peak/pre/post stay real.
                ctx = last.get("input_tokens", 0) or 0
                if ctx > 0:
                    if ctx > current["context_peak"]:
                        current["context_peak"] = ctx
                    if current.get("context_first") is None:
                        current["context_first"] = ctx
                    current["context_last"] = ctx
                    last_ctx = ctx
                    # post_tokens = first real context size after a compaction.
                    if awaiting_post:
                        for ev in awaiting_post:
                            ev["post_tokens"] = ctx
                        awaiting_post = []

    if current:
        exchanges.append(current)
    for ex in exchanges:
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
        sec = ex.pop("_sections", None) or {}
        parts = [(lbl, sec.get(k, 0)) for lbl, k in
                 (("files read", "files"), ("tool output", "tool_output"),
                  ("thinking", "thinking"), ("messages", "messages"))]
        parts = [(lbl, tk) for lbl, tk in parts if tk > 0]
        parts.sort(key=lambda x: -x[1])
        ex["context_sections"] = parts
        ex["context_added"] = sum(tk for _, tk in parts)
    return exchanges


def _collect_all_exchanges(cutoff: datetime, tool_filter: str | None = None,
                           cutoff_end: datetime | None = None) -> tuple[list[dict], dict[str, int]]:
    """Collect Codex exchanges filtered by time."""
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

    codex_base = Path.home() / ".codex" / "sessions"
    if codex_base.exists():
        for jsonl_file in codex_base.rglob("rollout-*.jsonl"):
            exs = _extract_exchanges_codex(str(jsonl_file))
            for ex in exs:                           # session = source rollout
                ex["session_id"] = jsonl_file.stem
            _add("Codex", exs)

    _warm_worktree_cache(set(e.get("project") or "unknown" for e in all_exchanges))
    return all_exchanges, tool_counts


# ─── Main (aggregated overview) ──────────────────────────────────────────────

def main(period_name: str | None = None, tool_filter: str | None = None,
         by_session: bool = False, by_project: bool = False,
         project_filter: str | None = None):
    print(f"\n{BOLD} Token Usage — Codex{RESET}")
    print(f"{DIM}  Loading pricing from LiteLLM...{RESET}")
    load_pricing()
    if PRICING:
        print(f"  {DIM}{len(PRICING)} models loaded{RESET}")
    print(f"{DIM}  Scanning ~/.codex/sessions/...{RESET}\n")

    try:
        cutoff, cutoff_end, period_label = resolve_period(period_name)
    except ValueError as e:
        print(f"  {RED}{e}{RESET}\n")
        return

    data_path = "~/.codex/"
    expanded = Path(data_path.replace("~", str(Path.home())))
    if not expanded.exists():
        print(f"  {DIM}Codex not found at {data_path}{RESET}\n")
        return

    records = scan_codex()
    records = [r for r in records
               if r["ts"] >= cutoff and (cutoff_end is None or r["ts"] < cutoff_end)]
    if project_filter:
        records = [r for r in records if project_matches(r.get("project"), project_filter)]

    if records:
        print(f"  {GREEN}●{RESET} {'Codex':<12} {len(records):>6} records from {data_path}")
    print()
    print_retention_alerts(["Codex"])
    print(f"  Period: {BOLD}{period_label}{RESET}")
    if project_filter:
        print(f"  Project: {BOLD}{project_filter}{RESET}")

    if not records:
        print(f"\n  {YELLOW}No token usage data found.{RESET}\n")
        return

    speed_records = scan_speed_codex()
    speed_records = [sr for sr in speed_records
                     if sr["ts"] >= cutoff and (cutoff_end is None or sr["ts"] < cutoff_end)]

    exchanges, _ = _collect_all_exchanges(cutoff, tool_filter, cutoff_end)
    show_overview_tables(records, speed_records, cutoff, cutoff_end, period_label,
                         tool_filter, all_exchanges=exchanges,
                         by_session=by_session, by_project=by_project,
                         project_filter=project_filter)


# ─── CLI ─────────────────────────────────────────────────────────────────────

_TOOL_ALIASES = {
    "codex": "Codex", "openai": "Codex",
}

_KNOWN_FLAGS = {
    "--help", "-h", "--version", "-V", "--prompts", "-p", "--anomalies",
    "--plan", "--activity", "--total", "--impact", "--by-session", "--by-project",
    "--tool-use", "--session", "--project", "--export", "--period", "--since", "--tool",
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
{BOLD}codex-token-usage{RESET} — Aggregate and analyze Codex (OpenAI) token consumption.

{BOLD}MODES{RESET}
  codex-token-usage                            Aggregated overview (period, project, model, speed)
  codex-token-usage --prompts  [-p]            Per-exchange detail (text, model, turns, tokens)
  codex-token-usage --anomalies                Technical anomaly detection (cost, cache, tool storms)
  codex-token-usage --activity                 Activity calendar (GitHub-style, by day)
  codex-token-usage --total                    Compact totals (tokens + cost + data span)
  codex-token-usage --impact                   Energy & CO₂ estimate (EcoLogits)
  codex-token-usage --by-session               Overview + per-session table (all sessions)
  codex-token-usage --by-project               Overview + a project → sessions drill-down
  codex-token-usage --project <name>           Scope every view to one project (substring)
  codex-token-usage --tool-use                 Timeline of tool calls (file/command + time)
  codex-token-usage --plan                     Cost breakdown + plan recommendation + optimization tips
  codex-token-usage --export   [file.json]     Export all exchanges to JSON
  codex-token-usage --help     [-h]            This help

{BOLD}FILTERS{RESET}  {DIM}(apply to all modes){RESET}
  --period <period>      Time filter — all, hour, "5 hours", today, yesterday, "7 days", "30 days", "3 months", "6 months", year

  Default period: today. Partial match works ("7" → "Last 7 days").

{BOLD}DATA SOURCE{RESET}
  {GREEN}Codex{RESET}    {DIM}~/.codex/sessions/{RESET}    ✓ Tokens ✓ Text ✓ Speed

{BOLD}QUICK START{RESET}
  codex-token-usage                              # Full overview, today
  codex-token-usage --period all                 # All time

{BOLD}PER-EXCHANGE DETAIL{RESET}
  codex-token-usage --prompts                    # Today's exchanges
  codex-token-usage -p --period "7 days"         # Last 7 days

{BOLD}ANALYSIS MODES{RESET}
  codex-token-usage --anomalies                  # Technical anomalies (high cost, tool storms)
  codex-token-usage --anomalies --period "30 days"
  codex-token-usage --plan                       # Cost breakdown + plan recommendation
  codex-token-usage --plan --period all          # Projection based on all-time usage

{BOLD}EXPORT{RESET}
  codex-token-usage --export                     # Save to conversations.json
  codex-token-usage --export out.json --period "7 days"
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
        print(f"  Run {BOLD}codex-token-usage --help{RESET} for usage.\n")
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
