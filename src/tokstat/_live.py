#!/usr/bin/env python3
"""
tokstat._live — the live dashboard rendered by `tokstat --watch`.

A read-only, auto-refreshing "mission control" built entirely from the records
and exchanges the scanners already produce. No new data source, nothing leaves
the machine: every number here comes from the same local files the static
overview reads.

The module is pure rendering + light aggregation. The caller (unified_cli.watch)
scans all tools once per tick and hands us `records`, `exchanges` and (Claude
Code only) a `context` composition map; we return one multi-line string — a full
terminal frame of bordered panels — which the caller paints with a cursor-home +
erase-to-EOL redraw.

SPDX-License-Identifier: MIT
Copyright (c) 2026 Olivier Bergeret
"""

from __future__ import annotations

import re as _re
from datetime import datetime, timedelta, timezone

from tokstat._core import (
    BOLD, DIM, RESET, CYAN, GREEN, YELLOW, RED, MAGENTA, BLUE, BYELLOW,
    TOOL_COLORS,
    fmt_tokens, fmt_cost, fmt_duration, short_session_id, _strip_ansi,
)

# ─── Tunable windows (seconds) ───────────────────────────────────────────────

LIVE_WINDOW_S   = 30 * 60   # a session is "live" if it moved in the last 30 min
WORKING_S       = 90        # "working": produced a message in the last 90 s
IDLE_S          = 10 * 60   # "idle": within 10 min, else "quiet"
SPARK_WINDOW_S  = 60 * 60   # burn sparkline spans the last 60 min
BURN_WINDOW_S   = 30 * 60   # $/h extrapolated from the last 30 min

_SPARK = " ▁▂▃▄▅▆▇█"
_BAR_FULL = "█"
_BAR_PARTS = " ▏▎▍▌▋▊▉"
_TRACK = "░"            # empty portion of a gauge/bar

# Box-drawing (rounded corners for a softer, modern look).
_TL, _TR, _BL, _BR, _H, _V = "╭", "╮", "╰", "╯", "─", "│"

# Short HAR codes, mirroring the compact labels a wall display uses.
_SHORT = {
    "Claude Code": "cc", "Codex": "cdx", "Cursor": "cur", "Kiro": "kiro",
    "GitHub Copilot": "cop", "Copilot CLI": "ccli", "Gemini CLI": "gem",
    "Antigravity": "agy", "opencode": "oc", "pi": "pi", "Qwen Code": "qwen",
    "Claude.ai": "web", "ChatGPT": "gpt",
}


# ─── Low-level string helpers ────────────────────────────────────────────────

def _vis(s: str) -> int:
    """Visible (printed) width of a string, ignoring ANSI SGR codes."""
    return len(_strip_ansi(s))


def _fit(plain: str, w: int, align: str = "left") -> str:
    """Pad/truncate *plain* (no ANSI) to exactly `w` visible cells."""
    if w <= 0:
        return ""
    if len(plain) > w:
        plain = (plain[:w - 1] + "…") if w > 1 else plain[:w]
    pad = w - len(plain)
    if align == "right":
        return " " * pad + plain
    if align == "center":
        left = pad // 2
        return " " * left + plain + " " * (pad - left)
    return plain + " " * pad


def _cell(colored: str, w: int, align: str = "left") -> str:
    """Fit an already-colored cell to exactly `w` cells. Pads when it fits,
    otherwise falls back to truncating the plain text (dropping color)."""
    if w <= 0:
        return ""
    if _vis(colored) <= w:
        pad = w - _vis(colored)
        return (" " * pad + colored) if align == "right" else (colored + " " * pad)
    return _fit(_strip_ansi(colored), w, align)


