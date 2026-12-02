#!/usr/bin/env python3
"""
tokstat — Unified view of token consumption across all supported AI coding
assistants (Claude Code, Codex, Cursor, Kiro, Gemini CLI, Antigravity).

SPDX-License-Identifier: MIT
Copyright (c) 2026 Olivier Bergeret
"""

from __future__ import annotations

import inspect
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tokstat.cli import (
    __version__,
    scan_claude_code, scan_speed_claude_code,
    _collect_all_exchanges as _collect_claude,
)
from tokstat.codex_cli import (
    scan_codex, scan_speed_codex,
    _collect_all_exchanges as _collect_codex,
)
from tokstat.cursor_cli import (
    scan_cursor,
    _collect_all_exchanges as _collect_cursor,
)
from tokstat.kiro_cli import (
    scan_kiro,
    _collect_all_exchanges as _collect_kiro,
)
from tokstat.gemini_cli import (
    scan_gemini, scan_speed_gemini,
    _collect_all_exchanges as _collect_gemini,
    _BASE as _GEMINI_BASE,
)
from tokstat.opencode_cli import (
    scan_opencode, scan_speed_opencode,
    _collect_all_exchanges as _collect_opencode,
    _DB as _OPENCODE_DB, _MSG_BASE as _OPENCODE_MSG_BASE,
)
from tokstat.claude_web_cli import (
    scan_claude_web,
    _collect_all_exchanges as _collect_claude_web,
)
from tokstat.chatgpt_web_cli import (
    scan_chatgpt_web,
    _collect_all_exchanges as _collect_chatgpt_web,
)
from tokstat.antigravity_cli import (
    scan_antigravity, scan_speed_antigravity,
    _collect_all_exchanges as _collect_antigravity,
    _CONV_DIR as _AG_CONV_DIR,
)
from tokstat.copilot_cli import (
    scan_copilot,
    _collect_all_exchanges as _collect_copilot,
    _copilot_present,
)
from tokstat.pi_cli import (
    scan_pi, scan_speed_pi,
    _collect_all_exchanges as _collect_pi,
    PI_SESSIONS as _PI_SESSIONS,
)
from tokstat.qwen_cli import (
    scan_qwen, scan_speed_qwen,
    _collect_all_exchanges as _collect_qwen,
    QWEN_PROJECTS as _QWEN_PROJECTS,
)
from tokstat.copilotcli_cli import (
    scan_copilotcli, scan_speed_copilotcli,
    _collect_all_exchanges as _collect_copilotcli,
    COPILOT_CLI_DB as _COPILOT_CLI_DB,
)

from tokstat._core import (
    BOLD, DIM, RESET, YELLOW, RED,
    TOOL_COLORS, PRICING,
    load_pricing,
    resolve_period,
    _warm_worktree_cache,
    show_overview_tables, show_prompts, show_anomalies, show_plan,
    show_activity, show_total, show_impact, show_tool_use,
    export_conversations, _parse_period, _parse_region, print_update_notice,
    print_retention_alerts,
    compute_overview_state, project_matches, session_matches,
    tstamp, timing_enabled, tstamp_scan,
)