def _spark(values, width: int) -> str:
    """Unicode sparkline of `values` resampled to `width` buckets."""
    if width <= 0 or not values:
        return ""
    if len(values) != width:
        out = []
        n = len(values)
        for i in range(width):
            lo = i * n // width
            hi = max(lo + 1, (i + 1) * n // width)
            chunk = values[lo:hi]
            out.append(sum(chunk) / len(chunk) if chunk else 0.0)
        values = out
    peak = max(values)
    if peak <= 0:
        return _SPARK[0] * width
    chars = []
    for v in values:
        idx = int(round((v / peak) * (len(_SPARK) - 1)))
        chars.append(_SPARK[max(0, min(len(_SPARK) - 1, idx))])
    return "".join(chars)


def _gauge(frac: float, width: int, color: str) -> str:
    """A filled bar with a visible empty track: colored blocks + dim ░."""
    if width <= 0:
        return ""
    frac = max(0.0, min(1.0, frac))
    filled = frac * width
    full = int(filled)
    rem = filled - full
    bar = _BAR_FULL * full
    if full < width:
        part = int(round(rem * (len(_BAR_PARTS) - 1)))
        if part > 0:
            bar += _BAR_PARTS[part]
            full += 1
    track = _TRACK * (width - full)
    return f"{color}{bar}{RESET}{DIM}{track}{RESET}"


def _model_color(model: str) -> str:
    m = (model or "").lower()
    if "opus" in m:
        return YELLOW
    if "sonnet" in m:
        return CYAN
    if "haiku" in m:
        return GREEN
    if "fable" in m:
        return MAGENTA
    if "gemini" in m or "gpt" in m or "codex" in m:
        return BLUE
    return DIM


# ─── Box drawing ─────────────────────────────────────────────────────────────

def _box(title: str, note: str, body, width: int,
         accent: str = CYAN) -> list:
    """Wrap `body` lines in a rounded border of exactly `width` columns, with
    `title` (and optional `note`) embedded in the top edge."""
    inner = width - 4
    top = f"{DIM}{_TL}{_H}{RESET} {BOLD}{accent}{title}{RESET}"
    used = 3 + _vis(title)
    if note:
        n = _strip_ansi(note)
        room = inner - _vis(title) - 3
        if room > 2 and len(n) > room:
            n = n[:room - 1] + "…"
        if room > 2:
            top += f" {DIM}· {n}{RESET}"
            used += 3 + len(n)
    fill = max(0, width - used - 2)
    top += f" {DIM}{_H * fill}{_TR}{RESET}"
    out = [top]
    for line in body:
        out.append(f"{DIM}{_V}{RESET} {_cell(line, inner)} {DIM}{_V}{RESET}")
    out.append(f"{DIM}{_BL}{_H * (width - 2)}{_BR}{RESET}")
    return out


def _row(left, right, total: int, gap: int = 1) -> list:
    """Two boxed panels side by side. `left`/`right` are (title, note, body)."""
    lw = (total - gap) // 2
    rw = total - gap - lw
    (lt, ln, lb), (rt, rn, rb) = left, right
    h = max(len(lb), len(rb))
    lb = list(lb) + [""] * (h - len(lb))
    rb = list(rb) + [""] * (h - len(rb))
    lbox = _box(lt, ln, lb, lw)
    rbox = _box(rt, rn, rb, rw, accent=GREEN)
    return [l + " " * gap + r for l, r in zip(lbox, rbox)]


# ─── Activity + aggregation ──────────────────────────────────────────────────

def _session_activity(ex: dict) -> str:
    """One-line 'what is this session doing' from its latest exchange."""
    calls = ex.get("tool_calls") or []
    if calls:
        last = calls[-1]
        name = last.get("name", "?")
        tgt = " ".join(str(last.get("target") or "").split())
        mark = f"{RED}✗ {RESET}" if last.get("error") else ""
        if tgt:
            return f"{mark}{BOLD}{name}{RESET} {DIM}{tgt}{RESET}"
        return f"{mark}{BOLD}{name}{RESET}"
    tools = ex.get("tools_used") or {}
    if tools:
        summary = " ".join(f"{t}:{n}" if n > 1 else t
                           for t, n in sorted(tools.items(), key=lambda x: -x[1]))
        return f"{DIM}{summary}{RESET}"
    txt = " ".join(str(ex.get("user_text") or "").split())
    if txt:
        return f"{DIM}“{txt}”{RESET}"
    return f"{DIM}thinking{RESET}"


def _project_name(path) -> str:
    if not path or path == "unknown":
        return "unknown"
    p = str(path).rstrip("/")
    return p.rsplit("/", 1)[-1] or p


def _state(age_s: float):
    """(glyph, label, color) for a session whose last message is `age_s` old."""
    if age_s <= WORKING_S:
        return "●", "working", GREEN
    if age_s <= IDLE_S:
        return "○", "idle", YELLOW
    return "·", "quiet", DIM


def _aggregate(records, exchanges, now, speed_records=None):
    """Collapse records+exchanges into the per-session / per-model / per-project
    structures the panels need. Everything is scoped to `now`'s windows.
    `speed_records` (the same per-turn tok/s samples --total uses) drive the
    generation-speed figures — they bound generation correctly per harness,
    which exchange timestamps alone can't (Codex logs its assistant text only at
    the end of a turn, so an exchange-derived span collapses to ~0)."""
    live_cut  = now - timedelta(seconds=LIVE_WINDOW_S)
    burn_cut  = now - timedelta(seconds=BURN_WINDOW_S)
    spark_cut = now - timedelta(seconds=SPARK_WINDOW_S)
    midnight  = now.astimezone().replace(hour=0, minute=0, second=0,
                                         microsecond=0).astimezone(timezone.utc)

    sess = {}
    today_cost = 0.0
    burn_by_model = {}
    burn_by_tool = {}
    burn_total = 0.0
    spark_buckets = [0.0] * 60

    for r in records:
        ts = r.get("ts")
        if ts is None:
            continue
        cost = r.get("cost", 0.0) or 0.0
        if ts >= midnight:
            today_cost += cost
        if ts >= spark_cut:
            b = int((now - ts).total_seconds() // 60)
            if 0 <= b < 60:
                spark_buckets[59 - b] += cost
        if ts >= burn_cut:
            burn_total += cost
            burn_by_model[r.get("model") or "?"] = \
                burn_by_model.get(r.get("model") or "?", 0.0) + cost
            burn_by_tool[r.get("tool") or "?"] = \
                burn_by_tool.get(r.get("tool") or "?", 0.0) + cost
        if ts < live_cut:
            continue
        sid = r.get("session_id") or "?"
        d = sess.get(sid)
        if d is None:
            d = sess[sid] = {
                "sid": sid, "tool": r.get("tool"), "project": r.get("project"),
                "model": r.get("model"), "last_ts": ts, "first_ts": ts,
                "cost": 0.0, "burn": 0.0, "ctx": 0, "activity": None,
                "act_ts": None,
            }
        d["cost"] += cost
        if ts >= burn_cut:
            d["burn"] += cost
        if ts > d["last_ts"]:
            d["last_ts"] = ts
            d["model"] = r.get("model") or d["model"]
        if ts < d["first_ts"]:
            d["first_ts"] = ts

    for ex in exchanges:
        ts = ex.get("ts")
        if ts is None or ts < live_cut:
            continue
        sid = ex.get("session_id") or "?"
        d = sess.get(sid)
        if d is None:
            d = sess[sid] = {
                "sid": sid, "tool": ex.get("tool"),
                "project": ex.get("project"), "model": ex.get("model"),
                "last_ts": ts, "first_ts": ts, "cost": 0.0, "burn": 0.0,
                "ctx": 0, "activity": None, "act_ts": None,
            }
        if d["act_ts"] is None or ts >= d["act_ts"]:
            d["act_ts"] = ts
            d["activity"] = _session_activity(ex)
            d["ctx"] = ex.get("context_peak") or d["ctx"]
            if ex.get("model"):
                d["model"] = ex["model"]
        if ts > d["last_ts"]:
            d["last_ts"] = ts
        if ts < d["first_ts"]:
            d["first_ts"] = ts

    # Token-weighted generation speed (tok/s) over the burn window, per harness
    # and per model, from the per-turn speed samples --total already computes.
    speed_acc = {}    # tool  -> [out_tokens, seconds]
    speed_macc = {}   # model -> [out_tokens, seconds]
    for sr in (speed_records or []):
        ts = sr.get("ts")
        if ts is None or ts < burn_cut:
            continue
        dur = sr.get("duration") or 0.0
        out = sr.get("tokens") or 0
        if dur <= 0 or out <= 0:
            continue
        a = speed_acc.setdefault(sr.get("tool") or "?", [0, 0.0])
        a[0] += out
        a[1] += dur
        m = speed_macc.setdefault(sr.get("model") or "?", [0, 0.0])
        m[0] += out
        m[1] += dur

    return {
        "sessions": sorted(sess.values(), key=lambda s: s["last_ts"], reverse=True),
        "today_cost": today_cost,
        "burn_rate": burn_total * (3600.0 / BURN_WINDOW_S),
        "burn_by_model": burn_by_model,
        "burn_by_tool": burn_by_tool,
        "speed_by_tool": {k: v[0] / v[1] for k, v in speed_acc.items() if v[1] > 0},
        "speed_by_model": {k: v[0] / v[1] for k, v in speed_macc.items() if v[1] > 0},
        "spark": spark_buckets,
    }


# ─── Panels (each returns (title, note, body_lines)) ─────────────────────────

def _ctx_cell(sid, fallback_tokens, context, w):
    """Context column: a micro fill-gauge + % when we know the window, else the
    raw peak token count. `context` is cli.collect_context's map."""
    info = context.get(sid) if context else None
    if info and info.get("window"):
        pct = info["total"] / info["window"]
        c = _ctx_color(pct)
        return _cell(f"{_gauge(pct, 4, c)} {c}{pct * 100:>3.0f}%{RESET}", w, "right")
    if info and info.get("total"):
        return f"{DIM}{_fit(fmt_tokens(info['total']), w, 'right')}{RESET}"
    return f"{DIM}{_fit(fmt_tokens(fallback_tokens) if fallback_tokens else '-', w, 'right')}{RESET}"


def _sessions_panel(sessions, now, W, max_rows, context=None):
    n_work = sum(1 for s in sessions
                 if (now - s["last_ts"]).total_seconds() <= WORKING_S)
    note = f"last 30 min · {len(sessions)} live · {n_work} working · {len(sessions) - n_work} idle"
    if not sessions:
        return ("LIVE SESSIONS", note,
                [f"{DIM}No active sessions in the last 30 min.{RESET}"])

    show_ctx = W >= 86
    show_rate = W >= 72
    w_har, w_sess, w_model, w_state, w_cost = 4, 20, 13, 7, 7
    w_ctx, w_rate = 9, 7
    opt = (w_ctx if show_ctx else 0) + (w_rate if show_rate else 0)
    n_cols = 5 + (1 if show_ctx else 0) + (1 if show_rate else 0) + 1
    w_act = max(12, W - (w_har + w_sess + w_model + w_state + w_cost + opt) - (n_cols - 1))

    def line(cells):
        return " ".join(cells)

    head = [_fit("HAR", w_har), _fit("SESSION · PROJECT", w_sess),
            _fit("MODEL", w_model), _fit("STATE", w_state), _fit("ACTIVITY", w_act)]
    if show_ctx:
        head.append(_fit("CONTEXT", w_ctx, "right"))
    if show_rate:
        head.append(_fit("$/H", w_rate, "right"))
    head.append(_fit("COST", w_cost, "right"))
    body = [f"{DIM}{line(head)}{RESET}"]

    for s in sessions[:max_rows]:
        age = (now - s["last_ts"]).total_seconds()
        glyph, label, scolor = _state(age)
        tcolor = TOOL_COLORS.get(s["tool"], "")
        har = f"{tcolor}{glyph}{RESET} {_SHORT.get(s['tool'], '?')}"
        sess_txt = f"{_project_name(s['project'])} · {short_session_id(s['sid'])}"
        mcolor = _model_color(s["model"])
        cells = [
            _cell(har, w_har),
            _fit(sess_txt, w_sess),
            f"{mcolor}{_fit(s['model'] or '?', w_model)}{RESET}",
            f"{scolor}{_fit(label, w_state)}{RESET}",
            _cell(s["activity"] or f"{DIM}idle{RESET}", w_act),
        ]
        if show_ctx:
            cells.append(_ctx_cell(s["sid"], s["ctx"], context, w_ctx))
        if show_rate:
            rate = f"${s['burn'] * (3600.0 / BURN_WINDOW_S):.2f}" if s["burn"] else "-"
            cells.append(_fit(rate, w_rate, "right"))
        cost = f"{BOLD}{fmt_cost(s['cost'])}{RESET}" if s["cost"] else f"{DIM}-{RESET}"
        cells.append(_cell(cost, w_cost, "right"))
        body.append(line(cells))

    if len(sessions) > max_rows:
        body.append(f"{DIM}… +{len(sessions) - max_rows} more{RESET}")
    return ("LIVE SESSIONS", note, body)


def _burn_panel(agg, W):
    rate = agg["burn_rate"]
    body = [f"{BOLD}{YELLOW}${rate:,.2f}{RESET}{DIM}/h{RESET}   "
            f"{DIM}today{RESET} {BOLD}{fmt_cost(agg['today_cost'])}{RESET}"]
    sw = min(W, 44)
    body.append(f"{GREEN}{_spark(agg['spark'], sw)}{RESET}")
    body.append(f"{DIM}-60 min{' ' * max(0, sw - 10)}now{RESET}")
    for model, cost in sorted(agg["burn_by_model"].items(), key=lambda x: -x[1])[:4]:
        if cost <= 0:
            continue
        r = cost * (3600.0 / BURN_WINDOW_S)
        body.append(f"{_model_color(model)}{_fit(model, W - 12)}{RESET} "
                    f"{_fit(f'${r:,.2f}/h', 11, 'right')}")
    return ("BURN", "$ per hour · last 60 min", body)


def _fmt_tps(tps) -> str:
    """'1.2K/s' token-generation speed, or '' when unknown."""
    if not tps:
        return ""
    return f"{fmt_tokens(int(round(tps)))}/s"


def _breakdown_panel(sessions, W, speed_by_model=None):
    speed_by_model = speed_by_model or {}
    proj, model = {}, {}
    for s in sessions:
        proj[_project_name(s["project"])] = proj.get(_project_name(s["project"]), 0.0) + s["cost"]
        model[s["model"] or "?"] = model.get(s["model"] or "?", 0.0) + s["cost"]
    # A tok/s column rides next to the model cost when the panel is wide enough.
    sp_w = 10 if (speed_by_model and W >= 50) else 0
    bw = min(12, max(6, W - 26 - sp_w))
    name_w = min(18, max(8, W - bw - 12 - sp_w))
    body = [f"{DIM}PROJECT{RESET}"]
    ptotal = sum(proj.values()) or 1.0
    for name, cost in sorted(proj.items(), key=lambda x: -x[1])[:3]:
        line = (f"{_fit(name, name_w)} {_gauge(cost / ptotal, bw, GREEN)} "
                f"{_fit(fmt_cost(cost), 9, 'right')}")
        if sp_w:                       # projects have no single speed → blank
            line += f" {_fit('', sp_w - 1, 'right')}"
        body.append(line)
    body.append(f"{DIM}MODEL{RESET}  {DIM}cost · tok/s{RESET}" if sp_w
                else f"{DIM}MODEL{RESET}")
    mtotal = sum(model.values()) or 1.0
    for name, cost in sorted(model.items(), key=lambda x: -x[1])[:3]:
        c = _model_color(name)
        line = (f"{c}{_fit(name, name_w)}{RESET} {_gauge(cost / mtotal, bw, c)} "
                f"{_fit(fmt_cost(cost), 9, 'right')}")
        if sp_w:
            sp = _fmt_tps(speed_by_model.get(name))
            cell = (f"{CYAN}{_fit(sp, sp_w - 1, 'right')}{RESET}" if sp
                    else f"{DIM}{_fit('-', sp_w - 1, 'right')}{RESET}")
            line += f" {cell}"
        body.append(line)
    return ("BREAKDOWN", "live · last 30 min", body)


def _provider_panel(agg, W):
    """Speed + burn per provider (harness) at instant t: one row each for the
    live harnesses, showing token-generation speed and extrapolated $/h."""
    burn = agg.get("burn_by_tool", {})
    spd = agg.get("speed_by_tool", {})
    names = set(burn) | set(spd)
    if not names:
        return ("PROVIDERS", "speed & burn · now",
                [f"{DIM}No provider activity in the last 30 min.{RESET}"])
    ordered = sorted(names, key=lambda n: (-(burn.get(n, 0.0)), -(spd.get(n) or 0.0)))
    name_w = min(16, max(8, W - 26))
    body = [f"{DIM}{_fit('PROVIDER', name_w)}  {_fit('SPEED', 11, 'right')}  "
            f"{_fit('$/H', 9, 'right')}{RESET}"]
    for n in ordered[:6]:
        c = TOOL_COLORS.get(n, "")
        sp = _fmt_tps(spd.get(n))
        sp_cell = (f"{CYAN}{_fit(sp, 11, 'right')}{RESET}" if sp
                   else f"{DIM}{_fit('-', 11, 'right')}{RESET}")
        r = burn.get(n, 0.0) * (3600.0 / BURN_WINDOW_S)
        rate_cell = (f"{YELLOW}{_fit(f'${r:,.2f}', 9, 'right')}{RESET}" if r
                     else f"{DIM}{_fit('-', 9, 'right')}{RESET}")
        body.append(f"{c}{_fit(n, name_w)}{RESET}  {sp_cell}  {rate_cell}")
    return ("PROVIDERS", "speed & burn · now", body)


def _ctx_color(pct: float) -> str:
    if pct >= 0.85:
        return RED
    if pct >= 0.60:
        return YELLOW
    return GREEN


def _calls_line(calls, indent=""):
    """'calls Bash ×43 · Edit ×18 · Read ×5' from a [(name, count)] list."""
    if not calls:
        return ""
    total = sum(c for _, c in calls)
    top = " · ".join(f"{n} {DIM}×{RESET}{c}" for n, c in calls[:6])
    return f"{indent}{DIM}calls{RESET} ({total}) {top}"


def _trend_line(trend, W, indent=""):
    """'trend ▁▂▃▅▇  +45K over 23 turns' — how the window filled over turns."""
    if not trend or len(trend) < 2:
        return ""
    spark = _spark(trend, min(28, max(8, W - 26)))
    delta = trend[-1] - trend[0]
    sign = "+" if delta >= 0 else "−"
    return (f"{indent}{DIM}trend{RESET} {CYAN}{spark}{RESET} "
            f"{DIM}{sign}{fmt_tokens(abs(delta))} over {len(trend)} turns{RESET}")


def _one_context_panel(info, W):
    """A single active session's context: fill gauge + (Claude) composition.
    Returns (title, note, body) to be drawn as its own box."""
    proj = _project_name(info.get("project"))
    model = info.get("model") or "?"
    note = f"{proj} · {model}"
    if info.get("compactions"):
        note += f" · {info['compactions']} compaction(s)"

    total = info.get("total", 0)
    win = info.get("window", 0)
    pct = (total / win) if win else 0.0
    c = _ctx_color(pct)
    gw = min(26, max(10, W - 28))
    win_txt = fmt_tokens(win) if win else "?"
    pct_txt = f"{pct * 100:.0f}%" if win else "—"
    body = [f"{BOLD}{fmt_tokens(total)}{RESET}{DIM}/{win_txt}{RESET}  "
            f"{_gauge(pct, gw, c)}  {c}{BOLD}{pct_txt}{RESET}"]

    if info.get("tools"):
        over = info.get("system", 0) + info.get("tools", 0)
        line = (f"{DIM}overhead{RESET} ~{fmt_tokens(over)}   "
                f"{DIM}system{RESET} ~{fmt_tokens(info.get('system', 0))} · "
                f"{DIM}tools{RESET} ~{fmt_tokens(info.get('tools', 0))}")
        top = " · ".join(f"{n} {fmt_tokens(t)}" for n, t in info.get("tools_top", []))
        if top and _vis(line) + len(top) + 3 <= W:
            line += f"  {DIM}({top}){RESET}"
        body.append(line)
    dyn = info.get("dynamic") or []
    if dyn:
        body.append(f"{DIM}biggest{RESET} " +
                    " · ".join(f"{lbl} ~{fmt_tokens(tk)}" for lbl, tk in dyn))
    cl = _calls_line(info.get("calls"))
    if cl:
        body.append(cl)
    tl = _trend_line(info.get("trend"), W)
    if tl:
        body.append(tl)
    if info.get("tools") or dyn:
        body.append(f"{DIM}~ estimated · gauge & total exact{RESET}")
    elif info.get("detail"):
        body.append(f"{DIM}{info['detail']} · gauge & total exact{RESET}")

    tool = _SHORT.get(info.get("tool"), "?")
    title = f"CONTEXT · {tool} {short_session_id(info.get('session_id', '?'))}"
    return (title, note, body)


def _events_panel(exchanges, now, W, max_rows):
    live_cut = now - timedelta(seconds=LIVE_WINDOW_S)
    recent = [e for e in exchanges if e.get("ts") and e["ts"] >= live_cut]
    recent.sort(key=lambda e: e["ts"], reverse=True)
    if not recent:
        return ("EVENTS", "recent activity",
                [f"{DIM}Nothing in the last 30 min.{RESET}"])
    body = []
    for e in recent[:max_rows]:
        t = e["ts"].astimezone().strftime("%H:%M:%S")
        tcolor = TOOL_COLORS.get(e.get("tool"), "")
        prefix = (f"{DIM}{t}{RESET}  {tcolor}{_fit(_SHORT.get(e.get('tool'), '?'), 4)}{RESET} "
                  f"{_fit(_project_name(e.get('project')), 12)}  ")
        body.append(prefix + _cell(_session_activity(e), max(8, W - _vis(prefix))))
    return ("EVENTS", "recent activity", body)


def _tbl(headers, rows, aligns=None, details=None):
    """Overview-style padded table → list of lines (bold header, dim rule,
    indented per-row detail lines). Mirrors _core.print_table's look but
    returns strings so render_context_report can compose sections."""
    if not rows:
        return []
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], _vis(cell))
    if aligns is None:
        aligns = ["left"] * len(headers)

    def pad(txt, w, a):
        p = w - _vis(txt)
        return (" " * p + txt) if a in (">", "right") else (txt + " " * p)

    out = ["  " + BOLD + "  ".join(pad(h, widths[i], aligns[i])
                                   for i, h in enumerate(headers)) + RESET,
           "  " + DIM + "  ".join("─" * w for w in widths) + RESET]
    for idx, row in enumerate(rows):
        out.append("  " + "  ".join(pad(row[i], widths[i], aligns[i])
                                    for i in range(len(headers))))
        if details and idx < len(details):
            for d in details[idx]:
                out.append("       " + d)
    return out