# Map each known tool name → (scanner, speed_scanner_or_None, collector, data_label, presence_probe)
# `presence_probe` cheaply reports whether the tool has any data on disk, so a
# tool with nothing in the selected period still appears (as "0 records").
_TOOLS = [
    ("Claude Code",  scan_claude_code,   scan_speed_claude_code, _collect_claude,      "~/.claude/", None),
    ("Codex",        scan_codex,         scan_speed_codex,       _collect_codex,       "~/.codex/", None),
    ("Cursor",       scan_cursor,        None,                   _collect_cursor,
     "~/Library/.../Cursor/", None),
    ("Kiro",         scan_kiro,          None,                   _collect_kiro,
     "~/Library/Application Support/Kiro/", None),
    ("GitHub Copilot", scan_copilot,     None,                   _collect_copilot,
     "VS Code Copilot Chat store", _copilot_present),
    ("Gemini CLI",   scan_gemini,        scan_speed_gemini,      _collect_gemini,      "~/.gemini/", None),
    ("Antigravity",  scan_antigravity,   scan_speed_antigravity, _collect_antigravity, "~/.gemini/antigravity-cli/",
     lambda: _path_exists(_AG_CONV_DIR)),
    ("opencode",     scan_opencode,      scan_speed_opencode,    _collect_opencode,
     "~/.local/share/opencode/",
     lambda: _path_exists(_OPENCODE_DB) or _path_exists(_OPENCODE_MSG_BASE)),
    ("pi",           scan_pi,            scan_speed_pi,          _collect_pi,
     "~/.pi/agent/sessions/", lambda: _path_exists(_PI_SESSIONS)),
    ("Qwen Code",    scan_qwen,          scan_speed_qwen,        _collect_qwen,
     "~/.qwen/projects/", lambda: _path_exists(_QWEN_PROJECTS)),
    ("Copilot CLI",  scan_copilotcli,    scan_speed_copilotcli,  _collect_copilotcli,
     "~/.copilot/session-store.db", lambda: _path_exists(_COPILOT_CLI_DB)),
    ("Claude.ai",    scan_claude_web,    None,                   _collect_claude_web,
     "claude.ai (web)", None),
    ("ChatGPT",      scan_chatgpt_web,   None,                   _collect_chatgpt_web,
     "chatgpt.com (web)", None),
]