def _turn_tokens(ex) -> int:
    """Fresh tokens the turn added — input + output, excluding cache. (Cache
    reads dwarf everything in Claude Code and aren't what you 'spent' thinking
    here; they live in the overview / --total.)"""
    t = ex.get("tokens") or {}
    return t.get("input", 0) + t.get("output", 0)


def _ctx_added_color(added: int) -> str:
    """Color a turn's context growth by how much it bloated the window —
    the big jumps are the ones worth noticing."""
    if added >= 100_000:
        return RED
    if added >= 30_000:
        return YELLOW
    if added > 0:
        return GREEN
    return DIM


def _greedy(toks, maxw) -> str:
    """Join (plain-width, colored) tokens into ≤ maxw visible cells, dropping
    WHOLE trailing tokens and ending in '…' rather than cutting mid-item (which
    would lose color). `toks` is ordered by priority — most important first."""
    full = sum(len(p) for p, _ in toks)
    out, vis, truncated = "", 0, False
    for p, colored in toks:
        cap = maxw if full <= maxw else maxw - 2   # room for a trailing ' …'
        if vis + len(p) > cap:
            truncated = True
            break
        out += colored
        vis += len(p)
    out = out.rstrip()
    if truncated:
        out += f" {DIM}…{RESET}"
    return out


def _fit_sections(sections, budget) -> str:
    """'messages 4.2K · tool output 2.2K · …' — context impact by type, fitted
    to `budget` cells by dropping whole trailing sections with a '…'."""
    if not sections:
        return ""
    toks = []
    for j, (lbl, tk) in enumerate(sorted(sections, key=lambda x: -x[1])):
        if j:
            toks.append((" · ", f" {DIM}·{RESET} "))
        s = f"{lbl} {fmt_tokens(tk)}"
        toks.append((s, s))
    return _greedy(toks, budget)


def _fit_tools(tools_used, budget) -> str:
    """'Edit×18 Bash×11 Read×9 …' — tool calls by type, fitted to `budget`."""
    if not tools_used:
        return ""
    toks = []
    for j, (n, c) in enumerate(sorted(dict(tools_used).items(),
                                      key=lambda x: -x[1])):
        if j:
            toks.append(("  ", "  "))
        toks.append((f"{n}×{c}", f"{n}{DIM}×{RESET}{c}"))
    return _greedy(toks, budget)


def _one_line(text: str) -> str:
    """Collapse a prompt to a single clean line for the Prompt column, with any
    embedded image blob/path reduced to a bare '[image]' (never leak a path)."""
    if not text:
        return "—"
    s = _re.sub(r"\[Image[^\]]*\]", "[image]", str(text))
    return " ".join(s.split())