def _path_exists(path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _supports_cutoff(fn) -> bool:
    """True when a scanner accepts cutoff=... (period-aware scans skip whole
    sources that cannot hold in-period data)."""
    if fn is None:
        return False
    try:
        return "cutoff" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


_TOOL_ALIASES = {
    "claude": "Claude Code", "claude-code": "Claude Code", "claudecode": "Claude Code",
    "codex":  "Codex",       "openai":      "Codex",
    "cursor": "Cursor",
    "kiro":   "Kiro",
    "copilot": "GitHub Copilot", "github-copilot": "GitHub Copilot",
    "gh-copilot": "GitHub Copilot", "ghcopilot": "GitHub Copilot",
    "copilot-cli": "Copilot CLI", "copilotcli": "Copilot CLI",
    "gh-copilot-cli": "Copilot CLI",
    "gemini": "Gemini CLI",  "gemini-cli":  "Gemini CLI",
    "antigravity": "Antigravity", "agy": "Antigravity",
    "opencode": "opencode",  "open-code":   "opencode",
    "pi": "pi",              "pi-coding-agent": "pi",
    "qwen": "Qwen Code",     "qwen-code": "Qwen Code", "qwencode": "Qwen Code",
    "claude.ai": "Claude.ai", "claude-web": "Claude.ai", "claudeai": "Claude.ai",
    "chatgpt":   "ChatGPT",   "chatgpt.com": "ChatGPT",  "chatgpt-web": "ChatGPT",
}


def _scan_all(tool_filter: str | None, cutoff: datetime | None = None,
              cutoff_end: datetime | None = None,
              exclude: set | None = None) -> tuple[list[dict], list[dict], list[tuple[str, int, str]]]:
    """Run every registered scanner. Returns (records, speed_records, per_tool_counts).
    `exclude` names tools to skip entirely (the live dashboard skips web-export
    tools, which can never be an active session)."""
    records: list[dict] = []
    speed_records: list[dict] = []
    counts: list[tuple[str, int, str]] = []  # (tool, n_records, data_path)

    for tool_name, scan_fn, speed_fn, _collect, data_path, presence in _TOOLS:
        if tool_filter and tool_name != tool_filter:
            continue
        if exclude and tool_name in exclude:
            continue
        t_scan = time.monotonic()
        try:
            if _supports_cutoff(scan_fn):
                tool_records = scan_fn(cutoff=cutoff, cutoff_end=cutoff_end)
            else:
                tool_records = scan_fn()
        except Exception:
            tool_records = []
        records.extend(tool_records)
        n_total = len(tool_records)
        if n_total == 0 and presence is not None and presence():
            n_total = 1     # has data on disk, just none in the selected period
        counts.append((tool_name, n_total, data_path))
        tstamp_scan(tool_name, t_scan, len(tool_records))

        if speed_fn is not None:
            t_speed = time.monotonic()
            try:
                if _supports_cutoff(speed_fn):
                    speed = speed_fn(cutoff=cutoff, cutoff_end=cutoff_end)
                else:
                    speed = speed_fn()
                speed_records.extend(speed)
            except Exception:
                speed = []
            tstamp_scan(f"{tool_name} (speed)", t_speed, len(speed))

    return records, speed_records, counts


def _collect_all_exchanges(cutoff: datetime, tool_filter: str | None = None,
                           cutoff_end: datetime | None = None,
                           exclude: set | None = None) -> tuple[list[dict], dict[str, int]]:
    """Aggregate exchanges from every registered tool."""
    all_exchanges: list[dict] = []
    tool_counts: dict[str, int] = {}

    for tool_name, _scan, _speed, collect_fn, _path, _presence in _TOOLS:
        if tool_filter and tool_name != tool_filter:
            continue
        if exclude and tool_name in exclude:
            continue
        t_collect = time.monotonic()
        try:
            exchanges, counts = collect_fn(cutoff, tool_filter, cutoff_end)
        except Exception:
            exchanges, counts = [], {}
        tstamp_scan(f"{tool_name} (exchanges)", t_collect, len(exchanges))
        all_exchanges.extend(exchanges)
        for k, v in counts.items():
            tool_counts[k] = tool_counts.get(k, 0) + v

    _warm_worktree_cache(set(e.get("project") or "unknown" for e in all_exchanges))
    return all_exchanges, tool_counts


def _span_label(timestamps: list) -> str:
    """Human span between the earliest and latest timestamp: '—' for none,
    days up to ~2 months, then months."""
    if not timestamps:
        return "—"
    d = (max(timestamps) - min(timestamps)).total_seconds() / 86400.0
    if d < 1:
        return "1 day"
    if d < 60:
        return f"{round(d)} days"
    return f"{round(d / 30.44)} months"


# ─── Main (aggregated overview) ──────────────────────────────────────────────

def _render_overview(period_name: str | None, tool_filter: str | None,
                     header_suffix: str = "",
                     prev_state: dict | None = None,
                     by_session: bool = False,
                     by_project: bool = False,
                     project_filter: str | None = None,
                     session_filter: str | None = None) -> tuple[bool, dict | None]:
    """Scan all sources and print the overview tables.

    Returns (ok, current_state). `current_state` is the snapshot of the
    aggregated metrics — pass it back as `prev_state` next call to highlight
    rows that changed.
    """
    print(f"\n{tstamp()}{BOLD} Token Usage — All tools{RESET}{header_suffix}")
    print(f"{tstamp()}{DIM}  Scanning all data sources...{RESET}\n")

    try:
        cutoff, cutoff_end, period_label = resolve_period(period_name)
    except ValueError as e:
        print(f"  {RED}{e}{RESET}\n")
        return False, None

    records, speed_records, counts = _scan_all(tool_filter, cutoff, cutoff_end)

    records = [r for r in records
               if r["ts"] >= cutoff and (cutoff_end is None or r["ts"] < cutoff_end)]
    speed_records = [sr for sr in speed_records
                     if sr["ts"] >= cutoff and (cutoff_end is None or sr["ts"] < cutoff_end)]
    exchanges, _ = _collect_all_exchanges(cutoff, tool_filter, cutoff_end)

    if project_filter:
        records = [r for r in records
                   if project_matches(r.get("project"), project_filter)]
        speed_records = [sr for sr in speed_records
                         if project_matches(sr.get("project"), project_filter)]
        exchanges = [e for e in exchanges
                     if project_matches(e.get("project"), project_filter)]
    if session_filter:
        records = [r for r in records
                   if session_matches(r.get("session_id"), session_filter)]
        speed_records = [sr for sr in speed_records
                         if session_matches(sr.get("session_id"), session_filter)]
        exchanges = [e for e in exchanges
                     if session_matches(e.get("session_id"), session_filter)]

    for tool_name, n_total, data_path in counts:
        if n_total == 0:
            continue
        tool_ts = [r["ts"] for r in records if r.get("tool") == tool_name]
        n_in_period = len(tool_ts)
        color = TOOL_COLORS.get(tool_name, "")
        span = f"{DIM}{_span_label(tool_ts):>10}{RESET}"
        since = (f"{DIM}since {min(tool_ts).strftime('%Y-%m-%d')}{RESET}"
                 if tool_ts else f"{DIM}{'—':>16}{RESET}")
        print(f"{tstamp()}  {color}●{RESET} {tool_name:<12} {n_in_period:>6} records · "
              f"{span} · {since} from {data_path}")

    print()
    print_retention_alerts(name for name, n_total, _ in counts if n_total > 0)

    print(f"  Period: {BOLD}{period_label}{RESET}")
    if project_filter:
        print(f"  Project: {BOLD}{project_filter}{RESET}")
    if session_filter:
        print(f"  Session: {BOLD}{session_filter}{RESET}")

    state = compute_overview_state(records, exchanges, cutoff, cutoff_end, period_label)
    changed_keys: set | None = None
    if prev_state is not None:
        changed_keys = {k for k, v in state.items() if prev_state.get(k) != v}

    if not records:
        print(f"\n  {YELLOW}No token usage data found.{RESET}\n")
        return True, state

    show_overview_tables(records, speed_records, cutoff, cutoff_end, period_label,
                         tool_filter, all_exchanges=exchanges, changed_keys=changed_keys,
                         by_session=by_session, by_project=by_project,
                         session_filter=session_filter)
    return True, state


def main(period_name: str | None = None, tool_filter: str | None = None,
         by_session: bool = False, by_project: bool = False,
         project_filter: str | None = None, session_filter: str | None = None):
    print(f"{tstamp()}{DIM}  Loading pricing from LiteLLM...{RESET}")
    load_pricing()
    if PRICING:
        print(f"{tstamp()}  {DIM}{len(PRICING)} models loaded{RESET}")
    _render_overview(period_name, tool_filter, by_session=by_session,
                     by_project=by_project, project_filter=project_filter,
                     session_filter=session_filter)


def _live_window_cutoff(now: datetime) -> datetime:
    """Earliest timestamp the live dashboard needs: today's data (for the
    "today $" total) and at least the last ~65 min (for the 60-min burn
    sparkline, even just after local midnight). Scanning from here keeps each
    refresh cheap — cutoff-aware scanners skip everything older."""
    local_midnight = now.astimezone().replace(
        hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    return min(local_midnight, now - timedelta(minutes=65))


# Imported web exports (claude.ai / ChatGPT) can never be a *live* session, and
# their scanners are among the slowest — skip them in the live loop.
_LIVE_EXCLUDE = {"Claude.ai", "ChatGPT"}

# On-disk roots per tool, for the incremental cache's change-detection. A tool
# listed here is re-scanned only when its store's fingerprint (file count, newest
# mtime, total size) changes since the last tick — so a quiet system does ~zero
# parsing and an active one re-parses only the tool that moved. Tools absent from
# this map (Cursor/Kiro/Copilot — all cheap, sub-0.1s scanners) are re-scanned
# every tick as before.
_STORE_ROOTS = {
    "Claude Code": [Path.home() / ".claude" / "projects"],
    "Codex":       [Path.home() / ".codex" / "sessions"],
    "Gemini CLI":  [_GEMINI_BASE],
    "Antigravity": [_AG_CONV_DIR],
    "opencode":    [_OPENCODE_DB, _OPENCODE_MSG_BASE],
    "pi":          [_PI_SESSIONS],
    "Qwen Code":   [_QWEN_PROJECTS],
    "Copilot CLI": [_COPILOT_CLI_DB],
}


def _store_fingerprint(roots) -> tuple:
    """A cheap (stat-only) signature of a tool's store: (file_count, newest
    mtime, total size). Any append, new file or deletion changes it."""
    n = 0
    newest = 0.0
    size = 0
    for root in roots:
        try:
            if root.is_file():
                st = root.stat()
                n += 1
                newest = max(newest, st.st_mtime)
                size += st.st_size
            elif root.is_dir():
                for p in root.rglob("*"):
                    try:
                        st = p.stat()
                        if not (st.st_mode & 0o170000 == 0o040000):  # skip dirs
                            n += 1
                            newest = max(newest, st.st_mtime)
                            size += st.st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return (n, round(newest, 3), size)


class _LiveScanCache:
    """Per-tool incremental cache for the live dashboard. Holds the last
    (fingerprint, records, exchanges) per tool and only re-runs a tool's scanner
    when its store changed. One instance lives in the background scan thread, so
    it needs no locking."""

    def __init__(self):
        self._tool = {}   # tool_name -> (fingerprint, records, exchanges, speed)

    def scan(self, tool_filter, cutoff, exclude):
        records: list[dict] = []
        exchanges: list[dict] = []
        speed: list[dict] = []
        for tool_name, scan_fn, speed_fn, collect_fn, _path, _presence in _TOOLS:
            if tool_filter and tool_name != tool_filter:
                continue
            if exclude and tool_name in exclude:
                continue
            roots = _STORE_ROOTS.get(tool_name)
            fp = _store_fingerprint(roots) if roots else None
            cached = self._tool.get(tool_name)
            if cached is not None and fp is not None and cached[0] == fp:
                recs, exs, spd = cached[1], cached[2], cached[3]
            else:
                try:
                    if _supports_cutoff(scan_fn):
                        recs = scan_fn(cutoff=cutoff, cutoff_end=None)
                    else:
                        recs = scan_fn()
                except Exception:
                    recs = []
                try:
                    exs, _ = collect_fn(cutoff, tool_filter, None)
                except Exception:
                    exs = []
                # Per-turn tok/s samples (same source as --total's speed table):
                # exchange timestamps alone can't bound generation per harness.
                spd = []
                if speed_fn is not None:
                    try:
                        if _supports_cutoff(speed_fn):
                            spd = speed_fn(cutoff=cutoff, cutoff_end=None)
                        else:
                            spd = speed_fn()
                    except Exception:
                        spd = []
                self._tool[tool_name] = (fp, recs, exs, spd)
            records.extend(recs)
            exchanges.extend(exs)
            speed.extend(spd)
        return records, exchanges, speed


def _scan_live(cache, tool_filter, now, project_filter, session_filter):
    """One scan pass for the live dashboard, through the incremental `cache`:
    all tools, scoped to the live window and any --tool/--project/--session
    filter."""
    cutoff = _live_window_cutoff(now)
    records, exchanges, speed = cache.scan(tool_filter, cutoff, _LIVE_EXCLUDE)
    records = [r for r in records if r.get("ts") is not None and r["ts"] >= cutoff]
    exchanges = [e for e in exchanges if e.get("ts") is not None and e["ts"] >= cutoff]
    if project_filter:
        records = [r for r in records if project_matches(r.get("project"), project_filter)]
        exchanges = [e for e in exchanges if project_matches(e.get("project"), project_filter)]
    if session_filter:
        records = [r for r in records if session_matches(r.get("session_id"), session_filter)]
        exchanges = [e for e in exchanges if session_matches(e.get("session_id"), session_filter)]
    # Speed samples carry no project, so scope them to the sessions that survived
    # the record/exchange filters (handles --project and --session uniformly).
    speed = [s for s in speed if s.get("ts") is not None and s["ts"] >= cutoff]
    if project_filter or session_filter:
        live_sids = ({r.get("session_id") for r in records}
                     | {e.get("session_id") for e in exchanges})
        speed = [s for s in speed if s.get("session_id") in live_sids]
    return records, exchanges, speed


def watch(period_name: str | None, tool_filter: str | None, interval: float,
          by_session: bool = False, by_project: bool = False,
          project_filter: str | None = None, session_filter: str | None = None,
          once: bool = False):
    """Live dashboard: a read-only, auto-refreshing "mission control" built
    from the same local records/exchanges the static overview reads.

    Refreshes every `interval` seconds until Ctrl+C (or renders one frame and
    exits with `once=True`, which is also used when stdout isn't a TTY).
    Repaints with cursor-home + erase-to-EOL so the frame overwrites in place
    without flashing. `--period`/`--by-session`/`--by-project` don't apply here
    (the dashboard is inherently "now"-scoped); `--tool`/`--project`/`--session`
    still narrow what it shows.
    """
    import shutil
    import threading
    from tokstat._live import build_frame, LIVE_WINDOW_S
    from tokstat.cli import collect_context as collect_context_claude
    from tokstat.codex_cli import collect_context as collect_context_codex

    print(f"{tstamp()}{DIM}  Loading pricing from LiteLLM...{RESET}")
    load_pricing()

    scope_bits = []
    if tool_filter:
        scope_bits.append(f"tool {tool_filter}")
    if project_filter:
        scope_bits.append(f"project {project_filter}")
    if session_filter:
        scope_bits.append(f"session {session_filter}")
    scope_note = "scope: " + " · ".join(scope_bits) if scope_bits else ""

    cache = _LiveScanCache()

    def scan_once():
        """One data gather through the incremental cache. Returns
        (now, records, exchanges, context, scan_seconds, speed_records)."""
        t0 = time.monotonic()
        now = datetime.now(timezone.utc)
        records, exchanges, speed = _scan_live(cache, tool_filter, now,
                                               project_filter, session_filter)
        ctx_cutoff = now - timedelta(seconds=LIVE_WINDOW_S)
        context = {}
        for collector in (collect_context_claude, collect_context_codex):
            try:
                context.update(collector(cutoff=ctx_cutoff, session_filter=session_filter))
            except Exception:
                pass
        return now, records, exchanges, context, time.monotonic() - t0, speed

    def render(snap, scanning):
        size = shutil.get_terminal_size((120, 40))
        # Render one column short of the real width: a glyph in the terminal's
        # last column triggers auto-wrap, which shifts every following line and
        # visibly breaks the boxes. Leaving the last column empty avoids it.
        return build_frame(snap[1], snap[2], now=datetime.now(timezone.utc),
                           width=max(60, size.columns - 1), height=max(20, size.lines),
                           interval=interval, scope_note=scope_note,
                           context=snap[3], scanned_at=snap[0], scanning=scanning,
                           scan_s=snap[4], speed_records=snap[5])

    # Scanning all tools can take several seconds; doing it inline would leave a
    # blank screen while it runs. Instead a background thread refreshes the data
    # while the main loop paints every second — the clock stays live and a
    # "scanning…" marker shows when a refresh is in flight.
    empty = (None, [], [], {}, 0.0, [])
    if once:
        print(render(scan_once(), False))
        return

    state = {"snap": empty, "scanning": True}
    lock = threading.Lock()
    stop = threading.Event()

    def scan_loop():
        while not stop.is_set():
            with lock:
                state["scanning"] = True
            try:
                snap = scan_once()
                with lock:
                    state["snap"] = snap
            except Exception:
                pass
            with lock:
                state["scanning"] = False
            stop.wait(max(interval, 3.0))   # don't hammer the disk

    worker = threading.Thread(target=scan_loop, daemon=True)
    worker.start()

    sys.stdout.write("\033[?25l\033[2J")  # hide cursor, clear once
    sys.stdout.flush()
    try:
        while True:
            with lock:
                snap, scanning = state["snap"], state["scanning"]
            frame = render(snap, scanning)
            sys.stdout.write("\033[H")
            for line in frame.split("\n"):
                sys.stdout.write(line + "\033[K\n")
            sys.stdout.write("\033[J")
            sys.stdout.flush()
            time.sleep(min(interval, 1.0))   # repaint ~1s for a live clock
    except KeyboardInterrupt:
        print(f"\n  {DIM}Stopped.{RESET}\n")
    finally:
        stop.set()
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()


def show_context(period_name, tool_filter, project_filter, session_filter,
                 by_project=False):
    """`tokstat --context` — a per-turn context-usage explorer: one row per
    exchange (tokens spent, context added, prompt start), with the context
    impact BY TYPE and tool usage BY TYPE on a detail line, grouped by session
    (default) or project. Claude Code & Codex only (the harnesses that record
    per-exchange context composition)."""
    import shutil
    from tokstat._live import render_context_report

    print(f"{tstamp()}{DIM}  Loading pricing from LiteLLM...{RESET}")
    load_pricing()
    try:
        cutoff, cutoff_end, period_label = resolve_period(period_name)
    except ValueError as e:
        print(f"\n  {RED}{e}{RESET}\n")
        return

    # Only the two harnesses that attribute per-exchange context composition.
    exclude = {t[0] for t in _TOOLS} - {"Claude Code", "Codex"}
    try:
        exchanges, _ = _collect_all_exchanges(cutoff, tool_filter, cutoff_end,
                                              exclude=exclude)
    except Exception:
        exchanges = []
    exchanges = [e for e in exchanges if e.get("ts") is not None
                 and e["ts"] >= cutoff
                 and (cutoff_end is None or e["ts"] < cutoff_end)]
    if project_filter:
        exchanges = [e for e in exchanges
                     if project_matches(e.get("project"), project_filter)]
    if session_filter:
        exchanges = [e for e in exchanges
                     if session_matches(e.get("session_id"), session_filter)]

    width = max(80, shutil.get_terminal_size((120, 40)).columns - 1)
    print(render_context_report(exchanges, period_label,
                                by_project=by_project, width=width))


# ─── CLI ─────────────────────────────────────────────────────────────────────

_KNOWN_FLAGS = {
    "--help", "-h", "--version", "-V", "--prompts", "-p", "--anomalies",
    "--plan", "--activity", "--total", "--impact", "--by-session", "--by-project",
    "--tool-use", "--session", "--project", "--context",
    "--export", "--period", "--since", "--tool", "--watch", "-w", "--once",
}

_DEFAULT_WATCH_INTERVAL = 5.0


def _arg_value(args, flag, default=None):
    """Value following `flag` on the command line, or default."""
    if flag in args:
        i = args.index(flag)
        if i + 1 < len(args) and not args[i + 1].startswith("-"):
            return args[i + 1]
    return default


def _parse_watch_interval(args: list[str]) -> float | None:
    """Return refresh interval in seconds if --watch / -w is set, else None."""
    flag = None
    for f in ("--watch", "-w"):
        if f in args:
            flag = f
            break
    if flag is None:
        return None
    idx = args.index(flag)
    if idx + 1 < len(args):
        nxt = args[idx + 1]
        if not nxt.startswith("-"):
            try:
                val = float(nxt)
                if val < 1:
                    raise ValueError
                return val
            except ValueError:
                pass
    return _DEFAULT_WATCH_INTERVAL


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
    valid = ", ".join(sorted({n for n in _TOOL_ALIASES.values()}))
    raise ValueError(f"Unknown tool '{args[idx + 1]}'. Available: {valid}")


def show_help():
    print(f"""
{BOLD}tokstat{RESET} — Unified view across all supported AI coding assistants.

{BOLD}MODES{RESET}
  tokstat                                  Aggregated overview (period, project, model)
  tokstat --by-session                     Overview + a per-session table (all sessions)
  tokstat --by-project                     Overview + a project → sessions drill-down
  tokstat --prompts  [-p]                  Per-exchange detail across all tools
  tokstat --anomalies                      Technical anomaly detection
  tokstat --activity                       Activity calendar (GitHub-style, by day)
  tokstat --total                          Compact totals (tokens + cost + data span)
  tokstat --tool-use                       Timeline of tool calls (file/command + time)
  tokstat --context  [--by-project]        Context usage turn by turn: tokens, context
                                           added, prompt start — with context impact
                                           BY TYPE × tools BY TYPE per turn, grouped by
                                           session (or project). Claude Code & Codex.
  tokstat --impact [region]                Energy & CO₂ estimate (EcoLogits;
                                           region: world/eu/france/us/green)
  tokstat --plan                           Cost breakdown + optimization tips
  tokstat --export   [file.json]           Export all exchanges to JSON
  tokstat --watch    [-w] [SECONDS]        Live dashboard — active sessions, burn
                                           rate, breakdown, events, and the focused
                                           session's context fill + composition
                                           (default 5s, Ctrl+C; --once = one frame)
  tokstat --version  [-V]                  Show version
  tokstat --help     [-h]                  This help

{BOLD}FILTERS{RESET}
  --period <period>    all, hour, "5 hours", today, yesterday, "7 days",
                       "30 days", "1 month", "2 months", "3 months",
                       "6 months", year   (partial match works; default: today)
  --tool   <name>      claude, codex, cursor, kiro, copilot, copilot-cli, gemini,
                       antigravity, opencode, pi, qwen, claude.ai, chatgpt (default: all)
  --session <id>       scope any view to one session — full id or the short
                       8-char handle, e.g. 019f6a75 (Claude Code, Codex,
                       GitHub Copilot, Copilot CLI, pi, Qwen Code)
  --project <name>     scope any view to one project (substring on the repo
                       path, e.g. --project tokstat)

{BOLD}TOOLS COVERED{RESET}
  Claude Code  ~/.claude/projects/                          exact tokens
  Codex        ~/.codex/sessions/                           exact tokens
  Cursor       Cursor globalStorage/state.vscdb             exact / no data
  Kiro         Kiro .../workspace-sessions/                 activity only
  GH Copilot   VS Code Copilot Chat + native chat           activity only
  Copilot CLI  ~/.copilot/session-store.db                  exact tokens
  Gemini CLI   ~/.gemini/tmp/                               exact tokens
  Antigravity  ~/.gemini/antigravity-cli/                   exact tokens
  opencode     ~/.local/share/opencode/ (opencode.db)       exact tokens
  pi           ~/.pi/agent/sessions/                        exact tokens
  Qwen Code    ~/.qwen/projects/                             exact tokens
  Claude.ai    --import of official export (claude-web-token-usage)
  ChatGPT      --import of official export (chatgpt-web-token-usage)

{BOLD}SEE ALSO{RESET}
  claude-token-usage, codex-token-usage, cursor-token-usage,
  kiro-token-usage, gemini-token-usage, antigravity-token-usage,
  opencode-token-usage, pi-token-usage, qwen-token-usage,
  copilot-cli-token-usage, claude-web-token-usage,
  chatgpt-web-token-usage — single-tool variants.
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
        print(f"  Run {BOLD}tokstat --help{RESET} for usage.\n")
        sys.exit(1)

    period = _parse_period(args)
    try:
        tool = _parse_tool(args)
    except ValueError as e:
        print(f"\n  {RED}{e}{RESET}\n")
        sys.exit(1)

    by_session = "--by-session" in args
    by_project = "--by-project" in args
    project = _arg_value(args, "--project")
    session = _arg_value(args, "--session")

    watch_interval = _parse_watch_interval(args)
    if watch_interval is not None:
        if any(f in args for f in ("--prompts", "-p", "--anomalies", "--plan",
                                   "--export", "--context")):
            print(f"\n  {RED}--watch only applies to the default overview mode.{RESET}\n")
            sys.exit(1)
        watch(period, tool, watch_interval, by_session=by_session,
              by_project=by_project, project_filter=project, session_filter=session,
              once="--once" in args)
        return

    if "--context" in args:
        show_context(period, tool, project, session, by_project=by_project)
    elif "--prompts" in args or "-p" in args:
        show_prompts(_collect_all_exchanges, period, tool,
                     session_filter=_arg_value(args, "--session"),
                     project_filter=project)
    elif "--anomalies" in args:
        show_anomalies(_collect_all_exchanges, period, tool,
                       project_filter=project, session_filter=session)
    elif "--activity" in args:
        show_activity(_collect_all_exchanges, period, tool,
                      project_filter=project, session_filter=session)
    elif "--total" in args:
        show_total(_collect_all_exchanges, period, tool,
                   project_filter=project, session_filter=session)
    elif "--impact" in args:
        show_impact(_collect_all_exchanges, period, tool, _parse_region(args),
                    project_filter=project, session_filter=session)
    elif "--tool-use" in args:
        show_tool_use(_collect_all_exchanges, period, tool,
                      session_filter=_arg_value(args, "--session"),
                      project_filter=project)
    elif "--plan" in args:
        show_plan(_collect_all_exchanges, period, tool,
                  project_filter=project, session_filter=session)
    elif "--export" in args:
        idx = args.index("--export")
        out = "conversations.json"
        if idx + 1 < len(args) and not args[idx + 1].startswith("--"):
            out = args[idx + 1]
        export_conversations(_collect_all_exchanges, out, period, tool,
                             project_filter=project, session_filter=session)
    else:
        main(period, tool, by_session=by_session,
             by_project=by_project, project_filter=project, session_filter=session)

    print_update_notice(__version__)


if __name__ == "__main__":
    cli()