def render_context_report(exchanges, period_label, by_project=False,
                          width=120) -> str:
    """`tokstat --context` — a per-turn context-usage explorer.

    ONE line per exchange (turn), as clean aligned columns:
        # | Time | Tokens (input+output) | Ctx added | context impact BY TYPE
        (files / tool output / thinking / messages / images) | tool usage BY TYPE
        | prompt start
    The three variable columns (context-by-type, tools, prompt) share the line's
    leftover width by budget; each is fitted to its budget — the first two drop
    whole trailing items with a '…', the prompt is cut char-wise. The session tag
    prefixes the prompt under --by-project. Turns group by session (default) or
    project, newest group first, oldest turn first within a group.

    Tokens are EXACT; the context-by-type sizes are token estimates (chars≈/4)."""
    out = [f"\n{BOLD} Context usage — turn by turn{RESET}"
           f"{DIM} — {period_label}{RESET}\n"]

    timed = [e for e in exchanges if e.get("ts") is not None]
    if not timed:
        out.append(f"  {DIM}No exchanges with context data in this period "
                   f"(Claude Code & Codex only).{RESET}\n")
        return "\n".join(out)

    # Harnesses scanned, with each one's session count over the period.
    sess_by_tool: dict = {}
    for e in timed:
        sess_by_tool.setdefault(e.get("tool"), set()).add(e.get("session_id"))
    parts = []
    for tool in sorted(sess_by_tool, key=lambda t: (-len(sess_by_tool[t]), t)):
        n = len(sess_by_tool[tool])
        c = TOOL_COLORS.get(tool, "")
        parts.append(f"{c}{tool}{RESET} {BOLD}{n}{RESET}"
                     f"{DIM} session{'s' if n != 1 else ''}{RESET}")
    out.append(f"  {DIM}Scanned{RESET}  " + f"  {DIM}·{RESET}  ".join(parts))
    out.append("")

    groups: dict = {}
    for e in timed:
        key = ((e.get("project") or "unknown") if by_project
               else (e.get("session_id") or "?"))
        groups.setdefault(key, []).append(e)

    ordered = sorted(groups.items(),
                     key=lambda kv: max(x["ts"] for x in kv[1]), reverse=True)

    for key, exs in ordered:
        exs.sort(key=lambda x: x["ts"])
        sample = exs[-1]
        tok_sum = sum(_turn_tokens(e) for e in exs)
        ctx_sum = sum(e.get("context_added") or 0 for e in exs)
        cost_sum = sum(e.get("cost") or 0.0 for e in exs)

        if by_project:
            n_sess = len({e.get("session_id") for e in exs})
            head = (f"{BOLD}{_project_name(key)}{RESET} "
                    f"{DIM}· {n_sess} session(s){RESET}")
        else:
            tcolor = TOOL_COLORS.get(sample.get("tool"), "")
            head = (f"{tcolor}{_SHORT.get(sample.get('tool'), '?')}{RESET} "
                    f"{short_session_id(key)} {DIM}·{RESET} "
                    f"{_project_name(sample.get('project'))} {DIM}·{RESET} "
                    f"{_model_color(sample.get('model'))}"
                    f"{sample.get('model') or '?'}{RESET}")
        summ = (f"{DIM}Σ{RESET} {fmt_tokens(tok_sum)} tok {DIM}·{RESET} "
                f"{_ctx_added_color(ctx_sum)}+{fmt_tokens(ctx_sum)}{RESET} ctx "
                f"{DIM}·{RESET} {fmt_cost(cost_sum)} {DIM}·{RESET} {len(exs)} turns")
        out.append(f" {head}")
        out.append(f"   {summ}")

        # First pass: build the fixed cells, so the merged right-hand column can
        # take exactly the width that's left and the whole turn fits on ONE line.
        # Every turn is shown — no cap (exhaustive by design).
        built = []
        for i, e in enumerate(exs, 1):
            added = e.get("context_added") or 0
            ctx_cell = (f"{_ctx_added_color(added)}+{fmt_tokens(added)}{RESET}"
                        if added > 0 else f"{DIM}·{RESET}")
            if by_project:
                tag = (f"{_SHORT.get(e.get('tool'), '?')}:"
                       f"{short_session_id(e.get('session_id', '?'))}")
                prefix_c, prefix_w = f"{DIM}{tag}{RESET} ", len(tag) + 1
            else:
                prefix_c, prefix_w = "", 0
            built.append({
                "idx": str(i),
                "time": e["ts"].astimezone().strftime("%H:%M"),
                "tok": fmt_tokens(_turn_tokens(e)),
                "ctx": ctx_cell,
                "prefix_c": prefix_c, "prefix_w": prefix_w,
                "plain": _one_line(e.get("user_text", "")),
                "e": e,
            })
        w_idx = max(len("#"), max(len(b["idx"]) for b in built))
        w_tok = max(len("Tokens"), max(_vis(b["tok"]) for b in built))
        w_ctx = max(len("Ctx"), max(_vis(b["ctx"]) for b in built))
        # Three variable columns (context-by-type, tools, prompt) share what's
        # left of the line after the fixed ones: 2 indent + 6 two-space gaps
        # between 7 columns + #/Time(5)/Tokens/Ctx. Each is then fitted to its
        # budget so the whole row stays on ONE line with aligned columns.
        avail = max(36, width - 2 - 12 - (w_idx + 5 + w_tok + w_ctx))
        ctx_b = max(14, avail * 2 // 5)
        tools_b = max(8, avail // 5)
        prompt_b = max(12, avail - ctx_b - tools_b)

        rows = []
        for b in built:
            e = b["e"]
            pw = prompt_b - b["prefix_w"]
            plain = b["plain"]
            plain = plain if len(plain) <= pw else plain[:max(1, pw - 1)] + "…"
            rows.append([
                b["idx"], b["time"], b["tok"], b["ctx"],
                _fit_sections(e.get("context_sections"), ctx_b),
                _fit_tools(e.get("tools_used"), tools_b),
                b["prefix_c"] + plain,
            ])

        out += _tbl(["#", "Time", "Tokens", "Ctx", "context by type",
                     "tools", "prompt"], rows,
                    ["right", "left", "right", "right", "left", "left", "left"])
        out.append("")

    out.append(f"  {DIM}Tokens = input+output, exact · context-by-type sizes "
               f"estimated (chars≈/4).{RESET}\n")
    return "\n".join(out)


def _fmt_scan(s) -> str:
    """Colored scan duration: green <1s, yellow <5s, red beyond."""
    if not s:
        return ""
    txt = f"{int(s * 1000)}ms" if s < 1 else f"{s:.1f}s"
    c = GREEN if s < 1 else (YELLOW if s < 5 else RED)
    return f"{c}{txt}{RESET}"


# ─── Frame ───────────────────────────────────────────────────────────────────

def build_frame(records, exchanges, *, now=None, width=120, height=40,
                interval=5.0, scope_note="", context=None,
                scanned_at=None, scanning=False, scan_s=None,
                speed_records=None) -> str:
    """Build one full dashboard frame as a multi-line string of bordered panels.

    `context` (optional) is the {session_id: info} map from cli.collect_context,
    used to render the CONTEXT panel for the most-active session that has it.
    `speed_records` (optional) are the per-turn tok/s samples feeding the speed
    figures in the BREAKDOWN and PROVIDERS panels."""
    if now is None:
        now = datetime.now(timezone.utc)
    context = context or {}
    agg = _aggregate(records, exchanges, now, speed_records)
    sessions = agg["sessions"]
    # Context entries for every live session that exposes its window, in the
    # same (most-active-first) order as the sessions table.
    ctx_entries = [context[s["sid"]] for s in sessions if s["sid"] in context]

    n_work = sum(1 for s in sessions
                 if (now - s["last_ts"]).total_seconds() <= WORKING_S)
    n_idle = len(sessions) - n_work
    clock = now.astimezone().strftime("%H:%M:%S")

    out = []
    left = f"{BOLD}{CYAN}tokstat{RESET} {CYAN}live{RESET}  {DIM}{clock}{RESET}"
    if width >= 100:
        right = (f"{DIM}today{RESET} {BOLD}{fmt_cost(agg['today_cost'])}{RESET}    "
                 f"{DIM}burn{RESET} {BOLD}{YELLOW}${agg['burn_rate']:,.2f}/h{RESET}    "
                 f"{GREEN}●{n_work}{RESET}{DIM} working{RESET}  "
                 f"{YELLOW}○{n_idle}{RESET}{DIM} idle{RESET}")
    else:
        right = (f"{DIM}today{RESET} {BOLD}{fmt_cost(agg['today_cost'])}{RESET}  "
                 f"{BOLD}{YELLOW}${agg['burn_rate']:,.2f}/h{RESET}  "
                 f"{GREEN}●{n_work}{RESET} {YELLOW}○{n_idle}{RESET}")
    gap = max(1, width - 1 - _vis(left) - _vis(right))
    header = " " + left + " " * gap + right
    if _vis(header) > width:
        header = _fit(_strip_ansi(header), width)
    out.append(header)
    if scope_note:
        out.append(f" {DIM}{scope_note}{RESET}")
    out.append("")

    # Build one context box per active session (capped), so we can reserve the
    # exact vertical room they need before sizing the sessions table.
    MAX_CTX_BOXES = 4
    ctx_panels = [_one_context_panel(info, width - 4)
                  for info in ctx_entries[:MAX_CTX_BOXES]]
    ctx_height = sum(len(b) + 2 for _, _, b in ctx_panels)

    # The per-provider speed/burn panel sits below burn+breakdown; reserve its
    # exact height too so the sessions table doesn't crowd it.
    spd_by_model = agg.get("speed_by_model")
    pt, pn, pb = _provider_panel(agg, width - 4)
    prov_height = len(pb) + 2

    # Reserve vertical room for the lower panels so sessions don't crowd them.
    reserve = 11 + ctx_height + prov_height
    sess_rows = max(2, min(len(sessions), height - reserve))
    st, sn, sb = _sessions_panel(sessions, now, width - 4, sess_rows, context)
    out += _box(st, sn, sb, width)

    if width >= 92:
        out += _row(_burn_panel(agg, (width - 1) // 2 - 4),
                    _breakdown_panel(sessions, width - (width - 1) // 2 - 4,
                                     spd_by_model),
                    width)
    else:
        bt, bn, bb = _burn_panel(agg, width - 4)
        out += _box(bt, bn, bb, width, accent=YELLOW)
        dt, dn, db = _breakdown_panel(sessions, width - 4, spd_by_model)
        out += _box(dt, dn, db, width, accent=GREEN)

    out += _box(pt, pn, pb, width, accent=BLUE)

    for (ct, cn, cb), info in zip(ctx_panels, ctx_entries):
        pct = (info.get("total", 0) / info["window"]) if info.get("window") else 0
        out += _box(ct, cn, cb, width, accent=_ctx_color(pct))

    remaining = height - len(out) - 3
    if remaining >= 3:
        et, en, eb = _events_panel(exchanges, now, width - 4, remaining - 2)
        out += _box(et, en, eb, width, accent=MAGENTA)

    if scanned_at is None:
        status = f"{YELLOW}scanning all tools…{RESET}"
    else:
        age = int((now - scanned_at).total_seconds())
        when = scanned_at.astimezone().strftime("%H:%M:%S")
        took = f" {DIM}·{RESET} {DIM}scan{RESET} {_fmt_scan(scan_s)}" if scan_s else ""
        scan_mark = f"  {GREEN}● scanning…{RESET}" if scanning else ""
        status = (f"{DIM}last refresh{RESET} {when} {DIM}({age}s ago){RESET}"
                  f"{took}{scan_mark}")
    out.append(f" {status}  {DIM}· every {interval:g}s · Ctrl+C to stop{RESET}")
    return "\n".join(out)
