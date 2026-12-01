"""
tokstat._core — Shared utilities for all token-usage CLI tools.

SPDX-License-Identifier: MIT
Copyright (c) 2026 Olivier Bergeret
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ─── Timing instrumentation (opt-in: TOKSTAT_TIMING=1) ────────────────────
# Elapsed-time markers on the progress lines, so a slow startup (network
# fetch, data scan) can be attributed to a specific step. Disabled by
# default so normal output is untouched.
_PROCESS_T0 = time.monotonic()
_TIMING_ENABLED = os.environ.get("TOKSTAT_TIMING", "").strip().lower() in (
    "1", "true", "yes", "on",
)


def timing_enabled() -> bool:
    """True when TOKSTAT_TIMING asks for elapsed-time markers."""
    return _TIMING_ENABLED


def tstamp() -> str:
    """Elapsed-since-process-start prefix, e.g. '[+  12.34s] ', or '' when
    timing is disabled."""
    if not _TIMING_ENABLED:
        return ""
    return f"[+{time.monotonic() - _PROCESS_T0:7.2f}s] "


def tstamp_scan(label: str, started: float, n: int) -> None:
    """Emit a dimmed per-step timing line (only when timing is enabled)."""
    if not _TIMING_ENABLED:
        return
    print(f"{DIM}    · {label}: {n} record(s) in "
          f"{time.monotonic() - started:.2f}s{RESET}")


# ─── Pricing (loaded dynamically from LiteLLM) ────────────────────────────
LITELLM_PRICING_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/"
    "model_prices_and_context_window.json"
)
LITELLM_CACHE_PATH = Path.home() / ".cache" / "token-usage" / "litellm_prices.json"
LITELLM_CACHE_MAX_AGE = timedelta(hours=24)

PRICING: dict[str, dict] = {}


def load_pricing():
    global PRICING
    load_ollama_pricing()        # Ollama Cloud rates, independent of LiteLLM
    t0 = time.monotonic()
    raw = None
    source = "none"
    if LITELLM_CACHE_PATH.exists():
        age = datetime.now() - datetime.fromtimestamp(LITELLM_CACHE_PATH.stat().st_mtime)
        if age < LITELLM_CACHE_MAX_AGE:
            try:
                raw = json.loads(LITELLM_CACHE_PATH.read_text())
                source = "cache"
            except (json.JSONDecodeError, OSError):
                pass
    if raw is None:
        try:
            req = urllib.request.Request(LITELLM_PRICING_URL, headers={"User-Agent": "tokstat/1.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = json.loads(resp.read().decode())
            LITELLM_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            LITELLM_CACHE_PATH.write_text(json.dumps(raw))
            source = "network"
        except Exception:
            source = "network (failed)"
    if raw is None and LITELLM_CACHE_PATH.exists():
        try:
            raw = json.loads(LITELLM_CACHE_PATH.read_text())
            source = "stale cache"
        except (json.JSONDecodeError, OSError):
            pass
    if timing_enabled():
        print(f"{DIM}    · pricing: {source} in "
              f"{time.monotonic() - t0:.2f}s{RESET}")
    if raw is None:
        print(f"  {DIM}Warning: could not load LiteLLM pricing data, costs will show as $0{RESET}")
        return
    for key, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        inp = entry.get("input_cost_per_token")
        out = entry.get("output_cost_per_token")
        if inp is None and out is None:
            continue
        # Keep the model's max input window too, so the live dashboard can show
        # how full a session's context is (max_input_tokens, falling back to the
        # combined max_tokens when a model only lists the latter).
        ctx_win = entry.get("max_input_tokens") or entry.get("max_tokens")
        try:
            ctx_win = int(ctx_win) if ctx_win else 0
        except (TypeError, ValueError):
            ctx_win = 0            # catalog placeholder rows carry text here
        PRICING[key.lower()] = {
            "input":       float(inp or 0),
            "output":      float(out or 0),
            "cache_read":  float(entry.get("cache_read_input_token_cost") or 0),
            "cache_write": float(entry.get("cache_creation_input_token_cost") or 0),
            "context_window": ctx_win,
        }


# ─── ANSI colors ──────────────────────────────────────────────────────────
BOLD    = "\033[1m"
DIM     = "\033[2m"
RESET   = "\033[0m"
CYAN    = "\033[36m"
GREEN   = "\033[32m"
YELLOW  = "\033[33m"
RED     = "\033[31m"
MAGENTA = "\033[35m"
WHITE   = "\033[97m"
BLUE    = "\033[34m"
BRED    = "\033[91m"
BYELLOW = "\033[93m"

# Populated by each tool module: {"Claude Code": CYAN, "Codex": GREEN, ...}
TOOL_COLORS: dict[str, str] = {}


# ─── Data structures ──────────────────────────────────────────────────────

def empty_bucket():
    return {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "cost": 0.0,
            "prompts": 0, "turns": 0, "api_calls": 0}


def add_bucket(a, b):
    return {k: a[k] + b[k] for k in a}


# ─── Pricing helpers ──────────────────────────────────────────────────────

ZERO_PRICE = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0,
              "context_window": 0}


# Provider identification by model string — used by show_plan to recommend
# the right subscription per provider rather than aggregating across all
# vendors. Keep the keyword lists narrow to avoid false positives (e.g.
# "claude-via-openrouter" should still be Anthropic).
_PROVIDER_HINTS = (
    ("Anthropic", ("claude",)),
    ("OpenAI",    ("gpt", "o1-", "o3-", "o4-", "chatgpt", "davinci", "codex")),
    ("Google",    ("gemini", "gemma")),
    ("Local",     ("llama", "qwen", "mistral", "ministral", "glm", "kimi",
                   "minimax", "nemotron", "grok", "ollama", "deepseek")),
)


def _model_provider(model_name: str) -> str:
    """Return the upstream provider for a given model string.

    Used to scope plan recommendations: spend on Anthropic models drives
    the Anthropic plan reco, spend on OpenAI models the ChatGPT one, etc.
    Returns "Other" when nothing matches.
    """
    if not model_name:
        return "Other"
    n = model_name.lower()
    for provider, keywords in _PROVIDER_HINTS:
        if any(k in n for k in keywords):
            return provider
    return "Other"


# ─── Ollama Cloud on-demand pricing (versioned JSON, refreshed like LiteLLM) ─
# Ollama Cloud bills cloud models per token (pay-as-you-go), separately from
# LiteLLM's catalog. These rates aren't in LiteLLM, so tokstat keeps them in a
# JSON price list versioned in the repo (src/tokstat/data/ollama_cloud_prices.json)
# and refreshes it from GitHub the same way it refreshes LiteLLM pricing: cache
# (24 h) → network → stale cache → the copy shipped with the package. Regenerate
# the file from the live page with scripts/refresh_ollama_pricing.py.
#
# A model is Ollama Cloud when its string carries a ":cloud" / "-cloud" marker
# (e.g. "deepseek-v4.1-flash:cloud"); some models list a cheaper off-peak rate.
# Cache reads bill at the cached-input rate; cache creation (cache_write) has no
# published discount, so it bills at the full input rate.
OLLAMA_PRICING_URL = (
    "https://raw.githubusercontent.com/thiga-co/tokstat/main/"
    "src/tokstat/data/ollama_cloud_prices.json"
)
OLLAMA_BUNDLED_PATH = Path(__file__).resolve().parent / "data" / "ollama_cloud_prices.json"
OLLAMA_CACHE_PATH = Path.home() / ".cache" / "token-usage" / "ollama_prices.json"
OLLAMA_CACHE_MAX_AGE = timedelta(hours=24)

# base model name -> {"peak": [in, cached, out], "offpeak": [...] or None}
# in USD per *million* tokens (a price may be None when the list omits it).
OLLAMA_PRICING: dict[str, dict] = {}

# Weekday UTC hours [start, end) that count as peak; outside this window (and
# all weekend) is off-peak. Overridden by the price list's "offpeak_utc_hours".
OLLAMA_OFFPEAK_HOURS = (12, 18)

# Models that also ship as free, locally-runnable open weights: only charge
# them Ollama-Cloud rates when the string carries an explicit cloud marker,
# otherwise a free local run would be mis-priced. (A classification, not a
# price.) Overridden by the price list's "local_also".
OLLAMA_CLOUD_LOCAL_ALSO = {"gpt-oss:20b", "gpt-oss:120b", "gemma4"}


def _apply_ollama_pricing(doc: dict) -> int:
    """Load a parsed price-list document into the module globals. Returns the
    number of models loaded (0 if the document has no usable models)."""
    global OLLAMA_PRICING, OLLAMA_OFFPEAK_HOURS, OLLAMA_CLOUD_LOCAL_ALSO
    if not isinstance(doc, dict):
        return 0
    models = doc.get("models")
    if not isinstance(models, dict) or not models:
        return 0
    OLLAMA_PRICING = models
    hours = doc.get("offpeak_utc_hours")
    if isinstance(hours, (list, tuple)) and len(hours) == 2:
        OLLAMA_OFFPEAK_HOURS = (int(hours[0]), int(hours[1]))
    also = doc.get("local_also")
    if isinstance(also, list):
        OLLAMA_CLOUD_LOCAL_ALSO = {str(x).lower() for x in also}
    return len(models)


def load_ollama_pricing():
    """Populate Ollama Cloud pricing: cache → network → stale cache → bundled."""
    if OLLAMA_PRICING:            # already loaded this process
        return
    t0 = time.monotonic()
    doc = None
    source = "none"
    if OLLAMA_CACHE_PATH.exists():
        age = datetime.now() - datetime.fromtimestamp(OLLAMA_CACHE_PATH.stat().st_mtime)
        if age < OLLAMA_CACHE_MAX_AGE:
            try:
                doc = json.loads(OLLAMA_CACHE_PATH.read_text())
                source = "cache"
            except (json.JSONDecodeError, OSError):
                doc = None
    if doc is None:
        try:
            req = urllib.request.Request(OLLAMA_PRICING_URL,
                                         headers={"User-Agent": "tokstat/1.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                doc = json.loads(resp.read().decode("utf-8", "replace"))
            OLLAMA_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            OLLAMA_CACHE_PATH.write_text(json.dumps(doc))
            source = "network"
        except Exception:
            doc = None
            source = "network (failed)"
    if doc is None and OLLAMA_CACHE_PATH.exists():
        try:
            doc = json.loads(OLLAMA_CACHE_PATH.read_text())
            source = "stale cache"
        except (json.JSONDecodeError, OSError):
            doc = None
    if doc is None:                # last resort: the copy shipped in the wheel
        try:
            doc = json.loads(OLLAMA_BUNDLED_PATH.read_text())
            source = "bundled"
        except (json.JSONDecodeError, OSError):
            doc = None
    n = _apply_ollama_pricing(doc) if doc else 0
    if timing_enabled():
        print(f"{DIM}    · ollama pricing: {source}, {n} models in "
              f"{time.monotonic() - t0:.2f}s{RESET}")


def _is_offpeak(ts) -> bool:
    """Ollama off-peak: weekends, or weekdays outside the peak UTC window."""
    if not isinstance(ts, datetime):
        return False
    u = ts.astimezone(timezone.utc) if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    if u.weekday() >= 5:            # Saturday / Sunday
        return True
    start, end = OLLAMA_OFFPEAK_HOURS
    return not (start <= u.hour < end)


def _ollama_rates(base: str, ts) -> dict | None:
    row = OLLAMA_PRICING.get(base)
    if not row:
        return None
    rates = row["peak"]
    if _is_offpeak(ts) and row.get("offpeak"):
        rates = row["offpeak"]
    inp, cached, out = (rates + [None, None, None])[:3]
    inp = inp or 0.0
    out = out or 0.0
    cached = cached if cached is not None else inp   # no cached rate → full input
    return {
        "input":       inp / 1e6,
        "output":      out / 1e6,
        "cache_read":  cached / 1e6,
        "cache_write": inp / 1e6,
    }


def parse_ollama_pricing_page(html: str) -> dict:
    """Parse ollama.com/pricing's table into {model: {peak, offpeak}} (USD per
    million tokens). Used only by scripts/refresh_ollama_pricing.py to
    regenerate the versioned price list — not on the runtime path. Returns {}
    when the markup can't be understood, so a layout change is caught in review
    rather than shipping bad numbers.

    The table has four columns — Model, Input, Cached input, Output — and an
    off-peak tier is a separate row named "<model> (Off-Peak)".
    """
    from html.parser import HTMLParser

    class _T(HTMLParser):
        def __init__(self):
            super().__init__()
            self.rows, self._row, self._cell, self._in_cell = [], None, None, False

        def handle_starttag(self, tag, attrs):
            if tag == "tr":
                self._row = []
            elif tag == "td" and self._row is not None:
                self._cell, self._in_cell = [], True

        def handle_data(self, data):
            if self._in_cell:
                self._cell.append(data)

        def handle_endtag(self, tag):
            if tag == "td" and self._row is not None:
                self._row.append("".join(self._cell).strip())
                self._in_cell = False
            elif tag == "tr" and self._row is not None:
                if self._row:
                    self.rows.append(self._row)
                self._row = None

    def _num(cell):
        cell = (cell or "").replace("$", "").replace(",", "").strip()
        try:
            return float(cell)
        except ValueError:
            return None

    p = _T()
    p.feed(html)
    out = {}
    for row in p.rows:
        if len(row) < 4:
            continue
        name = row[0].strip().lower()
        offpeak = name.endswith("(off-peak)")
        if offpeak:
            name = name[: -len("(off-peak)")].strip()
        prices = [_num(row[1]), _num(row[2]), _num(row[3])]
        if all(v is None for v in prices):
            continue
        slot = out.setdefault(name, {"peak": None, "offpeak": None})
        slot["offpeak" if offpeak else "peak"] = prices
    return {k: v for k, v in out.items() if v.get("peak")}


def match_model(model_name: str, ts=None) -> dict:
    if not model_name:
        return ZERO_PRICE
    name = model_name.lower().split("[")[0].strip()
    if name.startswith("ollama/"):
        name = name[len("ollama/"):]

    # Strip Ollama cloud / free markers to recover the base model key.
    base = name
    marker = False
    for suf in (":cloud", "-cloud"):
        if base.endswith(suf):
            base, marker = base[: -len(suf)], True
            break
    free = False
    for suf in (":free", "-free"):
        if base.endswith(suf):
            base, free = base[: -len(suf)], True
            break

    # Explicit free tier of a known Ollama model → no charge.
    if free and base in OLLAMA_PRICING:
        return ZERO_PRICE

    ol = _ollama_rates(base, ts)
    is_ollama = ol is not None and (marker or base not in OLLAMA_CLOUD_LOCAL_ALSO)

    # A ":cloud" marker is authoritative: bill at Ollama Cloud rates even if
    # the base name also appears in LiteLLM.
    if marker and is_ollama:
        return ol

    if PRICING:
        if base in PRICING:
            return PRICING[base]
        for prefix in ["", "openai/", "anthropic/", "gemini/", "vertex_ai/",
                       "deepseek/", "together_ai/", "fireworks_ai/"]:
            candidate = prefix + base
            if candidate in PRICING:
                return PRICING[candidate]
        for key, val in PRICING.items():
            if key.endswith("/" + base) or key == base:
                return val
        best_key = None
        best_len = 0
        for key in PRICING:
            if len(key) < 5:
                continue
            bare_key = key.split("/")[-1] if "/" in key else key
            if bare_key in base and len(bare_key) > best_len:
                best_key = key
                best_len = len(bare_key)
            elif base in bare_key and len(base) > best_len:
                best_key = key
                best_len = len(base)
        if best_key:
            return PRICING[best_key]

    # LiteLLM had no price: fall back to Ollama Cloud for a cloud-only model
    # (e.g. "deepseek-v4.1-flash" recorded without the :cloud marker).
    if is_ollama:
        return ol
    return ZERO_PRICE


def compute_cost(tokens: dict, model: str, ts=None) -> float:
    p = match_model(model, ts)
    cost = 0.0
    cost += tokens.get("input", 0) * p["input"]
    cost += tokens.get("output", 0) * p["output"]
    cost += tokens.get("cache_read", 0) * p["cache_read"]
    cost += tokens.get("cache_write", 0) * p["cache_write"]
    return cost


# Common context-window sizes, used as a fallback when LiteLLM has no entry for
# a model (e.g. a brand-new or renamed one) so the fill gauge still has a scale.
_CTX_FALLBACKS = [
    ("claude", 200_000), ("gpt-5", 400_000), ("gpt-4.1", 1_000_000),
    ("gpt-4o", 128_000), ("gpt", 128_000), ("o1", 200_000), ("o3", 200_000),
    ("gemini", 1_000_000), ("qwen", 256_000), ("grok", 256_000),
    ("deepseek", 128_000), ("llama", 128_000),
]


def context_window(model: str, ts=None) -> int:
    """The model's max input window in tokens (0 if unknown). Drives the live
    dashboard's context-fill gauge. Prefers the LiteLLM catalog, then a small
    table of well-known sizes keyed by name substring."""
    win = match_model(model, ts).get("context_window", 0)
    if win:
        return win
    m = (model or "").lower()
    for needle, size in _CTX_FALLBACKS:
        if needle in m:
            return size
    return 0


# ─── Period helpers ───────────────────────────────────────────────────────

def period_boundaries() -> dict:
    now = datetime.now(timezone.utc)
    today_midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return {
        "Last hour":     (now - timedelta(hours=1),           None),
        "Last 5 hours":  (now - timedelta(hours=5),           None),
        "Last 24 hours": (now - timedelta(hours=24),          None),
        "Today":         (today_midnight,                     None),
        "Yesterday":     (today_midnight - timedelta(days=1), today_midnight),
        "Last 7 days":   (now - timedelta(days=7),            None),
        "Last 30 days":  (now - timedelta(days=30),           None),
        "Last 1 month":  (now - timedelta(days=30),           None),
        "Last 2 months": (now - timedelta(days=60),           None),
        "Last 3 months": (now - timedelta(days=90),           None),
        "Last 6 months": (now - timedelta(days=180),          None),
        "Last year":     (now - timedelta(days=365),          None),
        "Forever":       (datetime.min.replace(tzinfo=timezone.utc), None),
    }


def resolve_period(period_name: str | None, default: str = "today") -> tuple[datetime, datetime | None, str]:
    if period_name is None and default == "all":
        return datetime.min.replace(tzinfo=timezone.utc), None, "All time"
    boundaries = period_boundaries()
    name = period_name or default
    if name.lower() in ("all", "tout"):
        return datetime.min.replace(tzinfo=timezone.utc), None, "All time"
    if name.lower() in ("24h", "24 h", "24hours", "24 hours", "24", "1 day", "1d"):
        return boundaries["Last 24 hours"][0], boundaries["Last 24 hours"][1], "Last 24 hours"
    for bname, (start, end) in boundaries.items():
        if name.lower() in bname.lower():
            return start, end, bname
    valid = ", ".join(list(boundaries.keys()) + ["all"])
    raise ValueError(f"Unknown period '{name}'. Available: {valid}")


def classify_periods(ts: datetime, boundaries: dict) -> list[str]:
    result = []
    for name, bounds in boundaries.items():
        if isinstance(bounds, tuple):
            start, end = bounds
        else:
            start, end = bounds, None
        if ts >= start and (end is None or ts < end):
            result.append(name)
    return result


# ─── Project normalization ─────────────────────────────────────────────────

import re
import subprocess
from pathlib import Path as _Path

_worktree_cache: dict = {}
_all_known_paths: set = set()

_WORKTREE_PATH_RE = re.compile(r"^(.+)/[0-9a-f]{4,8}/([^/]+)$")


def normalize_project(path: str) -> str:
    if not path or path == "unknown":
        return "unknown"
    if path in _worktree_cache:
        return _worktree_cache[path]

    if _Path(path).exists():
        try:
            result = subprocess.run(
                ["git", "-C", path, "worktree", "list", "--porcelain"],
                capture_output=True, text=True, timeout=5,
            )
            if result.returncode == 0:
                for line in result.stdout.splitlines():
                    if line.startswith("worktree "):
                        main = line[len("worktree "):]
                        _worktree_cache[path] = main
                        return main
        except Exception:
            pass

    m = _WORKTREE_PATH_RE.match(path)
    if m:
        name = m.group(2)
        for known in _all_known_paths:
            if known != path and not _WORKTREE_PATH_RE.match(known):
                if _Path(known).name == name or known.endswith("/" + name):
                    _worktree_cache[path] = known
                    return known
        synthetic = str(_Path.home() / "Code" / name)
        _worktree_cache[path] = synthetic
        return synthetic

    # Collapse any deeper subdirectory whose ancestor is itself a known
    # project. Catches patterns like
    #   ~/Code/benchmark/results/20260423_212607/sonnet-4-6
    # being attributed to ~/Code/benchmark when claude is launched from
    # an output subdirectory.
    p_obj = _Path(path)
    best_ancestor: str | None = None
    for ancestor in p_obj.parents:
        a_str = str(ancestor)
        if a_str in _all_known_paths and a_str != path:
            # Prefer the deepest matching ancestor.
            if best_ancestor is None or len(a_str) > len(best_ancestor):
                best_ancestor = a_str
    if best_ancestor:
        _worktree_cache[path] = best_ancestor
        return best_ancestor

    _worktree_cache[path] = path
    return path


def _warm_worktree_cache(project_paths):
    _all_known_paths.update(project_paths)
    for p in sorted(project_paths, key=lambda x: bool(_WORKTREE_PATH_RE.match(x))):
        normalize_project(p)


# ─── Formatting helpers ───────────────────────────────────────────────────

def fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def fmt_cost(c: float) -> str:
    if c >= 1.0:
        return f"${c:.2f}"
    if c >= 0.01:
        return f"${c:.3f}"
    if c > 0:
        return f"${c:.4f}"
    return "$0.00"


def cost_or_no_token_cell(bucket) -> str:
    """Cost-column text for a row/bucket with no cost.

    A zero cost means one of two very different things, and conflating them is
    what makes activity-only tools look broken:

    - the row records real activity but **no local token counts** — GitHub
      Copilot Chat, Kiro, recent Cursor (flat-rate; tokens never hit disk).
      Its sessions ARE captured (prompts/turns > 0); only tokens/cost are
      unavailable. Saying "no data" next to "8 prompts" reads as "tokstat sees
      nothing of my Copilot" — the exact complaint. Say "no tokens" instead.
    - the row is genuinely empty (no prompts, no turns, no tokens) → "⚠ no data".

    `bucket` is any dict carrying token counts and (optionally) prompts/turns/
    api_calls; it covers both the period/project buckets and the per-tool
    summary buckets.
    """
    cost = bucket.get("cost", 0.0) or 0.0
    toks = (bucket.get("input", 0) or 0) + (bucket.get("output", 0) or 0) \
        + (bucket.get("cache_read", 0) or 0) + (bucket.get("cache_write", 0) or 0)
    # some summary buckets carry a pre-summed scalar "tokens"
    if not toks:
        t = bucket.get("tokens", 0)
        toks = t if isinstance(t, (int, float)) else 0
    if toks or cost:
        return fmt_cost(cost)
    has_activity = (bucket.get("prompts", 0) or bucket.get("turns", 0)
                    or bucket.get("api_calls", 0))
    return f"{DIM}no tokens{RESET}" if has_activity else f"{BYELLOW}⚠ no data{RESET}"


def fmt_duration(seconds) -> str:
    """Compact wall-clock duration: 42s · 3m · 1h12m."""
    if not seconds or seconds < 0:
        return "-"
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m" if s < 10 else f"{m}m{s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


def fmt_latency(seconds) -> str:
    """Short latency with sub-second resolution, for TTFT: 350ms · 1.2s · 8.4s.
    Above a minute it falls back to the compact duration format."""
    if seconds is None or seconds < 0:
        return "-"
    if seconds < 1:
        return f"{int(round(seconds * 1000))}ms"
    if seconds < 60:
        return f"{seconds:.1f}s"
    return fmt_duration(seconds)


def _strip_ansi(text: str) -> str:
    return re.sub(r'\033\[[0-9;]*m', '', text)


def _term_width(default: int = 120) -> int:
    """Visible terminal width, for sizing detail lines to the display. Falls
    back to `default` when there's no tty (pipe, redirect, CI)."""
    try:
        w = shutil.get_terminal_size((default, 24)).columns
        return w if w and w > 40 else default
    except (OSError, ValueError):
        return default


def short_session_id(sid) -> str:
    """A recognizable 8-char handle for a session id. Claude/Cursor ids ARE
    UUIDs; Codex rollouts embed one after an ISO timestamp — pull the UUID's
    leading block so the handle is distinguishing, not "rollout-"."""
    s = str(sid)
    m = re.search(r"[0-9a-f]{8}-[0-9a-f]{4}", s, re.IGNORECASE)
    if m:
        return m.group(0)[:8]
    s = s.rsplit("-", 1)[-1] if "-" in s else s
    return s[-8:] if len(s) > 8 else s


def session_matches(session_id, value: str) -> bool:
    """Does a session id match a user-supplied filter? Accepts the full id, any
    substring of it, or a prefix of the short handle (what --by-session shows)."""
    if not session_id or not value:
        return False
    s = str(session_id).lower()
    v = value.lower()
    return v in s or short_session_id(session_id).lower().startswith(v)


def project_matches(project, value: str) -> bool:
    """Does a record/exchange project match a --project filter? Case-insensitive
    substring, tested against both the raw cwd and its normalized repo root, so
    `--project tokstat` matches `/Users/me/Code/tokstat` and its sub-dirs."""
    if not value:
        return True
    if not project:
        return False
    v = value.lower()
    p = str(project).lower()
    return v in p or v in normalize_project(str(project)).lower()


def _filter_exchanges(exchanges: list[dict], project_filter: str | None = None,
                      session_filter: str | None = None) -> list[dict]:
    """Apply the --project and/or --session filters to a list of exchanges."""
    if project_filter:
        exchanges = [e for e in exchanges
                     if project_matches(e.get("project"), project_filter)]
    if session_filter:
        exchanges = [e for e in exchanges
                     if session_matches(e.get("session_id"), session_filter)]
    return exchanges


def calc_table_width(headers: list[str], rows: list[list[str]]) -> int:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(_strip_ansi(cell)))
    return 2 + sum(widths) + 2 * (len(widths) - 1)


def print_table(headers: list[str], rows: list[list[str]], col_aligns: list[str] | None = None,
                row_details: list[list[str]] | None = None) -> int:
    """Render a padded table. `row_details`, if given, is one list of extra
    lines per row — each printed on its own indented continuation line under
    that row (empty lists are skipped), e.g. a prompt's full text then its
    tool calls one per line. Callers format each line (incl. any marker)."""
    if not rows:
        return 0
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(_strip_ansi(cell)))
    if col_aligns is None:
        col_aligns = ["<"] * len(headers)

    def pad(text, width, align):
        padding = width - len(_strip_ansi(text))
        if align == ">":
            return " " * padding + text
        return text + " " * padding

    table_width = 2 + sum(widths) + 2 * (len(widths) - 1)
    header_line = "  ".join(pad(h, widths[i], col_aligns[i]) for i, h in enumerate(headers))
    print(f"  {BOLD}{header_line}{RESET}")
    sep = "  ".join("─" * w for w in widths)
    print(f"  {DIM}{sep}{RESET}")
    for idx, row in enumerate(rows):
        line = "  ".join(pad(row[i], widths[i], col_aligns[i]) for i in range(len(headers)))
        print(f"  {line}")
        if row_details and idx < len(row_details):
            for detail in row_details[idx]:
                print(f"       {detail}")
    return table_width


def shorten_path(path: str | None, max_len: int = 40) -> str:
    if not path:
        return "unknown"
    home = str(Path.home())
    if path.startswith(home):
        path = "~" + path[len(home):]
    if len(path) <= max_len:
        return path
    return "..." + path[-(max_len - 3):]


# ─── Severity helpers ─────────────────────────────────────────────────────

_SEVERITY_COLORS = {"high": BRED, "medium": BYELLOW, "low": DIM}
_SEVERITY_ORDER  = {"high": 0, "medium": 1, "low": 2}


# ─── Shared display: overview tables ─────────────────────────────────────

def compute_overview_state(records: list[dict], exchanges: list[dict],
                           cutoff: datetime, cutoff_end: datetime | None,
                           period_label: str) -> dict:
    """Return a per-row stable signature of the overview, for diffing across
    watch refreshes. Keys mirror those used in `show_overview_tables`:
        ("period",  period_name, tool_name) → (tokens_in, tokens_out, cost, prompts, turns, api)
        ("project", normalized_proj, tool_name) → same tuple
        ("model",   model_name) → same tuple
    """
    boundaries = period_boundaries()
    if period_label == "All time":
        pass  # use full boundaries
    else:
        boundaries = {period_label: (cutoff, cutoff_end)}

    state: dict = {}

    def _bump(key, *, inp=0, out=0, cost=0.0, prompts=0, turns=0, api=0):
        cur = state.get(key, (0, 0, 0.0, 0, 0, 0))
        state[key] = (cur[0] + inp, cur[1] + out, cur[2] + cost,
                      cur[3] + prompts, cur[4] + turns, cur[5] + api)

    for rec in records:
        for period in classify_periods(rec["ts"], boundaries):
            _bump(("period", period, rec["tool"]),
                  inp=rec["input"], out=rec["output"], cost=rec["cost"], api=1)
        _bump(("project", normalize_project(rec["project"]), rec["tool"]),
              inp=rec["input"], out=rec["output"], cost=rec["cost"], api=1)
        _bump(("model", rec["model"]),
              inp=rec["input"], out=rec["output"], cost=rec["cost"], api=1)

    for ex in exchanges:
        ts = ex.get("ts")
        if ts is None:
            continue
        nturns = ex.get("num_turns", 0) or 0
        for period in classify_periods(ts, boundaries):
            _bump(("period", period, ex["tool"]), prompts=1, turns=nturns)
        _bump(("project", normalize_project(ex.get("project") or "unknown"), ex["tool"]),
              prompts=1, turns=nturns)
        m = ex.get("model") or ""
        if m:
            _bump(("model", m), prompts=1, turns=nturns)

    return state


def show_overview_tables(all_records: list[dict], speed_records: list[dict],
                         cutoff: datetime, cutoff_end: datetime | None,
                         period_label: str, tool_filter: str | None = None,
                         all_exchanges: list[dict] | None = None,
                         changed_keys: set | None = None,
                         by_session: bool = False, session_limit: int = 0,
                         project_filter: str | None = None, by_project: bool = False,
                         session_filter: str | None = None):
    """Print period, project, model, and speed tables from a list of records.

    If `all_exchanges` is provided, three extra activity columns are added to
    each table — Prompts (user inputs), Turns (assistant turns within each
    exchange), and API (raw API calls). Otherwise these columns are omitted.

    If `changed_keys` is provided (a set produced by `compute_overview_state`
    diffed across two refreshes), rows whose compound key is in the set get a
    ◆ marker in their leftmost data column. Used by `tokstat --watch`.

    `project_filter` narrows every table to one project (substring on the repo
    path); `session_filter` to one session (id or short handle). `by_project`
    adds a project → sessions drill-down.
    """
    if project_filter:
        all_records = [r for r in all_records
                       if project_matches(r.get("project"), project_filter)]
        speed_records = [s for s in speed_records
                         if project_matches(s.get("project"), project_filter)]
        if all_exchanges is not None:
            all_exchanges = [e for e in all_exchanges
                             if project_matches(e.get("project"), project_filter)]
    if session_filter:
        all_records = [r for r in all_records
                       if session_matches(r.get("session_id"), session_filter)]
        speed_records = [s for s in speed_records
                         if session_matches(s.get("session_id"), session_filter)]
        if all_exchanges is not None:
            all_exchanges = [e for e in all_exchanges
                             if session_matches(e.get("session_id"), session_filter)]
    show_activity = all_exchanges is not None
    exchanges = all_exchanges or []
    watching = changed_keys is not None
    marked_keys = changed_keys or set()

    def _mark(key) -> str:
        if not watching:
            return ""
        return f"{BYELLOW}◆{RESET} " if key in marked_keys else "  "

    # ─── 1. Consumption by period ──────────────────────────────────────
    boundaries = period_boundaries()
    if period_label == "All time":
        period_order = ["Last hour", "Last 5 hours", "Today", "Yesterday",
                        "Last 7 days", "Last 30 days", "Last 2 months",
                        "Last 3 months", "Last 6 months", "Last year", "Forever"]
    else:
        period_order = [period_label]
        boundaries = {period_label: (cutoff, cutoff_end)}

    tool_period = defaultdict(lambda: defaultdict(empty_bucket))
    period_totals = defaultdict(empty_bucket)

    for rec in all_records:
        for period in classify_periods(rec["ts"], boundaries):
            b = tool_period[rec["tool"]][period]
            b["input"]       += rec["input"]
            b["output"]      += rec["output"]
            b["cache_read"]  += rec["cache_read"]
            b["cache_write"] += rec["cache_write"]
            b["cost"]        += rec["cost"]
            b["api_calls"]   += 1
            t = period_totals[period]
            t["input"]       += rec["input"]
            t["output"]      += rec["output"]
            t["cache_read"]  += rec["cache_read"]
            t["cache_write"] += rec["cache_write"]
            t["cost"]        += rec["cost"]
            t["api_calls"]   += 1

    for ex in exchanges:
        ts = ex.get("ts")
        if ts is None:
            continue
        nturns = ex.get("num_turns", 0) or 0
        for period in classify_periods(ts, boundaries):
            b = tool_period[ex["tool"]][period]
            b["prompts"] += 1
            b["turns"]   += nturns
            t = period_totals[period]
            t["prompts"] += 1
            t["turns"]   += nturns

    active_tools = sorted(set(r["tool"] for r in all_records))
    if show_activity:
        headers = ["Period", "Tool", "Prompts", "Turns", "API",
                   "Input", "Output", "Cache R", "Cache W", "Cost"]
        aligns  = ["<",      "<",    ">",       ">",     ">",
                   ">",     ">",      ">",       ">",       ">"]
    else:
        headers = ["Period", "Tool", "Input", "Output", "Cache R", "Cache W", "Cost"]
        aligns  = ["<",      "<",    ">",     ">",      ">",       ">",       ">"]
    rows = []
    blank_cols = len(headers)

    def _row(label, tool_disp, b, *, bold=False):
        def F(s):
            return f"{BOLD}{s}{RESET}" if bold else s
        # Activity-only tools (Copilot Chat, Kiro, recent Cursor) record no
        # local tokens: show "no tokens" next to their real prompts/turns, not
        # an alarming "no data" that reads as "nothing was captured".
        cost_cell = cost_or_no_token_cell(b)
        cells = [label, tool_disp]
        if show_activity:
            cells += [F(str(b["prompts"])), F(str(b["turns"])), F(str(b["api_calls"]))]
        cells += [F(fmt_tokens(b["input"])), F(fmt_tokens(b["output"])),
                  F(fmt_tokens(b["cache_read"])), F(fmt_tokens(b["cache_write"])),
                  F(cost_cell)]
        return cells

    for period in period_order:
        first = True
        any_changed_here = False
        for tool in active_tools:
            b = tool_period[tool].get(period)
            if not b:
                continue
            if b["input"] == 0 and b["output"] == 0:
                has_activity = show_activity and (b["prompts"] or b["turns"] or b["api_calls"])
                if not has_activity:
                    continue
            color = TOOL_COLORS.get(tool, "")
            key = ("period", period, tool)
            mark = _mark(key)
            if key in marked_keys:
                any_changed_here = True
            rows.append(_row(
                f"{BOLD}{period}{RESET}" if first else "",
                f"{mark}{color}{tool}{RESET}",
                b,
            ))
            first = False
        t = period_totals.get(period)
        if t and (t["input"] > 0 or t["output"] > 0):
            mark = (f"{BYELLOW}◆{RESET} " if watching and any_changed_here
                    else ("  " if watching else ""))
            rows.append(_row(
                f"{BOLD}{period}{RESET}" if first else "",
                f"{mark}{BOLD}TOTAL{RESET}",
                t,
                bold=True,
            ))
            rows.append([""] * blank_cols)

    w = calc_table_width(headers, rows)
    print(f"\n{'─' * w}")
    print(f"{BOLD} CONSUMPTION BY PERIOD{RESET}")
    print(f"{'─' * w}")
    print_table(headers, rows, aligns)

    # ─── 2. Consumption by project ─────────────────────────────────────
    _warm_worktree_cache(set(r["project"] for r in all_records))

    proj_tool   = defaultdict(lambda: defaultdict(empty_bucket))
    proj_totals = defaultdict(empty_bucket)

    for rec in all_records:
        p = normalize_project(rec["project"])
        b = proj_tool[p][rec["tool"]]
        b["input"]       += rec["input"]
        b["output"]      += rec["output"]
        b["cache_read"]  += rec["cache_read"]
        b["cache_write"] += rec["cache_write"]
        b["cost"]        += rec["cost"]
        b["api_calls"]   += 1
        t = proj_totals[p]
        t["input"]       += rec["input"]
        t["output"]      += rec["output"]
        t["cache_read"]  += rec["cache_read"]
        t["cache_write"] += rec["cache_write"]
        t["cost"]        += rec["cost"]
        t["api_calls"]   += 1

    for ex in exchanges:
        p = normalize_project(ex.get("project") or "unknown")
        nturns = ex.get("num_turns", 0) or 0
        b = proj_tool[p][ex["tool"]]
        b["prompts"] += 1
        b["turns"]   += nturns
        t = proj_totals[p]
        t["prompts"] += 1
        t["turns"]   += nturns

    sorted_projects = sorted(proj_totals.keys(), key=lambda p: proj_totals[p]["cost"], reverse=True)
    if show_activity:
        headers = ["Project", "Tool", "Prompts", "Turns", "API",
                   "Input", "Output", "Cache R", "Cache W", "Cost"]
        aligns  = ["<",       "<",    ">",       ">",     ">",
                   ">",     ">",      ">",       ">",       ">"]
    else:
        headers = ["Project", "Tool", "Input", "Output", "Cache R", "Cache W", "Cost"]
        aligns  = ["<",       "<",    ">",     ">",      ">",       ">",       ">"]
    rows = []
    blank_cols = len(headers)

    for proj in sorted_projects:
        first = True
        any_changed_here = False
        short = shorten_path(proj, 38)
        for tool in active_tools:
            b = proj_tool[proj].get(tool)
            if not b:
                continue
            if b["input"] == 0 and b["output"] == 0:
                # No tokens: still show the tool row if it has activity
                # (prompts/turns/calls), e.g. Kiro / Cursor [no tokens].
                has_activity = show_activity and (b["prompts"] or b["turns"] or b["api_calls"])
                if not has_activity:
                    continue
            color = TOOL_COLORS.get(tool, "")
            key = ("project", proj, tool)
            mark = _mark(key)
            if key in marked_keys:
                any_changed_here = True
            rows.append(_row(
                f"{BOLD}{short}{RESET}" if first else "",
                f"{mark}{color}{tool}{RESET}",
                b,
            ))
            first = False
        t = proj_totals[proj]
        mark = (f"{BYELLOW}◆{RESET} " if watching and any_changed_here
                else ("  " if watching else ""))
        rows.append(_row(
            f"{BOLD}{short}{RESET}" if first else "",
            f"{mark}{BOLD}TOTAL{RESET}",
            t,
            bold=True,
        ))
        rows.append([""] * blank_cols)

    w = calc_table_width(headers, rows)
    print(f"\n{'─' * w}")
    print(f"{BOLD} CONSUMPTION BY PROJECT{RESET}")
    print(f"{'─' * w}")
    print_table(headers, rows, aligns)

    # ─── 2b. Consumption by session (opt-in --by-session) ──────────────
    # A session is one source transcript (session_id). Built from exchanges,
    # since token records carry no session id. Capped to the heaviest N.
    if by_session:
        if not exchanges:
            print(f"\n  {DIM}--by-session: no per-session data for this "
                  f"selection.{RESET}")
        else:
            sess_b: dict[str, dict] = {}
            sess_meta: dict[str, dict] = {}
            for ex in exchanges:
                sid = ex.get("session_id")
                if not sid:
                    continue
                b = sess_b.get(sid)
                if b is None:
                    b = sess_b[sid] = empty_bucket()
                    sess_meta[sid] = {"tool": ex.get("tool", "?"),
                                      "project": ex.get("project") or "unknown"}
                tok = ex.get("tokens") or {}
                b["input"]       += tok.get("input", 0) or 0
                b["output"]      += tok.get("output", 0) or 0
                b["cache_read"]  += tok.get("cache_read", 0) or 0
                b["cache_write"] += tok.get("cache_write", 0) or 0
                b["cost"]        += compute_cost(tok, ex.get("model") or "", ex.get("ts"))
                b["prompts"]     += 1
                b["turns"]       += ex.get("num_turns", 0) or 0
                b["api_calls"]   += ex.get("num_turns", 0) or 0

            ranked = sorted(sess_b.items(), key=lambda kv: kv[1]["cost"], reverse=True)
            # session_limit <= 0 → show ALL sessions (no truncation).
            shown = ranked if session_limit <= 0 else ranked[:session_limit]
            if show_activity:
                s_headers = ["Session", "Tool", "Project", "Prompts", "Turns",
                             "Input", "Output", "Cost"]
                s_aligns  = ["<", "<", "<", ">", ">", ">", ">", ">"]
            else:
                s_headers = ["Session", "Tool", "Project",
                             "Input", "Output", "Cost"]
                s_aligns  = ["<", "<", "<", ">", ">", ">"]
            s_rows = []
            for sid, b in shown:
                meta = sess_meta[sid]
                color = TOOL_COLORS.get(meta["tool"], "")
                # Per-session view shows the ACTUAL working directory the
                # session ran in — not normalize_project()'s git-repo-root
                # collapse, which would merge distinct sub-projects of one repo.
                proj = shorten_path(meta["project"], 30)
                cost_cell = cost_or_no_token_cell(b)
                cells = [f"{BOLD}{short_session_id(sid)}{RESET}",
                         f"{color}{meta['tool']}{RESET}", proj]
                if show_activity:
                    cells += [str(b["prompts"]), str(b["turns"])]
                cells += [fmt_tokens(b["input"]), fmt_tokens(b["output"]), cost_cell]
                s_rows.append(cells)
            if len(ranked) > len(shown):
                rest_cost = sum(b["cost"] for _, b in ranked[len(shown):])
                note = f"… +{len(ranked) - len(shown)} more sessions"
                pad = [""] * (len(s_headers) - 2)
                s_rows.append([f"{DIM}{note}{RESET}", *pad, f"{DIM}{fmt_cost(rest_cost)}{RESET}"])

            scope_note = (f"all {len(ranked)}" if len(shown) == len(ranked)
                          else f"top {len(shown)} of {len(ranked)}")
            sw = calc_table_width(s_headers, s_rows)
            print(f"\n{'─' * sw}")
            print(f"{BOLD} CONSUMPTION BY SESSION{RESET}{DIM}  ({scope_note}, "
                  f"by cost){RESET}")
            print(f"{'─' * sw}")
            print_table(s_headers, s_rows, s_aligns)

    # ─── 2c. Project → sessions drill-down (opt-in --by-project) ───────
    if by_project:
        if not exchanges:
            print(f"\n  {DIM}--by-project: no per-session data for this "
                  f"selection.{RESET}")
        else:
            proj_sess: dict[str, dict[str, dict]] = defaultdict(dict)
            sess_tool: dict[tuple[str, str], str] = {}
            for ex in exchanges:
                sid = ex.get("session_id")
                if not sid:
                    continue
                proj = normalize_project(ex.get("project") or "unknown")
                bucket = proj_sess[proj].get(sid)
                if bucket is None:
                    bucket = proj_sess[proj][sid] = empty_bucket()
                    sess_tool[(proj, sid)] = ex.get("tool", "?")
                tok = ex.get("tokens") or {}
                bucket["input"]       += tok.get("input", 0) or 0
                bucket["output"]      += tok.get("output", 0) or 0
                bucket["cache_read"]  += tok.get("cache_read", 0) or 0
                bucket["cache_write"] += tok.get("cache_write", 0) or 0
                bucket["cost"]        += compute_cost(tok, ex.get("model") or "", ex.get("ts"))
                bucket["prompts"]     += 1
            proj_cost = {p: sum(b["cost"] for b in ss.values())
                         for p, ss in proj_sess.items()}
            print(f"\n{'─' * 60}")
            print(f"{BOLD} CONSUMPTION BY PROJECT → SESSIONS{RESET}"
                  f"{DIM}  (by cost){RESET}")
            print(f"{'─' * 60}")
            for proj in sorted(proj_sess, key=lambda p: proj_cost[p], reverse=True):
                print(f"\n  {BOLD}{shorten_path(proj, 50)}{RESET}  "
                      f"{DIM}{fmt_cost(proj_cost[proj])}{RESET}")
                ranked_s = sorted(proj_sess[proj].items(),
                                  key=lambda kv: kv[1]["cost"], reverse=True)
                for sid, b in ranked_s:
                    tool = sess_tool[(proj, sid)]
                    color = TOOL_COLORS.get(tool, "")
                    cost_cell = cost_or_no_token_cell(b)
                    print(f"    {DIM}•{RESET} {BOLD}{short_session_id(sid)}{RESET}  "
                          f"{color}{tool:<12}{RESET}  "
                          f"{b['prompts']:>4} prompts  "
                          f"{fmt_tokens(b['input'] + b['output']):>8}  {cost_cell}")

    # ─── 3. Model breakdown ────────────────────────────────────────────
    model_data = defaultdict(lambda: {"input": 0, "output": 0,
                                      "cache_read": 0, "cache_write": 0,
                                      "cost": 0.0, "tool": "",
                                      "prompts": 0, "turns": 0, "api_calls": 0})
    for rec in all_records:
        m = model_data[rec["model"]]
        m["input"]       += rec["input"]
        m["output"]      += rec["output"]
        m["cache_read"]  += rec.get("cache_read", 0)
        m["cache_write"] += rec.get("cache_write", 0)
        m["cost"]        += rec["cost"]
        m["api_calls"]   += 1
        m["tool"]         = rec["tool"]
    for ex in exchanges:
        model = ex.get("model") or ""
        if not model:
            continue
        m = model_data[model]
        m["prompts"] += 1
        m["turns"]   += ex.get("num_turns", 0) or 0
        if not m["tool"]:
            m["tool"] = ex.get("tool", "")

    sorted_models = sorted(model_data.keys(), key=lambda m: model_data[m]["cost"], reverse=True)
    if show_activity:
        headers = ["Model", "Tool", "Prompts", "Turns", "API",
                   "Input", "Output", "Cache R", "Cache W", "Cost"]
        aligns  = ["<",     "<",    ">",       ">",     ">",
                   ">",     ">",      ">",       ">",       ">"]
    else:
        headers = ["Model", "Tool", "Input", "Output", "Cache R", "Cache W", "Cost"]
        aligns  = ["<",     "<",    ">",     ">",      ">",       ">",       ">"]
    rows = []
    any_model_changed = False
    for model in sorted_models:
        d = model_data[model]
        # Skip models with no tokens — unless we're showing activity and the
        # model still has prompts/turns/calls (e.g. Cursor [no tokens] rows).
        if d["input"] == 0 and d["output"] == 0:
            has_activity = show_activity and (d["prompts"] or d["turns"] or d["api_calls"])
            if not has_activity:
                continue
        color = TOOL_COLORS.get(d["tool"], "")
        key = ("model", model)
        mark = _mark(key)
        if key in marked_keys:
            any_model_changed = True
        cost_cell = cost_or_no_token_cell(d)
        row = [f"{mark}{model}", f"{color}{d['tool']}{RESET}"]
        if show_activity:
            row += [str(d["prompts"]), str(d["turns"]), str(d["api_calls"])]
        row += [fmt_tokens(d["input"]), fmt_tokens(d["output"]),
                fmt_tokens(d["cache_read"]), fmt_tokens(d["cache_write"]), cost_cell]
        rows.append(row)

    total_cost = sum(d["cost"] for d in model_data.values())
    total_in   = sum(d["input"] for d in model_data.values())
    total_out  = sum(d["output"] for d in model_data.values())
    total_cr   = sum(d["cache_read"] for d in model_data.values())
    total_cw   = sum(d["cache_write"] for d in model_data.values())
    total_mark = (f"{BYELLOW}◆{RESET} " if watching and any_model_changed
                  else ("  " if watching else ""))
    total_row = [f"{total_mark}{BOLD}ALL MODELS{RESET}", ""]
    if show_activity:
        total_prompts = sum(d["prompts"] for d in model_data.values())
        total_turns   = sum(d["turns"] for d in model_data.values())
        total_api     = sum(d["api_calls"] for d in model_data.values())
        total_row += [f"{BOLD}{total_prompts}{RESET}",
                      f"{BOLD}{total_turns}{RESET}",
                      f"{BOLD}{total_api}{RESET}"]
    total_row += [f"{BOLD}{fmt_tokens(total_in)}{RESET}",
                  f"{BOLD}{fmt_tokens(total_out)}{RESET}",
                  f"{BOLD}{fmt_tokens(total_cr)}{RESET}",
                  f"{BOLD}{fmt_tokens(total_cw)}{RESET}",
                  f"{BOLD}{fmt_cost(total_cost)}{RESET}"]
    rows.append(total_row)

    w = calc_table_width(headers, rows)
    print(f"\n{'─' * w}")
    print(f"{BOLD} COST BY MODEL{RESET}")
    print(f"{'─' * w}")
    print_table(headers, rows, aligns)

    # ─── 4. Speed analysis ────────────────────────────────────────────
    if speed_records:
        speed_by_model = defaultdict(list)
        for sr in speed_records:
            speed_by_model[(sr["model"], sr["tool"])].append(sr)

        headers = ["Model", "Tool", "Samples", "Median", "Avg", "P10", "P90"]
        aligns  = ["<",     "<",    ">",       ">",      ">",   ">",   ">"]
        rows = []
        for (model, tool), samples in sorted(speed_by_model.items(), key=lambda x: -len(x[1])):
            speeds = sorted(s["speed"] for s in samples)
            n = len(speeds)
            median = speeds[n // 2]
            avg = sum(speeds) / n
            p10 = speeds[max(0, n // 10)]
            p90 = speeds[min(n - 1, n * 9 // 10)]
            color = TOOL_COLORS.get(tool, "")
            rows.append([model, f"{color}{tool}{RESET}", str(n),
                         f"{median:.0f} t/s", f"{avg:.0f} t/s",
                         f"{p10:.0f} t/s", f"{p90:.0f} t/s"])

        w = calc_table_width(headers, rows)
        print(f"\n{'─' * w}")
        print(f"{BOLD} OUTPUT SPEED (tokens/sec){RESET}")
        print(f"{'─' * w}")
        print_table(headers, rows, aligns)

    # ─── Grand total (as its own section) ─────────────────────────────
    total_all_tokens = sum(r["input"] + r["output"] + r["cache_read"] + r["cache_write"]
                           for r in all_records)
    now = datetime.now(timezone.utc)
    one_hour_ago = now - timedelta(hours=1)
    last_hour_records = [r for r in all_records if r["ts"] >= one_hour_ago]
    last_hour_tokens = sum(r["input"] + r["output"] + r["cache_read"] + r["cache_write"]
                           for r in last_hour_records)
    last_hour_cost = sum(r["cost"] for r in last_hour_records)
    active_tools_last_hour = sorted({r["tool"] for r in last_hour_records})

    if show_activity:
        n_prompts = sum(1 for ex in exchanges if ex.get("ts") is not None)
        n_turns   = sum((ex.get("num_turns", 0) or 0) for ex in exchanges)
        summary = (f"{fmt_tokens(total_all_tokens)} tokens · "
                   f"{n_prompts} prompts · {n_turns} turns · "
                   f"{len(all_records)} API calls")
    else:
        summary = f"{fmt_tokens(total_all_tokens)} tokens across {len(all_records)} API calls"

    period_line = (f"Period: {all_records[0]['ts'].strftime('%Y-%m-%d')} to "
                   f"{max(r['ts'] for r in all_records).strftime('%Y-%m-%d')}")
    rate_line   = (f"Current rate (last 60 min): "
                   f"{fmt_tokens(last_hour_tokens)} t/h · "
                   f"{fmt_cost(last_hour_cost)}/h")

    # Compute box width from the longest plain-text content line.
    inner_lines = [summary, f"Estimated cost: {fmt_cost(total_cost)}",
                   rate_line, period_line]
    plain = [_strip_ansi(s) for s in inner_lines]
    w = max(len(p) for p in plain) + 4  # padding
    print(f"\n{'─' * w}")
    print(f"{BOLD} GRAND TOTAL{RESET}")
    print(f"{'─' * w}")
    print(f"  {BOLD}Total:{RESET}        {summary}")
    print(f"  {BOLD}Estimated:{RESET}    {fmt_cost(total_cost)}")
    if active_tools_last_hour:
        agents_str = ", ".join(f"{TOOL_COLORS.get(t, '')}{t}{RESET}"
                               for t in active_tools_last_hour)
        agents_suffix = f"  {DIM}({agents_str}{DIM}){RESET}"
    else:
        agents_suffix = ""
    print(f"  {BOLD}Last 60 min:{RESET}  {fmt_tokens(last_hour_tokens)} t/h · "
          f"{fmt_cost(last_hour_cost)}/h{agents_suffix}")
    print(f"  {DIM}{period_line}{RESET}")

    # Name any activity-only tool present (flat-rate: no local token counts).
    # Their rows legitimately show 0 tokens / "no tokens"; without this line a
    # user reads that as "tokstat can't see my Copilot/Kiro sessions".
    tok_by_tool: dict = {}
    rec_by_tool: dict = {}
    for r in all_records:
        t = r.get("tool", "?")
        rec_by_tool[t] = rec_by_tool.get(t, 0) + 1
        tok_by_tool[t] = tok_by_tool.get(t, 0) + (
            int(r.get("input", 0) or 0) + int(r.get("output", 0) or 0)
            + int(r.get("cache_read", 0) or 0) + int(r.get("cache_write", 0) or 0))
    activity_only = sorted(t for t, n in rec_by_tool.items()
                           if n and not tok_by_tool.get(t))
    if activity_only:
        names = ", ".join(activity_only)
        print(f"  {DIM}ℹ {names}: flat-rate — no local token counts. Sessions are "
              f"captured (prompts/turns); cost is unavailable, shown as "
              f"\"no tokens\".{RESET}")
    print()


# ─── Shared display: prompts ──────────────────────────────────────────────

def _tool_calls_detail(ex: dict, width: int) -> list[str]:
    """A prompt's tool calls, one formatted line per call, in call order:
    `name  target` with the tool name padded so targets align, the target's
    home dir collapsed to ~, and failed calls marked ✗. Each line's target is
    truncated to fit `width` (the terminal width). Falls back to a single
    name:count summary line for tools that don't record per-call targets."""
    calls = ex.get("tool_calls") or []
    if calls:
        home = str(Path.home())
        # Detail lines are printed at a 7-space indent; "↳ " + optional "✗ "
        # + name + "  " precede the target. No name padding — aligning to the
        # longest name would give short names (Bash) a huge gap when a long
        # one (SubagentHandback, MCP tools) is in the same exchange.
        lines = []
        for c in calls:
            name = c.get("name", "?")
            tgt = " ".join(str(c.get("target") or "").split()).replace(home, "~")
            mark = f"{BRED}✗{RESET} " if c.get("error") else ""
            prefix = f"{DIM}↳{RESET} "
            if tgt:
                budget = width - 7 - 2 - (2 if c.get("error") else 0) - len(name) - 2
                if budget < 12:
                    budget = 12
                if len(tgt) > budget:
                    tgt = tgt[:budget - 3] + "..."
                lines.append(f"{prefix}{mark}{name}  {DIM}{tgt}{RESET}")
            else:
                lines.append(f"{prefix}{mark}{name}")
        return lines
    tools = ex.get("tools_used") or {}
    if tools:
        summary = " ".join(f"{t}:{n}" if n > 1 else t
                           for t, n in sorted(tools.items(), key=lambda x: -x[1]))
        return [f"{DIM}↳ {summary}{RESET}"]
    return []


def _context_sections_detail(ex: dict, width: int) -> list:
    """A one-line breakdown of what this exchange added to the context, by
    section (estimated tokens): `+18K ctx · files 12K · tool output 4K`."""
    secs = ex.get("context_sections") or []
    added = ex.get("context_added") or 0
    if not secs or not added:
        return []
    parts = " · ".join(f"{lbl} {fmt_tokens(tk)}" for lbl, tk in secs)
    line = f"{DIM}↳ ctx +{fmt_tokens(added)}{RESET}  {DIM}{parts}{RESET}"
    if len(_strip_ansi(line)) > width:
        line = _strip_ansi(line)[:width - 1] + "…"
    return [line]


def show_prompts(collect_fn, period_name: str | None = None, tool_filter: str | None = None,
                 session_filter: str | None = None, project_filter: str | None = None):
    """Show per-prompt/exchange token usage. `session_filter` narrows to one
    session (full id or short-handle prefix), `project_filter` to one project
    (substring on the repo path), like --tool-use."""
    print(f"\n{BOLD} Exchanges — Prompt-level Usage{RESET}")
    print(f"{tstamp()}{DIM}  Loading pricing from LiteLLM...{RESET}")
    load_pricing()
    if PRICING:
        print(f"{tstamp()}  {DIM}{len(PRICING)} models loaded{RESET}")
    print(f"{tstamp()}{DIM}  Scanning exchanges...{RESET}\n")

    try:
        cutoff, cutoff_end, period_label = resolve_period(period_name)
    except ValueError as e:
        print(f"  {RED}{e}{RESET}\n")
        return
    print(f"  Period: {BOLD}{period_label}{RESET}")
    if session_filter:
        print(f"  Session: {BOLD}{session_filter}{RESET}")
    if project_filter:
        print(f"  Project: {BOLD}{project_filter}{RESET}")
    print()

    all_exchanges, tool_counts = collect_fn(cutoff, tool_filter, cutoff_end)
    if session_filter:
        all_exchanges = [e for e in all_exchanges
                         if session_matches(e.get("session_id"), session_filter)]
    if project_filter:
        all_exchanges = [e for e in all_exchanges
                         if project_matches(e.get("project"), project_filter)]
    if not all_exchanges:
        scope = session_filter or project_filter
        if scope:
            print(f"  {YELLOW}No exchanges found for '{scope}'.{RESET}\n")
        else:
            print(f"  {YELLOW}No exchanges found.{RESET}\n")
        return

    _warm_worktree_cache(set(e.get("project") or "unknown" for e in all_exchanges))
    term_w = _term_width()

    grouped: dict[tuple[str, str], list[dict]] = {}
    for ex in all_exchanges:
        key = (ex.get("tool", "Unknown"), ex.get("project", "unknown"))
        grouped.setdefault(key, []).append(ex)

    sorted_groups = sorted(grouped.items(),
                           key=lambda x: sum(e.get("cost", 0) for e in x[1]),
                           reverse=True)

    for (tool, project), exchanges in sorted_groups:
        proj_display = shorten_path(normalize_project(project), 50)
        tool_color = TOOL_COLORS.get(tool, "")
        total_cost = sum(e["cost"] for e in exchanges)
        total_turns = sum(e.get("num_turns", 0) for e in exchanges)

        print(f"  {tool_color}{BOLD}{tool}{RESET} {DIM}{proj_display}{RESET}  "
              f"{CYAN}{len(exchanges)} exchanges{RESET}  {total_turns} turns  "
              f"{BOLD}{fmt_cost(total_cost)}{RESET}")

        headers = ["#", "Time", "Dur", "TTFT", "t/s", "Model", "Turns",
                   "Input", "Output", "Cache R", "Cache W", "ΔCtx",
                   "Cost", "Compaction"]
        aligns  = [">", "<",    ">",   ">",    ">",   "<",     ">",
                   ">",     ">",      ">",       ">",       ">",
                   ">",    "<"]
        rows = []
        details = []

        for i, ex in enumerate(sorted(exchanges,
                                      key=lambda e: e.get("ts") or datetime.min.replace(tzinfo=timezone.utc)), 1):
            user_text = " ".join(ex.get("user_text", "").split())
            prompt_budget = max(term_w - 7, 20)   # 7-space detail indent
            if len(user_text) > prompt_budget:
                user_text = user_text[:prompt_budget - 3] + "..."
            if not user_text:
                prompt_line = f"{DIM}(no text){RESET}"
            else:
                # Injected messages (e.g. "Another Claude session sent a
                # message: <agent-message …>") carry a prose lead then a
                # structured tag — bold only the lead, dim the tag part.
                head, sep, tail = user_text.partition("<")
                head = head.rstrip()
                if sep and head:
                    prompt_line = f"{BOLD}{head}{RESET} {DIM}{sep}{tail}{RESET}"
                elif sep:
                    prompt_line = f"{DIM}{sep}{tail}{RESET}"
                else:
                    prompt_line = f"{BOLD}{head}{RESET}"

            ts_str = ex["ts"].strftime("%H:%M") if ex.get("ts") else "?"
            model_short = (ex.get("model") or "?").split("/")[-1]
            if len(model_short) > 20:
                model_short = model_short[:17] + "..."

            tok = ex.get("tokens", {})
            # ΔCtx = how much the context window grew across the prompt
            # (last − first API-call context this turn), i.e. what the tool
            # loop + intermediate messages added. ~0 for a single-call turn.
            grow = ex.get("context_growth")
            ctx_cell = ("+" + fmt_tokens(grow)) if grow else DIM + "-" + RESET
            comps = ex.get("compactions") or []
            if comps:
                parts = []
                for c in comps:
                    trig = c.get("trigger")
                    lead = f"⇩{trig} " if trig else "⇩ "
                    pre = fmt_tokens(c.get("pre_tokens") or 0)
                    post = fmt_tokens(c.get("post_tokens") or 0)
                    parts.append(f"{lead}{pre}→{post}")
                comp_cell = f"{BYELLOW}" + "; ".join(parts) + f"{RESET}"
            else:
                comp_cell = DIM + "-" + RESET
            dur = ex.get("duration_s")
            dur_cell = fmt_duration(dur) if dur is not None else DIM + "-" + RESET
            # TTFT = latency from the user prompt to the first assistant token.
            ttft = ex.get("ttft_s")
            ttft_cell = fmt_latency(ttft) if ttft is not None else DIM + "-" + RESET
            # Output throughput (tok/s): end-to-end (output ÷ wall-clock),
            # so it folds in TTFT and tool-call gaps — a floor, not decode speed.
            out_tok = tok.get("output", 0) or 0
            spd = (out_tok / dur) if (dur and dur > 0 and out_tok) else None
            spd_cell = f"{spd:.0f}" if spd else DIM + "-" + RESET
            rows.append([
                str(i), ts_str, dur_cell, ttft_cell, spd_cell, DIM + model_short + RESET,
                str(ex.get("num_turns", 0)),
                fmt_tokens(tok.get("input", 0)), fmt_tokens(tok.get("output", 0)),
                fmt_tokens(tok.get("cache_read", 0)), fmt_tokens(tok.get("cache_write", 0)),
                ctx_cell, fmt_cost(ex.get("cost", 0)), comp_cell,
            ])
            details.append([prompt_line] + _tool_calls_detail(ex, term_w)
                           + _context_sections_detail(ex, term_w))

        print_table(headers, rows, aligns, row_details=details)
        print()


# ─── Shared display: tool-use timeline ─────────────────────────────────────

def tool_target(name: str, inp: dict) -> str:
    """One-line target for a tool call: the file it touched, the command it
    ran, the pattern it searched — whatever best identifies what it did."""
    if not isinstance(inp, dict):
        return ""
    for key in ("file_path", "path", "notebook_path", "filename",
                "cmd", "command", "pattern", "query", "url",
                "subagent_type", "description", "prompt"):
        v = inp.get(key)
        if v:
            return " ".join(str(v).split())      # collapse whitespace/newlines
    return ""


def show_tool_use(collect_fn, period_name: str | None = None,
                  tool_filter: str | None = None,
                  session_filter: str | None = None,
                  project_filter: str | None = None):
    """Chronological timeline of every tool call — which tool, what it
    targeted, and when — grouped by conversation. Claude Code & Codex.
    `session_filter` narrows to one session, `project_filter` to one project."""
    print(f"\n{BOLD} Tool-use Timeline{RESET}")
    print(f"{tstamp()}{DIM}  Scanning exchanges...{RESET}\n")

    try:
        cutoff, cutoff_end, period_label = resolve_period(period_name)
    except ValueError as e:
        print(f"  {RED}{e}{RESET}\n")
        return
    print(f"  Period: {BOLD}{period_label}{RESET}")
    if session_filter:
        print(f"  Session: {BOLD}{session_filter}{RESET}")
    if project_filter:
        print(f"  Project: {BOLD}{project_filter}{RESET}")
    print()

    all_exchanges, _ = collect_fn(cutoff, tool_filter, cutoff_end)
    all_exchanges = [e for e in all_exchanges if e.get("tool_calls")]
    if session_filter:
        all_exchanges = [e for e in all_exchanges
                         if session_matches(e.get("session_id"), session_filter)]
    if project_filter:
        all_exchanges = [e for e in all_exchanges
                         if project_matches(e.get("project"), project_filter)]
    if not all_exchanges:
        scope = session_filter or project_filter
        if scope:
            print(f"  {YELLOW}No tool calls found for '{scope}'.{RESET}\n")
        else:
            print(f"  {YELLOW}No tool calls found "
                  f"(Claude Code, Codex, OpenCode, Antigravity and GitHub "
                  f"Copilot record them).{RESET}\n")
        return

    _warm_worktree_cache(set(e.get("project") or "unknown" for e in all_exchanges))

    grouped: dict[tuple, list] = {}
    for ex in all_exchanges:
        grouped.setdefault((ex.get("tool", "?"), ex.get("project", "unknown")), []).append(ex)

    def _calls(exs):
        return sum(len(e.get("tool_calls") or []) for e in exs)

    total_calls = 0
    tool_counter: dict[str, int] = defaultdict(int)
    for (tool, project), exs in sorted(grouped.items(), key=lambda kv: -_calls(kv[1])):
        color = TOOL_COLORS.get(tool, "")
        proj = shorten_path(normalize_project(project), 50)
        print(f"  {color}{BOLD}{tool}{RESET} {DIM}{proj}{RESET}  "
              f"{CYAN}{_calls(exs)} calls{RESET}")
        for ex in sorted(exs, key=lambda e: e.get("ts") or datetime.min.replace(tzinfo=timezone.utc)):
            calls = ex.get("tool_calls") or []
            if not calls:
                continue
            when = ex["ts"].strftime("%m-%d %H:%M") if ex.get("ts") else "?"
            utext = " ".join((ex.get("user_text") or "").split())
            if len(utext) > 60:
                utext = utext[:57] + "..."
            if not utext:
                utext = DIM + "(no text)" + RESET
            sid = ex.get("session_id")
            sid_tag = f" {DIM}[{short_session_id(sid)}]{RESET}" if sid else ""
            print(f"    {DIM}{when}{RESET} {BOLD}›{RESET} {utext}{sid_tag}")
            for c in calls:
                total_calls += 1
                tool_counter[c.get("name", "?")] += 1
                cts = c.get("ts")
                tstr = cts.strftime("%H:%M:%S") if cts else "  --:--"
                mark = f"{RED}✗{RESET}" if c.get("error") else " "
                name = (c.get("name") or "?")[:12]
                target = c.get("target") or ""
                if len(target) > 76:
                    target = target[:73] + "..."
                print(f"       {DIM}{tstr}{RESET} {mark} {name:<12} {DIM}{target}{RESET}")
        print()

    top = ", ".join(f"{n}:{c}" for n, c in
                    sorted(tool_counter.items(), key=lambda x: -x[1])[:8])
    print(f"  {DIM}{total_calls} tool calls · {top}{RESET}\n")

def show_anomalies(collect_fn, period_name: str | None = None, tool_filter: str | None = None,
                   project_filter: str | None = None, session_filter: str | None = None):
    """Detect technical anomalies."""
    print(f"\n{BOLD} Technical Anomaly Detection{RESET}")
    print(f"{tstamp()}{DIM}  Loading pricing from LiteLLM...{RESET}")
    load_pricing()
    if PRICING:
        print(f"{tstamp()}  {DIM}{len(PRICING)} models loaded{RESET}")
    print(f"{tstamp()}{DIM}  Scanning transcripts...{RESET}\n")

    try:
        cutoff, cutoff_end, period_label = resolve_period(period_name)
    except ValueError as e:
        print(f"  {RED}{e}{RESET}\n")
        return
    label = f"  Period: {BOLD}{period_label}{RESET}"
    if tool_filter:
        color = TOOL_COLORS.get(tool_filter, "")
        label += f"  Tool: {color}{BOLD}{tool_filter}{RESET}"
    print(label + "\n")

    all_prompts, tool_counts = collect_fn(cutoff, tool_filter, cutoff_end)
    all_prompts = _filter_exchanges(all_prompts, project_filter, session_filter)
    all_prompts = [p for p in all_prompts if p.get("tokens") and p["ts"]]

    if not all_prompts:
        print(f"  {YELLOW}No usage data found.{RESET}\n")
        return

    tools_with_tokens = defaultdict(int)
    for p in all_prompts:
        if p["tokens"]["input"] > 0 or p["tokens"]["output"] > 0 or p["cost"] > 0:
            tools_with_tokens[p.get("tool", "?")] += 1
    for tool_name, count in sorted(tools_with_tokens.items(), key=lambda x: -x[1]):
        color = TOOL_COLORS.get(tool_name, "")
        print(f"  {color}●{RESET} {tool_name:<12} {count:>5} exchanges with token data")
    print()

    all_prompts = [p for p in all_prompts if
                   p["tokens"]["input"] > 0 or p["tokens"]["output"] > 0 or p["cost"] > 0]
    if not all_prompts:
        print(f"  {YELLOW}No token data found in exchanges.{RESET}\n")
        return

    # Thresholds (cost / turns medians and P90) are computed PER TOOL.
    # Mixing e.g. Claude Code (cache-heavy, costly) with web-export ChatGPT
    # (output-only, near-zero estimated cost) into one global median makes
    # every tool's anomaly bar wrong. A "10x median Codex prompt" should be
    # judged against Codex, not against the whole fleet.
    def _stats(values, default=0):
        if not values:
            return default, default
        s = sorted(values)
        med = s[len(s) // 2]
        p90 = s[min(len(s) - 1, len(s) * 9 // 10)]
        return med, p90

    per_tool_stats: dict[str, dict] = {}
    by_tool = defaultdict(list)
    for p in all_prompts:
        by_tool[p.get("tool", "?")].append(p)
    for tname, prompts in by_tool.items():
        c_med, c_p90 = _stats([p["cost"] for p in prompts if p["cost"] > 0])
        t_med, t_p90 = _stats([p["num_turns"] for p in prompts if p["num_turns"] > 0], 1)
        # Input/output ratio is structural per tool — Codex routinely sends
        # huge inputs for tiny outputs. Flag "context bloat" only when a
        # prompt is an outlier *for its own tool*, not against a fixed 50:1.
        ratios = [p["tokens"]["input"] / p["tokens"]["output"]
                  for p in prompts
                  if p["tokens"]["input"] > 10_000 and p["tokens"]["output"] > 0]
        _, r_p90 = _stats(ratios)
        per_tool_stats[tname] = {
            "median_cost": c_med or 0, "p90_cost": c_p90 or 0,
            "median_turns": t_med or 1, "p90_turns": t_p90 or 1,
            "p90_ratio": r_p90 or 0,
        }

    _warm_worktree_cache(set(p.get("project") or "unknown" for p in all_prompts))

    anomalies = []

    for p in all_prompts:
        tool_name = p.get("tool", "?")
        st = per_tool_stats.get(tool_name, {})
        median_cost  = st.get("median_cost", 0)
        p90_cost     = st.get("p90_cost", 0)
        median_turns = st.get("median_turns", 1)
        p90_turns    = st.get("p90_turns", 1)
        p90_ratio    = st.get("p90_ratio", 0)
        model = p.get("model") or "?"
        project = normalize_project(p.get("project") or "unknown")
        ts = p["ts"]
        prompt_short = p["user_text"].replace("\n", " ")[:50]
        if len(p["user_text"]) > 50:
            prompt_short += "..."
        tok = p["tokens"]
        total_tools = sum(p.get("tools_used", {}).values())

        def _add(sev, atype, detail):
            anomalies.append((sev, atype, detail, project, tool_name, model, ts, prompt_short))

        def _x_median(value, med):
            return f"{value/med:.0f}x median" if med > 0 else "no baseline"

        if p["cost"] > 0 and p90_cost > 0 and p["cost"] > p90_cost * 10:
            _add("high", "Runaway cost", f"{fmt_cost(p['cost'])} ({_x_median(p['cost'], median_cost)})")
        elif p["cost"] > 0 and p90_cost > 0 and p["cost"] > p90_cost * 5:
            _add("medium", "High cost", f"{fmt_cost(p['cost'])} ({_x_median(p['cost'], median_cost)})")
        if total_tools > 30:
            _add("high" if total_tools > 60 else "medium", "Tool storm", f"{total_tools} tool calls")
        if p["num_turns"] > 0 and p90_turns > 0 and p["num_turns"] > p90_turns * 5:
            _add("high" if p["num_turns"] > p90_turns * 10 else "medium", "Turn spiral",
                 f"{p['num_turns']} turns ({_x_median(p['num_turns'], median_turns)})")
        if tok["cache_write"] > 50_000 and tok["cache_read"] < tok["cache_write"] * 0.5:
            ratio = tok["cache_read"] / tok["cache_write"] if tok["cache_write"] > 0 else 0
            _add("medium", "Cache thrashing",
                 f"{fmt_tokens(tok['cache_write'])} written, only {ratio:.0%} read back")
        # Context bloat: outlier vs this tool's own P90 ratio (and >2x it),
        # so a tool that's always input-heavy doesn't flag every prompt.
        if (tok["input"] > 10_000 and tok["output"] > 0 and p90_ratio > 0
                and tok["input"] / tok["output"] > max(p90_ratio * 2, 50)):
            _add("low", "Context bloat",
                 f"{fmt_tokens(tok['input'])} in / {fmt_tokens(tok['output'])} out "
                 f"(ratio {tok['input']/tok['output']:.0f}:1, tool P90 {p90_ratio:.0f}:1)")
        if p["num_turns"] > 5 and tok["output"] < 100:
            _add("medium", "Empty exchange",
                 f"{p['num_turns']} turns but only {tok['output']} output tokens")

    def _stats_summary() -> str:
        parts = []
        for tname in sorted(per_tool_stats, key=lambda t: -len(by_tool[t])):
            st = per_tool_stats[tname]
            parts.append(f"{tname}: med {fmt_cost(st['median_cost'])} / "
                         f"P90 {fmt_cost(st['p90_cost'])}")
        return "  ·  ".join(parts)

    if not anomalies:
        print(f"  {DIM}No anomalies detected.{RESET}")
        print(f"  {DIM}{len(all_prompts)} exchanges — per-tool cost baseline: "
              f"{_stats_summary()}{RESET}\n")
        return

    print(f"  {DIM}{len(all_prompts)} exchanges analyzed (thresholds per tool) — "
          f"{_stats_summary()}{RESET}\n")

    by_project = defaultdict(list)
    for a in anomalies:
        by_project[a[3]].append(a)

    def _proj_sort_key(proj_items):
        proj, items = proj_items
        worst = min(_SEVERITY_ORDER.get(a[0], 9) for a in items)
        return (worst, -len(items))

    for proj, items in sorted(by_project.items(), key=_proj_sort_key):
        proj_short = shorten_path(proj, 45)
        high = sum(1 for a in items if a[0] == "high")
        med  = sum(1 for a in items if a[0] == "medium")
        low  = sum(1 for a in items if a[0] == "low")
        parts = []
        if high: parts.append(f"{BRED}{high} high{RESET}")
        if med:  parts.append(f"{BYELLOW}{med} med{RESET}")
        if low:  parts.append(f"{DIM}{low} low{RESET}")
        print(f"  {BOLD}{proj_short}{RESET}  ({', '.join(parts)})")

        by_type = defaultdict(list)
        for a in items:
            by_type[a[1]].append(a)
        for atype in sorted(by_type, key=lambda t: min(_SEVERITY_ORDER.get(a[0], 9)
                                                       for a in by_type[t])):
            type_items = by_type[atype]
            type_items.sort(key=lambda a: _SEVERITY_ORDER.get(a[0], 9))
            print(f"    {DIM}{atype} ({len(type_items)}){RESET}")
            for sev, _, detail, _, tname, model, ts, prompt in type_items:
                sev_color = _SEVERITY_COLORS.get(sev, "")
                tool_color = TOOL_COLORS.get(tname, "")
                model_short = model.split("/")[-1][:20]
                ts_str = ts.strftime("%m-%d %H:%M") if ts else "?"
                print(f"      {sev_color}[{sev.upper():6s}]{RESET} "
                      f"{tool_color}{tname}{RESET} {DIM}{model_short}{RESET}  {ts_str}  {detail}")
                if prompt:
                    print(f"      {DIM}         {prompt}{RESET}")
        print()

    total = len(anomalies)
    high_t = sum(1 for a in anomalies if a[0] == "high")
    med_t  = sum(1 for a in anomalies if a[0] == "medium")
    low_t  = sum(1 for a in anomalies if a[0] == "low")
    print(f"  {'─' * 60}")
    print(f"  {BOLD}{total} anomalies{RESET} across {BOLD}{len(by_project)} projects{RESET}: "
          f"{BRED}{high_t} high{RESET}, {BYELLOW}{med_t} med{RESET}, {DIM}{low_t} low{RESET}")
    print()


# ─── Shared display: plan ─────────────────────────────────────────────────

def _reco_anthropic(mp: float) -> None:
    """Print the Anthropic plan recommendation for `mp` $/month projected."""
    head = f"    {BOLD}Anthropic (Claude){RESET} — "
    proj = f"{DIM}{fmt_cost(mp)}/mo projected{RESET}"
    if mp <= 5:
        print(head + f"{GREEN}Free tier{RESET} covers it. {proj}")
    elif mp <= 18:
        print(head + f"{GREEN}Pro ($20/mo){RESET} covers it. {proj}")
    elif mp <= 100:
        if mp > 30:
            print(head + f"{BYELLOW}Max 5x ($100/mo){RESET} recommended. {proj}")
        else:
            print(head + f"{GREEN}Pro ($20/mo){RESET} ok, approaching Max. {proj}")
    elif mp <= 200:
        print(head + f"{BYELLOW}Max 5x ($100/mo){RESET} or "
              f"{BOLD}Max 20x ($200/mo){RESET} recommended. {proj}")
        print(f"      {DIM}Max 5x saves ~{fmt_cost(mp - 100)}/mo vs API{RESET}")
    else:
        print(head + f"{BRED}Max 20x ($200/mo){RESET} strongly recommended. {proj}")
        print(f"      {DIM}Saves ~{fmt_cost(mp - 200)}/mo vs API{RESET}")
        if mp > 500:
            print(f"      {BRED}Consider Enterprise / Team for volume{RESET}")


def _reco_openai(mp: float) -> None:
    """OpenAI side: ChatGPT (Plus/Pro) for chat usage, API for Codex etc."""
    head = f"    {BOLD}OpenAI (GPT){RESET} — "
    proj = f"{DIM}{fmt_cost(mp)}/mo projected{RESET}"
    if mp <= 5:
        print(head + f"{GREEN}Free tier{RESET} likely covers it. {proj}")
    elif mp <= 20:
        print(head + f"{GREEN}ChatGPT Plus ($20/mo){RESET} covers chat usage. {proj}")
        print(f"      {DIM}For Codex/API: pay-per-token cheaper at this volume{RESET}")
    elif mp <= 200:
        print(head + f"{BYELLOW}ChatGPT Plus ($20/mo){RESET} or "
              f"{BOLD}Pro ($200/mo){RESET} depending on usage type. {proj}")
        print(f"      {DIM}Pro = higher ChatGPT quotas; Codex stays API-billed{RESET}")
    else:
        print(head + f"{BRED}ChatGPT Pro ($200/mo){RESET} for chat, "
              f"API direct for Codex. {proj}")
        if mp > 500:
            print(f"      {DIM}Consider OpenAI Business / Enterprise{RESET}")


def _reco_google(mp: float) -> None:
    """Google side: Gemini Advanced for chat, API for Gemini CLI."""
    head = f"    {BOLD}Google (Gemini){RESET} — "
    proj = f"{DIM}{fmt_cost(mp)}/mo projected{RESET}"
    if mp <= 5:
        print(head + f"{GREEN}Free tier{RESET} covers it. {proj}")
    elif mp <= 20:
        print(head + f"{GREEN}Gemini Advanced ($20/mo){RESET} covers chat. {proj}")
    else:
        print(head + f"{BYELLOW}Gemini Advanced{RESET} for chat, "
              f"API for Gemini CLI. {proj}")


def _cheaper_alt(model: str):
    """(name, ratio) of a same-family model that's 1.5–8x cheaper on output,
    or None. Used to suggest a cheaper model for simple tasks."""
    price = match_model(model)
    if price.get("output", 0) <= 0:
        return None
    family_keywords = {"claude": "claude", "gpt": "gpt", "gemini": "gemini",
                       "qwen": "qwen", "llama": "llama", "mistral": "mistral"}
    family = next((kw for key, kw in family_keywords.items()
                   if key in model.lower()), "")
    if not family:
        return None
    best_name, best_ratio = None, 999.0
    for pkey, pval in PRICING.items():
        if family not in pkey.lower():
            continue
        alt_out = pval.get("output", 0)
        if alt_out <= 0 or alt_out >= price["output"]:
            continue
        ratio = price["output"] / alt_out
        if 1.5 <= ratio <= 8 and ratio < best_ratio:
            best_ratio = ratio
            best_name = pkey.split("/")[-1] if "/" in pkey else pkey
    return (best_name, best_ratio) if best_name else None


# Per-project instructions / context docs tokstat looks for (presence only —
# a stat, never the content). Their absence, when discovery is costly, is a
# recommendation to add one.
_INSTR_FILES = ("AGENTS.md", "CLAUDE.md", "GEMINI.md", ".cursorrules",
                ".clinerules", ".windsurfrules", ".github/copilot-instructions.md")


def _ctx_section(ex: dict, label: str) -> int:
    """Estimated tokens attributed to one context section of an exchange."""
    for lbl, tk in ex.get("context_sections") or []:
        if lbl == label:
            return tk
    return 0


def _has_instructions_file(proj: str):
    """True/False if the project repo has an agent-instructions file, or None
    when it can't be determined (path unknown or gone). Read-only: a stat on a
    fixed list of filenames under the project path — no content is read, and
    this is the only place tokstat looks outside the assistants' own stores."""
    if not proj or proj == "unknown":
        return None
    try:
        base = Path(proj)
        if not base.exists():
            return None
        return any((base / f).exists() for f in _INSTR_FILES)
    except OSError:
        return None


def _project_plan_block(proj: str, exs: list, total_cost: float):
    """One project's line + targeted recommendations for the period.
    Returns (header, [items]) — items empty means 'efficient, no action'.
    Items are prioritized and capped so a wide project list stays readable."""
    p_cost = sum(e.get("cost", 0) for e in exs)
    p_calls = len(exs)
    cr = sum(e["tokens"]["cache_read"] for e in exs)
    cw = sum(e["tokens"]["cache_write"] for e in exs)
    cache_ratio = cr / (cr + cw) if (cr + cw) > 0 else 0
    mcost: dict = defaultdict(float)
    for e in exs:
        mcost[e.get("model") or "?"] += e.get("cost", 0)
    top_model, top_c = (max(mcost.items(), key=lambda x: x[1])
                        if mcost else ("?", 0.0))
    top_share = top_c / p_cost * 100 if p_cost else 0

    # Monthly projection from this project's most recent 30 days of data.
    last_ts = max(e["ts"] for e in exs)
    rc = last_ts - timedelta(days=30)
    rexs = [e for e in exs if e["ts"] >= rc]
    rdays = (max(1, min(30, (last_ts - min(e["ts"] for e in rexs)).days + 1))
             if rexs else 1)
    monthly = sum(e.get("cost", 0) for e in rexs) / rdays * 30
    # Too few recent days make the /mo figure meaningless (e.g. 3 calls in one
    # day → a wild extrapolation); show it only with enough sample.
    monthly_part = f"~{fmt_cost(monthly)}/mo" if rdays >= 3 else "/mo n/a"
    share = p_cost / total_cost * 100 if total_cost else 0
    short = (proj or "unknown").rstrip("/").rsplit("/", 1)[-1] or (proj or "unknown")

    # ── Signals (A: existing data · B: Read targets · C: repo stat) ──────
    heavy = sum(1 for e in exs if sum(e.get("tools_used", {}).values()) > 30)
    compactions = sum(len(e.get("compactions") or []) for e in exs)
    big_out = max((_ctx_section(e, "tool output") for e in exs), default=0)
    errors = sum(len(e.get("tool_errors") or []) for e in exs)
    total_calls = sum(sum((e.get("tools_used") or {}).values()) for e in exs)
    err_rate = errors / total_calls if total_calls else 0
    reads: dict = defaultdict(int)
    for e in exs:
        for call in e.get("tool_calls") or []:
            if call.get("name") == "Read" and call.get("target"):
                reads[call["target"]] += 1
    rep = sorted(((t, c) for t, c in reads.items() if c >= 4), key=lambda x: -x[1])
    top_read_name = (rep[0][0].rstrip("/").rsplit("/", 1)[-1] if rep else "")
    has_instr = _has_instructions_file(proj)
    daily: dict = defaultdict(float)
    for e in exs:
        daily[e["ts"].strftime("%Y-%m-%d")] += e.get("cost", 0)
    peak = max(daily.values()) if daily else 0
    avg_daily = p_cost / len(daily) if daily else 0

    header = (f"{BOLD}{short}{RESET}  {fmt_cost(p_cost)} "
              f"{DIM}({share:.0f}%) · {monthly_part} · {p_calls} calls · "
              f"top {top_model} {top_share:.0f}% · cache {cache_ratio*100:.0f}%{RESET}")

    # ── Recommendations, (priority, text); lower number = shown first ────
    scored = []
    if top_share > 70 and p_cost > 3:
        alt = _cheaper_alt(top_model)
        tail = (f"{alt[0]} is {alt[1]:.0f}x cheaper for simple tasks" if alt
                else "consider a cheaper model for simple tasks")
        scored.append((1, f"{top_share:.0f}% of spend on {top_model} — {tail}"))
    if compactions >= 3:
        scored.append((2, f"{compactions} context compactions — split work into "
                          f"shorter sessions / clear context earlier"))
    if rep:
        extra = f" (+{len(rep)-1} more re-read)" if len(rep) > 1 else ""
        scored.append((3, f"{top_read_name} read {rep[0][1]}×{extra} — pin it in "
                          f"context or add it to the instructions file"))
    if has_instr is False and (rep or cw > 1_000_000 or big_out >= 100_000):
        hint = f" (start with {top_read_name})" if rep else ""
        scored.append((4, f"no AGENTS.md/CLAUDE.md in this repo — add a context / "
                          f"retro doc to cut re-discovery{hint}"))
    elif has_instr is True and len(rep) >= 3:
        scored.append((4, f"heavy re-reading despite an instructions file — pin "
                          f"the top files or expand the doc"))
    if big_out >= 50_000:
        scored.append((5, f"a single turn added ~{fmt_tokens(big_out)} of tool "
                          f"output — narrow commands / paginate large outputs"))
    if errors >= 5 and err_rate > 0.1:
        scored.append((6, f"{errors} tool errors ({err_rate*100:.0f}% of calls) — "
                          f"tighten prompts / add guardrails"))
    if cache_ratio < 0.6 and (cr + cw) > 100_000:
        scored.append((7, f"cache hit {cache_ratio*100:.0f}% — prefer longer "
                          f"sessions in this repo (cache builds over turns)"))
    if cw > 2_000_000:
        scored.append((8, f"{fmt_tokens(cw)} cache written — exclude generated/"
                          f"binary files from context, compress mid-session"))
    if heavy > 1:
        scored.append((9, f"{heavy} prompts with 30+ tool calls — cap agent turns "
                          f"/ break tasks into checkpoints"))
    if peak > avg_daily * 5 and avg_daily > 0.5:
        scored.append((10, f"spiky spend: peak day {fmt_cost(peak)} vs "
                           f"{fmt_cost(avg_daily)}/day avg — avoid parallel agents "
                           f"on the same repo"))

    scored.sort(key=lambda x: x[0])
    items = [t for _, t in scored[:5]]
    return header, items


def show_plan(collect_fn, period_name: str | None = None, tool_filter: str | None = None,
              project_filter: str | None = None, session_filter: str | None = None):
    """Recommend plan and optimization strategies based on usage patterns."""
    print(f"\n{BOLD} Plan & Optimization Recommendations{RESET}")
    print(f"{tstamp()}{DIM}  Loading pricing from LiteLLM...{RESET}")
    load_pricing()
    if PRICING:
        print(f"{tstamp()}  {DIM}{len(PRICING)} models loaded{RESET}")
    print(f"{tstamp()}{DIM}  Scanning usage data...{RESET}\n")

    label_parts = []
    if tool_filter:
        color = TOOL_COLORS.get(tool_filter, "")
        label_parts.append(f"Tool: {color}{BOLD}{tool_filter}{RESET}")

    try:
        cutoff, cutoff_end, period_label = resolve_period(period_name)
    except ValueError as e:
        print(f"  {RED}{e}{RESET}\n")
        return
    label_parts.append(f"Period: {BOLD}{period_label}{RESET}")
    boundaries = {period_label: (cutoff, cutoff_end)}
    now = datetime.now(timezone.utc)

    if label_parts:
        print(f"  {'  '.join(label_parts)}\n")

    analysis = {}
    for pname, (p_cutoff, p_cutoff_end) in boundaries.items():
        all_exs, _ = collect_fn(p_cutoff, tool_filter, p_cutoff_end)
        all_exs = _filter_exchanges(all_exs, project_filter, session_filter)
        period_exs = [e for e in all_exs if e.get("tokens") and e["ts"]
                      and (e["tokens"]["input"] > 0 or e["tokens"]["output"] > 0
                           or e.get("cost", 0) > 0)]
        if not period_exs:
            continue

        total_cost   = sum(e.get("cost", 0) for e in period_exs)
        total_input  = sum(e["tokens"]["input"] for e in period_exs)
        total_output = sum(e["tokens"]["output"] for e in period_exs)
        total_cache_r = sum(e["tokens"]["cache_read"] for e in period_exs)
        total_cache_w = sum(e["tokens"]["cache_write"] for e in period_exs)

        first_ts = min(e["ts"] for e in period_exs)
        last_ts  = max(e["ts"] for e in period_exs)
        data_span   = (last_ts - first_ts).days
        period_span = ((p_cutoff_end or now) - p_cutoff).days
        days_span = max(1, min(data_span, period_span) if data_span > 0 else period_span)

        daily_cost = total_cost / days_span
        api_calls   = len(period_exs)
        daily_calls = api_calls / days_span
        active_days = len(set(e["ts"].strftime("%Y-%m-%d") for e in period_exs))
        models = set(e.get("model") or "?" for e in period_exs)
        cache_ratio = (total_cache_r / (total_cache_r + total_cache_w)
                       if (total_cache_r + total_cache_w) > 0 else 0)

        # Monthly projection: base it on the most recent 30 days of *data*
        # rather than the whole calendar span. Over a long --period all
        # (e.g. a 3-year chat export) dividing by ~1200 days produces an
        # absurdly low figure that understates real recent spend.
        recent_cutoff = last_ts - timedelta(days=30)
        recent_exs = [e for e in period_exs if e["ts"] >= recent_cutoff]
        recent_days = max(1, min(30, (last_ts - min(e["ts"] for e in recent_exs)).days + 1)) \
            if recent_exs else 1
        recent_cost = sum(e.get("cost", 0) for e in recent_exs)
        monthly_projected = recent_cost / recent_days * 30

        model_costs = defaultdict(float)
        model_calls = defaultdict(int)
        model_cache = defaultdict(lambda: [0, 0])  # model -> [cache_r, cache_w]
        provider_costs = defaultdict(float)
        provider_recent = defaultdict(float)
        for e in period_exs:
            m = e.get("model") or "?"
            cost = e.get("cost", 0)
            model_costs[m] += cost
            model_calls[m] += 1
            model_cache[m][0] += e["tokens"]["cache_read"]
            model_cache[m][1] += e["tokens"]["cache_write"]
            provider_costs[_model_provider(m)] += cost
        for e in recent_exs:
            provider_recent[_model_provider(e.get("model") or "?")] += e.get("cost", 0)

        daily_costs_map = defaultdict(float)
        for e in period_exs:
            daily_costs_map[e["ts"].strftime("%Y-%m-%d")] += e.get("cost", 0)
        max_daily = sorted(daily_costs_map.values())[-1] if daily_costs_map else 0

        high_cost_prompts  = ([e for e in period_exs if e.get("cost", 0) > daily_cost * 0.5]
                               if daily_cost > 0 else [])
        heavy_tool_prompts = [e for e in period_exs
                               if sum(e.get("tools_used", {}).values()) > 30]

        from itertools import groupby
        date_groups = {}
        for e in sorted(period_exs, key=lambda x: x["ts"]):
            date_groups.setdefault(e["ts"].strftime("%Y-%m-%d"), []).append(e)
        one_shot_sessions = sum(1 for exs in date_groups.values() if len(exs) == 1)
        total_sessions = len(date_groups)

        analysis[pname] = {
            "total_cost": total_cost, "daily_cost": daily_cost,
            "monthly_projected": monthly_projected,
            "api_calls": api_calls, "daily_calls": daily_calls,
            "active_days": active_days, "days_span": days_span,
            "models": models, "cache_ratio": cache_ratio,
            "total_output": total_output,
            "total_cache_r": total_cache_r, "total_cache_w": total_cache_w,
            "model_costs": model_costs, "model_calls": model_calls,
            "model_cache": {m: tuple(v) for m, v in model_cache.items()},
            "provider_costs": dict(provider_costs),
            "provider_recent": dict(provider_recent),
            "recent_days": recent_days,
            "max_daily": max_daily,
            "high_cost_prompts": len(high_cost_prompts),
            "heavy_tool_prompts": len(heavy_tool_prompts),
            "one_shot_sessions": one_shot_sessions,
            "total_sessions": total_sessions,
        }

    if not analysis:
        print(f"  {YELLOW}No token data found.{RESET}\n")
        return

    a = list(analysis.values())[-1]
    pname = list(analysis.keys())[-1]

    print(f"  {DIM}{pname} — {a['active_days']} active days / {a['days_span']}{RESET}\n")
    headers = ["Model", "Calls", "Cost", "Avg/day", "Projected/mo", "Cache", "Share"]
    aligns  = ["<", ">", ">", ">", ">", ">", ">"]
    rows = []
    for model in sorted(a["model_costs"], key=lambda m: -a["model_costs"][m]):
        mc = a["model_costs"][model]
        calls = a["model_calls"][model]
        share = mc / a["total_cost"] * 100 if a["total_cost"] else 0
        daily = mc / a["days_span"]
        cr, cw = a["model_cache"].get(model, (0, 0))
        m_cache = f"{cr / (cr + cw) * 100:.0f}%" if (cr + cw) > 0 else "—"
        rows.append([model, str(calls), fmt_cost(mc),
                     f"{fmt_cost(daily)}/d", f"{fmt_cost(daily*30)}/mo",
                     m_cache, f"{share:.0f}%"])
    rows.append([f"{BOLD}TOTAL{RESET}", f"{BOLD}{a['api_calls']}{RESET}",
                 f"{BOLD}{fmt_cost(a['total_cost'])}{RESET}",
                 f"{BOLD}{fmt_cost(a['daily_cost'])}/d{RESET}",
                 f"{BOLD}{fmt_cost(a['monthly_projected'])}/mo{RESET}",
                 f"{a['cache_ratio']*100:.0f}%", ""])
    print_table(headers, rows, aligns)
    print()

    # ─── Plan recommendation, scoped per upstream provider ─────────────
    # Projections use spend over the most recent 30 days of data, so a long
    # historical period doesn't dilute the recommendation.
    print(f"  {BOLD}Plan{RESET} {DIM}(projected from last {a['recent_days']}d of activity){RESET}")
    print(f"  {'─' * 60}")
    provider_recent = a["provider_recent"]
    recent_days = a["recent_days"]
    # Skip Local (no subscription) and providers with negligible spend.
    relevant = sorted(
        ((p, c) for p, c in provider_recent.items()
         if p in ("Anthropic", "OpenAI", "Google", "Other") and c > 0.10),
        key=lambda x: -x[1],
    )
    if not relevant:
        print(f"    {DIM}No billable usage in the recent window "
              f"(local models / zero-cost only).{RESET}\n")
    for provider, recent in relevant:
        mp = recent / recent_days * 30
        if provider == "Anthropic":
            _reco_anthropic(mp)
        elif provider == "OpenAI":
            _reco_openai(mp)
        elif provider == "Google":
            _reco_google(mp)
        else:
            print(f"    {BOLD}{provider}{RESET}: {fmt_cost(mp)}/mo projected")
    print()

    alerts = []
    if a["daily_calls"] > 200:
        alerts.append(f"{BYELLOW}!{RESET}  High API call volume ({a['daily_calls']:.0f}/day) — check for runaway agents")
    if a["cache_ratio"] < 0.5 and (a["total_cache_r"] + a["total_cache_w"]) > 0:
        alerts.append(f"{BYELLOW}!{RESET}  Low cache hit rate ({a['cache_ratio']:.0%}) — short sessions waste cache investment")
    elif a["cache_ratio"] > 0.9:
        alerts.append(f"{GREEN}+{RESET}  Excellent cache hit rate ({a['cache_ratio']:.0%})")
    if a["active_days"] < a["days_span"] * 0.3:
        alerts.append(f"{DIM}i{RESET}  Sporadic usage ({a['active_days']}/{a['days_span']} days) — daily averages may overestimate")
    if a["max_daily"] > a["daily_cost"] * 3 and a["daily_cost"] > 0:
        alerts.append(f"{BYELLOW}!{RESET}  Spiky usage: peak day {fmt_cost(a['max_daily'])} vs avg {fmt_cost(a['daily_cost'])}/day")
    if alerts:
        for al in alerts:
            print(f"    {al}")
        print()

    print(f"  {'━' * 60}")
    print(f"  {BOLD}Optimization Recommendations{RESET}")
    print(f"  {'━' * 60}\n")

    recommendations = []

    if a["total_cost"] > 0:
        sorted_models = sorted(a["model_costs"].items(), key=lambda x: -x[1])
        top_model, top_cost = sorted_models[0]
        top_pct = top_cost / a["total_cost"] * 100
        if top_pct > 80 and top_cost > 5:
            top_price = match_model(top_model)
            if top_price["output"] > 0:
                family_keywords = {
                    "claude": "claude", "gpt": "gpt", "gemini": "gemini",
                    "qwen": "qwen", "llama": "llama", "mistral": "mistral",
                }
                family = next((kw for key, kw in family_keywords.items()
                               if key in top_model.lower()), "")
                best_alt_name = None
                best_alt_ratio = 999.0
                for pkey, pval in PRICING.items():
                    if not family or family not in pkey.lower():
                        continue
                    alt_out = pval.get("output", 0)
                    if alt_out <= 0 or alt_out >= top_price["output"]:
                        continue
                    ratio = top_price["output"] / alt_out
                    if 1.5 <= ratio <= 8 and ratio < best_alt_ratio:
                        best_alt_ratio = ratio
                        best_alt_name = pkey.split("/")[-1] if "/" in pkey else pkey
                if best_alt_name:
                    savings = top_cost * 0.3 * (1 - 1/best_alt_ratio) / a["days_span"] * 30
                    if savings > 3:
                        recommendations.append((
                            "Model selection",
                            f"{top_pct:.0f}% of spend is on {top_model}. {best_alt_name} is {best_alt_ratio:.0f}x cheaper.",
                            [f"Use {best_alt_name} for simple tasks",
                             f"Reserve {top_model} for complex tasks",
                             f"Switching 30% would save ~{fmt_cost(savings)}/mo"],
                        ))

    if a["cache_ratio"] < 0.7 and (a["total_cache_r"] + a["total_cache_w"]) > 100_000:
        one_shot_pct = (a["one_shot_sessions"] / a["total_sessions"] * 100
                        if a["total_sessions"] > 0 else 0)
        items = ["Prefer longer sessions over many short ones (cache builds up over turns)"]
        if one_shot_pct > 30:
            items.append(f"{a['one_shot_sessions']}/{a['total_sessions']} sessions are "
                         f"single-prompt ({one_shot_pct:.0f}%) — each wastes cache warm-up")
        recommendations.append((
            "Cache optimization",
            f"Cache hit rate is {a['cache_ratio']:.0%}.",
            items,
        ))

    if a["heavy_tool_prompts"] > 2 or a["high_cost_prompts"] > 3:
        items = []
        if a["heavy_tool_prompts"] > 0:
            items.append(f"{a['heavy_tool_prompts']} prompts had 30+ tool calls — consider limiting agent turns")
        if a["high_cost_prompts"] > 0:
            items.append(f"{a['high_cost_prompts']} prompts cost more than half a day's average")
        items.append("Break large tasks into smaller prompts with explicit checkpoints")
        recommendations.append(("Guardrails", "Runaway agents detected in your data.", items))

    if a["total_cache_w"] > 5_000_000:
        recommendations.append((
            "Context reduction",
            f"{fmt_tokens(a['total_cache_w'])} cache tokens written — large context footprint.",
            ["Add a project-level instructions file to reduce discovery turns",
             "Exclude generated files, binaries, and dependencies from context",
             "Compress context mid-session instead of starting fresh"],
        ))

    if a["max_daily"] > a["daily_cost"] * 5 and a["daily_cost"] > 1:
        recommendations.append((
            "Spending hygiene",
            f"Peak day ({fmt_cost(a['max_daily'])}) is {a['max_daily']/a['daily_cost']:.0f}x the daily average.",
            ["Set a daily budget alert in your account settings",
             "Avoid launching many parallel agents on the same repo",
             "Run --anomalies to identify the specific runaway prompts"],
        ))

    for title, summary, items in recommendations:
        print(f"  {BOLD}{title}{RESET}")
        print(f"    {DIM}{summary}{RESET}")
        for item in items:
            if item:
                print(f"      - {item}")
        print()

    # ─── Per-project recommendations over the period ───────────────────
    # Skip when a single project is already the whole scope (--project), where
    # the global section above is that project.
    if not project_filter:
        by_proj: dict = defaultdict(list)
        for e in period_exs:
            by_proj[e.get("project") or "unknown"].append(e)
        floor = max(0.25, a["total_cost"] * 0.01)
        projs = sorted(
            ((p, exs) for p, exs in by_proj.items()
             if sum(x.get("cost", 0) for x in exs) >= floor),
            key=lambda pe: -sum(x.get("cost", 0) for x in pe[1]))
        if len(by_proj) > 1 and projs:
            print(f"  {'━' * 60}")
            print(f"  {BOLD}Per-project recommendations{RESET} {DIM}— {pname}{RESET}")
            print(f"  {'━' * 60}\n")
            for proj, exs in projs[:12]:
                header, items = _project_plan_block(proj, exs, a["total_cost"])
                print(f"  {header}")
                if items:
                    for it in items:
                        print(f"      - {it}")
                else:
                    print(f"      {DIM}efficient — no action{RESET}")
                print()
            shown = sum(sum(x.get("cost", 0) for x in exs) for _, exs in projs[:12])
            rest = a["total_cost"] - shown
            if len(projs) > 12 or rest > floor:
                print(f"    {DIM}(smaller projects omitted){RESET}\n")

    print()


# ─── Shared display: activity calendar ────────────────────────────────────

# GitHub-style 5-level intensity ramp (256-color greens, dark → bright).
_ACTIVITY_COLORS = ("\033[38;5;238m", "\033[38;5;22m", "\033[38;5;28m",
                    "\033[38;5;34m", "\033[38;5;40m")
_ACTIVITY_GLYPH = "■"


def _activity_level(count: int, thresholds: list[int]) -> int:
    """Map a daily count to a 0-4 intensity level using precomputed thresholds."""
    if count <= 0:
        return 0
    for i, t in enumerate(thresholds):
        if count <= t:
            return i + 1
    return 4


def show_activity(collect_fn, period_name: str | None = None,
                  tool_filter: str | None = None,
                  project_filter: str | None = None, session_filter: str | None = None):
    """Render a GitHub-style contribution calendar of activity over the period.

    Cells are colored by the number of prompts per day; the summary reports
    total prompts, turns and tokens. Respects --period and --tool.
    """
    print(f"\n{BOLD} Activity Overview{RESET}")
    print(f"{tstamp()}{DIM}  Loading pricing from LiteLLM...{RESET}")
    load_pricing()
    print(f"{tstamp()}{DIM}  Scanning exchanges...{RESET}\n")

    try:
        cutoff, cutoff_end, period_label = resolve_period(period_name)
    except ValueError as e:
        print(f"  {RED}{e}{RESET}\n")
        return

    label = f"  Period: {BOLD}{period_label}{RESET}"
    if tool_filter:
        color = TOOL_COLORS.get(tool_filter, "")
        label += f"  Tool: {color}{BOLD}{tool_filter}{RESET}"
    print(label + "\n")

    from datetime import date as _date, timedelta as _td

    all_exchanges, _ = collect_fn(cutoff, tool_filter, cutoff_end)
    all_exchanges = _filter_exchanges(all_exchanges, project_filter, session_filter)
    all_exchanges = [e for e in all_exchanges if e.get("ts")]
    if not all_exchanges:
        print(f"  {YELLOW}No activity found.{RESET}\n")
        return

    # Per-day aggregation (local date) from the freshly-scanned exchanges.
    day_prompts: dict[str, int] = defaultdict(int)
    day_turns:   dict[str, int] = defaultdict(int)
    day_tokens:  dict[str, int] = defaultdict(int)
    for e in all_exchanges:
        d = e["ts"].astimezone().strftime("%Y-%m-%d")
        tok = e.get("tokens") or {}
        day_prompts[d] += 1
        day_turns[d]   += e.get("num_turns", 0) or 0
        day_tokens[d]  += (tok.get("input", 0) + tok.get("output", 0)
                           + tok.get("cache_read", 0) + tok.get("cache_write", 0))

    # Date range: clamp to the data, but no more than ~53 weeks (GitHub width).
    all_days = sorted(day_prompts)
    first = datetime.strptime(all_days[0], "%Y-%m-%d").date()
    last  = datetime.strptime(all_days[-1], "%Y-%m-%d").date()
    max_span = _td(weeks=53)
    if last - first > max_span:
        first = last - max_span

    # Align the grid to start on a Monday (rows Mon..Sun, columns = weeks).
    grid_start = first - _td(days=first.weekday())
    grid_end   = last + _td(days=(6 - last.weekday()))
    n_weeks = ((grid_end - grid_start).days // 7) + 1

    # Intensity thresholds from the nonzero daily prompt counts (quartiles).
    counts = sorted(c for c in day_prompts.values() if c > 0)
    if counts:
        def q(p):
            return counts[min(len(counts) - 1, int(len(counts) * p))]
        thresholds = [max(1, q(0.25)), max(2, q(0.50)), max(3, q(0.75))]
    else:
        thresholds = [1, 2, 3]

    # Header: a year row above a month row. The year is placed (once, and
    # again whenever it changes) at the column of its first month, so a grid
    # spanning a year boundary isn't ambiguous — without crowding the months.
    width = n_weeks * 2 + 4
    year_row  = [" "] * width
    month_row = [" "] * width
    last_month = None
    last_year = None
    for w in range(n_weeks):
        col_date = grid_start + _td(weeks=w)
        if col_date.month != last_month:
            for i, ch in enumerate(col_date.strftime("%b")):
                if w * 2 + i < width:
                    month_row[w * 2 + i] = ch
            if col_date.year != last_year:
                for i, ch in enumerate(str(col_date.year)):
                    if w * 2 + i < width:
                        year_row[w * 2 + i] = ch
                last_year = col_date.year
            last_month = col_date.month
    print("       " + "".join(year_row).rstrip())
    print("       " + "".join(month_row).rstrip())

    # Day rows.
    day_labels = ["Mon", "   ", "Wed", "   ", "Fri", "   ", "Sun"]
    today = _date.today()
    for dow in range(7):
        cells = []
        for w in range(n_weeks):
            cell_date = grid_start + _td(weeks=w, days=dow)
            if cell_date > today or cell_date > last or cell_date < first:
                cells.append("  ")
                continue
            key = cell_date.strftime("%Y-%m-%d")
            lvl = _activity_level(day_prompts.get(key, 0), thresholds)
            cells.append(f"{_ACTIVITY_COLORS[lvl]}{_ACTIVITY_GLYPH}{RESET} ")
        print(f"  {DIM}{day_labels[dow]}{RESET}  " + "".join(cells))

    # Legend.
    ramp = " ".join(f"{c}{_ACTIVITY_GLYPH}{RESET}" for c in _ACTIVITY_COLORS)
    print(f"\n  {DIM}Less{RESET} {ramp} {DIM}More{RESET}  "
          f"{DIM}(intensity = prompts/day){RESET}")

    # Summary.
    total_prompts = sum(day_prompts.values())
    total_turns   = sum(day_turns.values())
    total_tokens  = sum(day_tokens.values())
    active_days   = len(day_prompts)
    busiest = max(day_prompts.items(), key=lambda kv: kv[1])
    print(f"\n  {BOLD}{total_prompts}{RESET} prompts · {BOLD}{total_turns}{RESET} turns · "
          f"{BOLD}{fmt_tokens(total_tokens)}{RESET} tokens "
          f"over {BOLD}{active_days}{RESET} active day(s)")
    print(f"  {DIM}Busiest day: {busiest[0]} ({busiest[1]} prompts){RESET}")

    # Energy & CO2 estimate (EcoLogits, usage phase) — one-line summary.
    e_mid, g_mid, region = _estimate_total_impact(all_exchanges)
    if e_mid is not None:
        print(f"  {DIM}≈ {e_mid:.1f} kWh · {g_mid:.1f} kg CO₂e "
              f"(usage est., {region} mix — see --impact){RESET}")
    print()


# ─── Shared display: total ─────────────────────────────────────────────────

def show_total(collect_fn, period_name: str | None = None,
               tool_filter: str | None = None,
               project_filter: str | None = None, session_filter: str | None = None):
    """Compact totals: tokens and cost for the selected period/tool, plus the
    actual date span covered by the data and a per-tool breakdown."""
    print(f"\n{BOLD} Total{RESET}")
    print(f"{tstamp()}{DIM}  Loading pricing from LiteLLM...{RESET}")
    load_pricing()
    print(f"{tstamp()}{DIM}  Scanning exchanges...{RESET}\n")

    try:
        cutoff, cutoff_end, period_label = resolve_period(period_name)
    except ValueError as e:
        print(f"  {RED}{e}{RESET}\n")
        return

    all_exchanges, _ = collect_fn(cutoff, tool_filter, cutoff_end)
    all_exchanges = _filter_exchanges(all_exchanges, project_filter, session_filter)
    all_exchanges = [e for e in all_exchanges if e.get("ts")]
    if not all_exchanges:
        print(f"  {YELLOW}No data found.{RESET}\n")
        return

    inp = out = cr = cw = 0
    cost = 0.0
    turns = 0
    per_tool = defaultdict(lambda: {"tokens": 0, "cost": 0.0, "prompts": 0})
    days = set()
    for e in all_exchanges:
        tok = e.get("tokens") or {}
        i = tok.get("input", 0); o = tok.get("output", 0)
        rr = tok.get("cache_read", 0); ww = tok.get("cache_write", 0)
        inp += i; out += o; cr += rr; cw += ww
        c = e.get("cost", 0) or 0
        cost += c
        turns += e.get("num_turns", 0) or 0
        day = e["ts"].astimezone().strftime("%Y-%m-%d")
        days.add(day)
        t = per_tool[e.get("tool", "?")]
        t["tokens"] += i + o + rr + ww
        t["cost"]   += c
        t["prompts"] += 1
        if not t.get("first") or day < t["first"]:
            t["first"] = day
        if not t.get("last") or day > t["last"]:
            t["last"] = day

    total_tokens = inp + out + cr + cw
    prompts = len(all_exchanges)
    first = min(e["ts"] for e in all_exchanges).astimezone().strftime("%Y-%m-%d")
    last  = max(e["ts"] for e in all_exchanges).astimezone().strftime("%Y-%m-%d")

    scope = period_label + (f" · {tool_filter}" if tool_filter else "")

    # Badge: a bordered card with the headline cost + tokens, then details.
    # Keep the text at normal brightness for legibility; only the cost is
    # accented (green) and the headline figures bold.
    inner = [
        f"{BOLD}TOTAL · {scope}{RESET}",
        "",
        f"{BOLD}{GREEN}{fmt_cost(cost)}{RESET}    {BOLD}{fmt_tokens(total_tokens)}{RESET} tokens",
        f"in {fmt_tokens(inp)} · out {fmt_tokens(out)} · "
        f"cache {fmt_tokens(cr)}/{fmt_tokens(cw)}",
        "",
        f"{prompts} prompts · {turns} turns · {len(days)} active day(s)",
        f"{first} → {last}",
    ]
    w = max(len(_strip_ansi(s)) for s in inner)
    print(f"  ╭─{'─' * w}─╮")
    for s in inner:
        pad = " " * (w - len(_strip_ansi(s)))
        print(f"  │ {s}{pad} │")
    print(f"  ╰─{'─' * w}─╯")

    if not tool_filter and len(per_tool) > 1:
        print(f"\n  {DIM}By tool:{RESET}")
        for name, d in sorted(per_tool.items(), key=lambda kv: -kv[1]["cost"]):
            color = TOOL_COLORS.get(name, "")
            cost_str = cost_or_no_token_cell(d)
            span = f"{d.get('first')} → {d.get('last')}"
            print(f"    {color}{name:<12}{RESET} {cost_str:>10}   "
                  f"{DIM}{fmt_tokens(d['tokens']):>7} tokens · {d['prompts']:>4} prompts · "
                  f"{span}{RESET}")
    print()


# ─── Data-retention checks ─────────────────────────────────────────────────
# tokstat can only report what each tool still keeps on disk. Some tools purge
# old local data on a rolling window, so history depth is capped regardless of
# --period. We warn when a tool's retention is NOT effectively "forever" so the
# numbers (and the "since" dates) aren't mistaken for full lifetime usage.

# A retention this long (10 years) is treated as "keeps everything".
_RETENTION_FOREVER_DAYS = 3650


def _claude_retention_days() -> int:
    """Claude Code purges transcripts older than `cleanupPeriodDays`
    (~/.claude/settings.json), defaulting to 30. Return the effective value."""
    days = 30  # Claude Code's built-in default
    try:
        cfg = json.loads((_Path.home() / ".claude" / "settings.json").read_text())
        v = cfg.get("cleanupPeriodDays")
        if isinstance(v, (int, float)) and v > 0:
            days = int(v)
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return days


def retention_alerts(tools) -> list[str]:
    """Return warning lines for any present tool whose local data is NOT
    retained ~forever. `tools` is an iterable of tool display names.

    Only tools with a known, finite retention window are flagged; tools that
    keep everything (e.g. Codex session rollouts, which are never auto-pruned)
    and tools with no known pruning mechanism produce no alert."""
    tset = set(tools)
    alerts: list[str] = []
    if "Claude Code" in tset:
        days = _claude_retention_days()
        if days < _RETENTION_FOREVER_DAYS:
            alerts.append(
                f"Claude Code keeps only the last {days} days of transcripts "
                f"(cleanupPeriodDays) — older sessions are purged and "
                f"unrecoverable. Raise it in ~/.claude/settings.json to keep "
                f"full history."
            )
    # Codex: ~/.codex/sessions/ rollouts have no retention setting and are not
    # auto-pruned → effectively forever, so no alert.
    return alerts


def print_retention_alerts(tools) -> None:
    """Print a retention warning block for the given tools, if any apply."""
    alerts = retention_alerts(tools)
    for msg in alerts:
        print(f"  {YELLOW}⚠ Retention: {msg}{RESET}")
    if alerts:
        print()


# ─── Shared display: environmental impact ─────────────────────────────────

# Electricity-mix GWP presets (kgCO2eq/kWh) and a config override.
_IMPACT_MIX_PRESETS = {
    "world": 0.418, "france": 0.056, "eu": 0.250, "europe": 0.250,
    "us": 0.369, "usa": 0.369, "green": 0.040,
}
_IMPACT_CONFIG = _Path.home() / ".config" / "tokstat" / "impact.json"


def _coerce_factor(v):
    """Coerce a config value to a (lo, hi) factor tuple, or None if invalid.
    Accepts a scalar (→ (v, v)) or a 2-item [lo, hi] list."""
    if isinstance(v, (int, float)):
        return (float(v), float(v))
    if isinstance(v, (list, tuple)) and len(v) == 2 \
            and all(isinstance(x, (int, float)) for x in v):
        lo, hi = float(v[0]), float(v[1])
        return (min(lo, hi), max(lo, hi))
    return None


def _load_impact_config(region_override: str | None = None):
    """Return (pue, mix_gwp, region_label). Config keys: 'region' (preset) or
    'electricity_mix_gwp' (explicit), optional 'pue', and optional
    'prefill_factor' / 'cache_read_factor' (scalar or [lo, hi]) which override
    the EcoLogits prefill/cache energy multipliers. A region_override takes
    precedence over the config file."""
    import tokstat._ecologits as _eco
    pue, mix, region = _eco.DEFAULT_PUE, _eco.DEFAULT_MIX_GWP, "world"
    try:
        cfg = json.loads(_IMPACT_CONFIG.read_text())
    except (OSError, json.JSONDecodeError):
        cfg = {}
    if isinstance(cfg.get("pue"), (int, float)):
        pue = float(cfg["pue"])
    # Prefill / cache energy factors: applied to the _ecologits module globals
    # that impact_for() reads, so all call sites pick up the override.
    pf = _coerce_factor(cfg.get("prefill_factor"))
    if pf:
        _eco.PREFILL_FACTOR = pf
    cf = _coerce_factor(cfg.get("cache_read_factor"))
    if cf:
        _eco.CACHE_READ_FACTOR = cf
    if isinstance(cfg.get("electricity_mix_gwp"), (int, float)):
        mix = float(cfg["electricity_mix_gwp"]); region = "custom"
    elif isinstance(cfg.get("region"), str):
        r = cfg["region"].lower().strip()
        if r in _IMPACT_MIX_PRESETS:
            mix = _IMPACT_MIX_PRESETS[r]; region = r
    if region_override:
        r = region_override.lower().strip()
        if r in _IMPACT_MIX_PRESETS:
            mix = _IMPACT_MIX_PRESETS[r]; region = r
        else:
            try:
                mix = float(region_override); region = "custom"
            except ValueError:
                valid = ", ".join(sorted(_IMPACT_MIX_PRESETS))
                print(f"  {YELLOW}Unknown region '{region_override}'. "
                      f"Using '{region}'. Available: {valid}{RESET}")
    return pue, mix, region


def _estimate_total_impact(exchanges, region: str | None = None):
    """Return (energy_mid_kWh, gwp_mid_kgCO2e, region_label) for the given
    exchanges using EcoLogits, or (None, None, region) if nothing matched.
    Midpoint of the min/max range. Used by --activity for a one-line summary."""
    from tokstat._ecologits import impact_for
    pue, mix_gwp, region_label = _load_impact_config(region)
    # per model: [output, prefill (input + cache_write), cache_read]
    tok_by_model: dict[str, list] = defaultdict(lambda: [0, 0, 0])
    for e in exchanges:
        tok = e.get("tokens") or {}
        agg = tok_by_model[e.get("model") or "?"]
        agg[0] += tok.get("output", 0) or 0
        agg[1] += (tok.get("input", 0) or 0) + (tok.get("cache_write", 0) or 0)
        agg[2] += tok.get("cache_read", 0) or 0
    e_lo = e_hi = g_lo = g_hi = 0.0
    matched = False
    for model, (out, prefill, cread) in tok_by_model.items():
        if out <= 0 and prefill <= 0 and cread <= 0:
            continue
        imp = impact_for(model, out, prefill, cread, pue=pue, mix_gwp=mix_gwp)
        if not imp:
            continue
        matched = True
        e_lo += imp["energy"][0]; e_hi += imp["energy"][1]
        g_lo += imp["gwp"][0];    g_hi += imp["gwp"][1]
    if not matched:
        return None, None, region_label
    return (e_lo + e_hi) / 2, (g_lo + g_hi) / 2, region_label


def show_impact(collect_fn, period_name: str | None = None,
                tool_filter: str | None = None, region: str | None = None,
                project_filter: str | None = None,
                session_filter: str | None = None):
    """Estimate the energy and CO2 (usage phase) of the observed activity,
    using the EcoLogits methodology and model database. Order-of-magnitude.
    `region` (e.g. eu/world/france) overrides the configured electricity mix.
    `project_filter` narrows to one project (substring on the repo path);
    `session_filter` to one session (id or short handle)."""
    from tokstat._ecologits import impact_for, load_ecologits_db

    print(f"\n{BOLD} Environmental Impact{RESET}  {DIM}(usage phase, EcoLogits){RESET}")
    print(f"{DIM}  Loading model database (EcoLogits)...{RESET}")
    load_ecologits_db()
    print(f"{tstamp()}{DIM}  Scanning exchanges...{RESET}\n")

    try:
        cutoff, cutoff_end, period_label = resolve_period(period_name)
    except ValueError as e:
        print(f"  {RED}{e}{RESET}\n")
        return

    all_exchanges, _ = collect_fn(cutoff, tool_filter, cutoff_end)
    all_exchanges = [e for e in all_exchanges if e.get("ts")]
    if project_filter:
        all_exchanges = [e for e in all_exchanges
                         if project_matches(e.get("project"), project_filter)]
    if session_filter:
        all_exchanges = [e for e in all_exchanges
                         if session_matches(e.get("session_id"), session_filter)]
    if not all_exchanges:
        print(f"  {YELLOW}No data found.{RESET}\n")
        return

    pue, mix_gwp, region = _load_impact_config(region)

    # Aggregate output tokens per (tool, model); track each tool's full data
    # span and which tools carry each model.
    # per (tool, model): [output, prefill (input + cache_write), cache_read]
    out_by_tool_model: dict[tuple, list] = defaultdict(lambda: [0, 0, 0])
    tool_span: dict[str, list] = {}
    model_tools: dict[str, set] = defaultdict(set)
    for e in all_exchanges:
        tok = e.get("tokens") or {}
        tool = e.get("tool", "?")
        model = e.get("model") or "?"
        agg3 = out_by_tool_model[(tool, model)]
        agg3[0] += tok.get("output", 0) or 0
        agg3[1] += (tok.get("input", 0) or 0) + (tok.get("cache_write", 0) or 0)
        agg3[2] += tok.get("cache_read", 0) or 0
        model_tools[model].add(tool)
        day = e["ts"].astimezone().strftime("%Y-%m-%d")
        s = tool_span.setdefault(tool, [day, day])
        if day < s[0]: s[0] = day
        if day > s[1]: s[1] = day

    def _model_measurable_span(model: str) -> list:
        # A model's measurable period = the union of the data spans of every
        # tool that carries it (each tool's traces define what's measurable).
        firsts = [tool_span[t][0] for t in model_tools.get(model, ()) if t in tool_span]
        lasts  = [tool_span[t][1] for t in model_tools.get(model, ()) if t in tool_span]
        return [min(firsts), max(lasts)] if firsts else ["?", "?"]

    e_lo = e_hi = g_lo = g_hi = 0.0
    ed_mid = 0.0                    # decode-only energy (for frugality verdict)
    covered_out = total_out = 0
    matched_any = False
    _zero = lambda: {"e_lo": 0.0, "e_hi": 0.0, "g_lo": 0.0, "g_hi": 0.0,
                     "out": 0, "covered": 0, "matched": False}
    per_tool: dict[str, dict] = defaultdict(_zero)
    per_model: dict[str, dict] = defaultdict(_zero)
    for (tool, model), (out, prefill, cread) in out_by_tool_model.items():
        if out <= 0 and prefill <= 0 and cread <= 0:
            continue
        total_out += out
        pt, pm = per_tool[tool], per_model[model]
        pt["out"] += out; pm["out"] += out
        # Total energy includes the prefill/context term (input + cache).
        imp = impact_for(model, out, prefill, cread, pue=pue, mix_gwp=mix_gwp)
        if not imp:
            continue
        # A model "matched" if it resolved and produced energy — regardless of
        # whether this exchange had output tokens (prefill/cache alone counts).
        matched_any = True
        covered_out += out
        for agg in (pt, pm):
            agg["matched"] = True
            agg["covered"] += out
            agg["e_lo"] += imp["energy"][0]; agg["e_hi"] += imp["energy"][1]
            agg["g_lo"] += imp["gwp"][0];    agg["g_hi"] += imp["gwp"][1]
        e_lo += imp["energy"][0]; e_hi += imp["energy"][1]
        g_lo += imp["gwp"][0];    g_hi += imp["gwp"][1]
        # Decode-only energy drives the frugality verdict so the mascot grades
        # the model mix (context-independent), not how much context you feed.
        imp_d = impact_for(model, out, pue=pue, mix_gwp=mix_gwp)
        if imp_d:
            ed_mid += (imp_d["energy"][0] + imp_d["energy"][1]) / 2

    if not matched_any:
        print(f"  {YELLOW}No models matched the EcoLogits database.{RESET}\n")
        return

    scope = period_label + (f" · {tool_filter}" if tool_filter else "")
    e_mid = (e_lo + e_hi) / 2
    g_mid = (g_lo + g_hi) / 2
    car_km = g_mid / 0.12           # ~120 gCO2/km petrol car
    charges = e_mid / 0.012         # ~12 Wh per smartphone charge

    # Uncertainty as a single ± percentage (range symmetric around midpoint).
    pct = (e_hi - e_mid) / e_mid * 100 if e_mid else 0
    avg_frug = ed_mid * 1e6 / covered_out if covered_out else 0  # Wh / 1k out tok (decode)

    # Mascot animal by frugality (model-mix weight) — comparable across users.
    # Anchors (Wh/1k out, via EcoLogits): small models (haiku/mini) ~0.1,
    # mid-tier (sonnet/gpt-4o) ~2, current frontier (opus-4-7/4-8, gpt-5.x) ~5-6,
    # legacy dense giants (opus-4-1, gemini-2.5-pro) ~25. A mostly-Opus diet
    # reads "heavy"; "very heavy" is the old dense-600B-class tier.
    for thr, emoji, word in ((1, "🐜", "very light"), (2.5, "🦥", "frugal"),
                             (4, "🦊", "moderate"), (10, "🐘", "heavy"),
                             (float("inf"), "🦣", "very heavy")):
        if avg_frug < thr:
            animal, level = emoji, word
            break
    # Trend: split the window in half and compare total energy.
    days_sorted = sorted(e["ts"].astimezone().date() for e in all_exchanges)
    mid_date = days_sorted[0] + (days_sorted[-1] - days_sorted[0]) / 2
    fh = [e for e in all_exchanges if e["ts"].astimezone().date() <= mid_date]
    sh = [e for e in all_exchanges if e["ts"].astimezone().date() > mid_date]
    eh1 = _estimate_total_impact(fh, region)[0] if fh else None
    eh2 = _estimate_total_impact(sh, region)[0] if sh else None
    if eh1 and eh2:
        r = eh2 / eh1
        tp = (r - 1) * 100
        # Quote a % only in a sane range; past a ~5x swing the baseline is too
        # small for a percentage to mean anything (e.g. adoption ramp over
        # --period all), so describe the direction instead of a giant number.
        if r >= 5:     arrow = f"{BRED}↗ ramping up{RESET}"
        elif tp > 10:  arrow = f"{BRED}↗ growing (+{tp:.0f}%){RESET}"
        elif r <= 0.2: arrow = f"{GREEN}↘ winding down{RESET}"
        elif tp < -10: arrow = f"{GREEN}↘ shrinking ({tp:.0f}%){RESET}"
        else:          arrow = f"{DIM}→ stable{RESET}"
    else:
        arrow = f"{DIM}n/a{RESET}"

    def _w(s):  # visible width, counting emoji as 2 cells
        return len(_strip_ansi(s)) + sum(1 for c in s if ord(c) >= 0x1F000)

    inner = [
        f"{BOLD}ENERGY & CO₂ · {scope}{RESET}",
        "",
        f"{animal}  {BOLD}{GREEN}~{e_mid:.1f} kWh{RESET}  ·  "
        f"{BOLD}~{g_mid:.1f} kg CO₂e{RESET}   {BOLD}{level}{RESET}",
        f"{DIM}± {pct:.0f}% · {avg_frug:.1f} Wh/1k · trend {RESET}{arrow}",
        "",
        f"≈ {car_km:.0f} km by car · {charges:.0f} phone charges",
        f"{DIM}mix: {region} ({mix_gwp:.3f} kgCO₂e/kWh) · PUE {pue}{RESET}",
    ]
    w = max(_w(s) for s in inner)
    print(f"  ╭─{'─' * w}─╮")
    for s in inner:
        print(f"  │ {s}{' ' * (w - _w(s))} │")
    print(f"  ╰─{'─' * w}─╯")

    # ─── Trend over time (granularity adapts to the period span) ──────────
    from datetime import timedelta as _td2
    span_days = (days_sorted[-1] - days_sorted[0]).days
    if span_days <= 31:
        gran, gran_label = "day", "day"
    elif span_days <= 182:
        gran, gran_label = "week", "week"
    else:
        gran, gran_label = "month", "month"

    def _bucket(d):
        if gran == "day":
            return d.isoformat()
        if gran == "week":
            return (d - _td2(days=d.weekday())).isoformat()
        return d.strftime("%Y-%m")

    # per bucket, per model: [output, prefill (input + cache_write), cache_read]
    bucket_out: dict[str, dict] = defaultdict(lambda: defaultdict(lambda: [0, 0, 0]))
    bucket_tokens: dict[str, int] = defaultdict(int)   # total tokens per bucket
    for e in all_exchanges:
        tok = e.get("tokens") or {}
        bk = _bucket(e["ts"].astimezone().date())
        bucket_tokens[bk] += (tok.get("input", 0) + tok.get("output", 0)
                              + tok.get("cache_read", 0) + tok.get("cache_write", 0))
        agg3 = bucket_out[bk][e.get("model") or "?"]
        agg3[0] += tok.get("output", 0) or 0
        agg3[1] += (tok.get("input", 0) or 0) + (tok.get("cache_write", 0) or 0)
        agg3[2] += tok.get("cache_read", 0) or 0

    if len(bucket_out) > 1:
        # Per bucket: energy/CO₂ include prefill (consistent with the headline);
        # frugality (Wh/1k) stays decode-only (consistent with the verdict).
        series = []
        for bkey in sorted(bucket_out):
            be_lo = be_hi = bg_lo = bg_hi = bed_mid = 0.0
            bout = 0
            for model, (out, prefill, cread) in bucket_out[bkey].items():
                imp = impact_for(model, out, prefill, cread, pue=pue, mix_gwp=mix_gwp)
                if not imp:
                    continue
                be_lo += imp["energy"][0]; be_hi += imp["energy"][1]
                bg_lo += imp["gwp"][0];    bg_hi += imp["gwp"][1]
                bout += out
                imp_d = impact_for(model, out, pue=pue, mix_gwp=mix_gwp)
                if imp_d:
                    bed_mid += (imp_d["energy"][0] + imp_d["energy"][1]) / 2
            if bout <= 0:
                continue
            bem = (be_lo + be_hi) / 2
            series.append({
                "bucket": bkey, "tokens": bucket_tokens.get(bkey, 0),
                "energy": bem, "gwp": (bg_lo + bg_hi) / 2,
                "wh_1k": bed_mid * 1e6 / bout,    # frugality: decode Wh / 1k out tok
            })

        def _delta(cur, prev):
            # colored "±X%" vs previous bucket; less = greener (better).
            if prev is None or prev == 0:
                return f"{DIM}    —{RESET}"
            pc = (cur - prev) / prev * 100
            color = GREEN if pc < 0 else (BYELLOW if pc < 25 else BRED)
            return f"{color}{pc:+4.0f}%{RESET}"

        print(f"\n  {DIM}Trend (per {gran_label}) — Δ vs previous {gran_label}:{RESET}")
        print(f"    {DIM}{'bucket':<11}{'tokens':>8}{'energy':>9}{'Δ':>6}   "
              f"{'CO₂e':>8}   {'Wh/1k':>6}{'Δ':>6}{RESET}")
        prev_e = prev_f = None
        for s in series:
            de = _delta(s["energy"], prev_e)
            df = _delta(s["wh_1k"], prev_f)
            print(f"    {s['bucket']:<11}{fmt_tokens(s['tokens']):>8}"
                  f"{s['energy']:>6.2f}kWh {de}   "
                  f"{s['gwp']:>6.2f}kg   {s['wh_1k']:>5.1f} {df}")
            prev_e, prev_f = s["energy"], s["wh_1k"]

        # ─── Narrative analysis (first half vs second half of the series) ──
        if len(series) >= 4:
            half = len(series) // 2
            def _avg(seq, key):
                vals = [x[key] for x in seq]
                return sum(vals) / len(vals) if vals else 0.0
            e1, e2 = _avg(series[:half], "energy"), _avg(series[half:], "energy")
            f1, f2 = _avg(series[:half], "wh_1k"),  _avg(series[half:], "wh_1k")

            def _word(cur, prev):
                # Beyond a ~5x swing the baseline is too small to quote a %,
                # so describe the direction (avoids "rose 15036%").
                if prev <= 0:
                    return f"{DIM}held roughly steady{RESET}"
                r = cur / prev
                p = (r - 1) * 100
                if r >= 5:    return f"{BRED}rose sharply{RESET}"
                if p > 10:    return f"{BRED}rose {p:.0f}%{RESET}"
                if r <= 0.2:  return f"{GREEN}dropped sharply{RESET}"
                if p < -10:   return f"{GREEN}fell {abs(p):.0f}%{RESET}"
                return f"{DIM}held roughly steady{RESET}"

            pf = (f2 - f1) / f1 * 100 if f1 else 0
            if f1 > 0 and f2 / f1 >= 5:
                frug = f"{BRED}worsened sharply{RESET} (much heavier model mix)"
            elif pf > 10:
                frug = f"{BRED}worsened {pf:.0f}%{RESET} (heavier model mix)"
            elif f1 > 0 and f2 / f1 <= 0.2:
                frug = f"{GREEN}improved sharply{RESET} (much lighter model mix)"
            elif pf < -10:
                frug = f"{GREEN}improved {abs(pf):.0f}%{RESET} (lighter model mix)"
            else:
                frug = f"{DIM}stayed flat{RESET} (similar model mix)"

            print(f"\n  {BOLD}Analysis{RESET} {DIM}(first vs second half of the period){RESET}")
            print(f"    • Electricity use {_word(e2, e1)} "
                  f"({e1:.2f} → {e2:.2f} kWh per {gran_label}).")
            print(f"    • CO₂ followed the same path — {BOLD}~{g_mid:.1f} kg CO₂e{RESET} "
                  f"total over the window.")
            print(f"    • Frugality {frug}: "
                  f"{f1:.1f} → {f2:.1f} Wh per 1k output tokens.")

    def _metric(agg):
        if not agg["matched"]:
            return f"{DIM}not in EcoLogits DB{RESET}"
        em = (agg["e_lo"] + agg["e_hi"]) / 2
        gm = (agg["g_lo"] + agg["g_hi"]) / 2
        return f"{em:>6.2f} kWh · {gm:>6.2f} kg CO₂e"

    print(f"\n  {DIM}By tool (data span used):{RESET}")
    for tool, pt in sorted(per_tool.items(), key=lambda kv: -((kv[1]['g_lo']+kv[1]['g_hi'])/2)):
        color = TOOL_COLORS.get(tool, "")
        span = " → ".join(tool_span.get(tool, ["?", "?"]))
        print(f"    {color}{tool:<12}{RESET} {_metric(pt)}   {DIM}{span}{RESET}")

    print(f"\n  {DIM}By model (measurable span):{RESET}")
    for model, pm in sorted(per_model.items(), key=lambda kv: -((kv[1]['g_lo']+kv[1]['g_hi'])/2))[:15]:
        span = " → ".join(_model_measurable_span(model))
        print(f"    {model:<28} {_metric(pm)}   {DIM}{span}{RESET}")

    # ─── By workspace (heaviest projects) ─────────────────────────────────
    # Group by normalized project (the repo/dir the work ran in), summing the
    # same prefill-inclusive energy/CO₂. Distinct sessions per workspace are
    # counted so a heavy repo with many conversations stands out.
    wks: dict[str, dict] = defaultdict(lambda: {
        "models": defaultdict(lambda: [0, 0, 0]), "tokens": 0,
        "sessions": set(), "first": None, "last": None, "n": 0})
    for e in all_exchanges:
        proj = normalize_project(e.get("project")) if e.get("project") else "unknown"
        tok = e.get("tokens") or {}
        w = wks[proj]
        m = w["models"][e.get("model") or "?"]
        m[0] += tok.get("output", 0) or 0
        m[1] += (tok.get("input", 0) or 0) + (tok.get("cache_write", 0) or 0)
        m[2] += tok.get("cache_read", 0) or 0
        w["tokens"] += (tok.get("input", 0) + tok.get("output", 0)
                        + tok.get("cache_read", 0) + tok.get("cache_write", 0))
        if e.get("session_id"):
            w["sessions"].add(e["session_id"])
        d = e["ts"].astimezone()
        if w["first"] is None or d < w["first"]: w["first"] = d
        if w["last"] is None or d > w["last"]:  w["last"] = d
        w["n"] += 1

    wrows = []
    for proj, w in wks.items():
        we_lo = we_hi = wg_lo = wg_hi = 0.0
        for model, (out, prefill, cread) in w["models"].items():
            imp = impact_for(model, out, prefill, cread, pue=pue, mix_gwp=mix_gwp)
            if not imp:
                continue
            we_lo += imp["energy"][0]; we_hi += imp["energy"][1]
            wg_lo += imp["gwp"][0];    wg_hi += imp["gwp"][1]
        gm = (wg_lo + wg_hi) / 2
        if gm <= 0:
            continue
        wrows.append({"proj": proj, "e": (we_lo + we_hi) / 2, "g": gm,
                      "tokens": w["tokens"], "sessions": len(w["sessions"]),
                      "first": w["first"], "last": w["last"], "n": w["n"]})
    wrows.sort(key=lambda r: -r["g"])
    wshown = wrows[:15]
    if wshown:
        print(f"\n  {DIM}By workspace (heaviest projects):{RESET}")
        for r in wshown:
            when = r["first"].strftime("%Y-%m-%d")
            if r["last"].date() != r["first"].date():
                when += "→" + r["last"].strftime("%m-%d")
            name = r["proj"] if len(r["proj"]) <= 24 else "…" + r["proj"][-23:]
            sess = f"{r['sessions']} sess" if r["sessions"] else f"{r['n']} ex"
            print(f"    {name:<24} {r['e']:>6.2f} kWh · {r['g']:>6.2f} kg CO₂e"
                  f"   {DIM}{fmt_tokens(r['tokens']):>6} tok · {sess} · {when}{RESET}")
        if len(wrows) > len(wshown):
            rest_g = sum(r["g"] for r in wrows[len(wshown):])
            print(f"    {DIM}… +{len(wrows) - len(wshown)} more workspaces "
                  f"(~{rest_g:.2f} kg CO₂e){RESET}")

    # ─── By session (heaviest conversations) ──────────────────────────────
    # A "session" is one source transcript, tagged as session_id at collection.
    # Same energy/CO₂ method as the headline (prefill included), grouped per
    # conversation instead of per day — the companion to the Trend table.
    sess: dict[str, dict] = defaultdict(lambda: {
        "models": defaultdict(lambda: [0, 0, 0]), "tokens": 0,
        "tool": "?", "project": None, "first": None, "last": None, "n": 0})
    have_sid = False
    for e in all_exchanges:
        sid = e.get("session_id")
        if not sid:
            continue
        have_sid = True
        tok = e.get("tokens") or {}
        s = sess[sid]
        m = s["models"][e.get("model") or "?"]
        m[0] += tok.get("output", 0) or 0
        m[1] += (tok.get("input", 0) or 0) + (tok.get("cache_write", 0) or 0)
        m[2] += tok.get("cache_read", 0) or 0
        s["tokens"] += (tok.get("input", 0) + tok.get("output", 0)
                        + tok.get("cache_read", 0) + tok.get("cache_write", 0))
        s["tool"] = e.get("tool", s["tool"])
        if not s["project"] and e.get("project"):
            s["project"] = e.get("project")
        d = e["ts"].astimezone()
        if s["first"] is None or d < s["first"]: s["first"] = d
        if s["last"] is None or d > s["last"]:  s["last"] = d
        s["n"] += 1

    if have_sid:
        rows = []
        for sid, s in sess.items():
            se_lo = se_hi = sg_lo = sg_hi = 0.0
            for model, (out, prefill, cread) in s["models"].items():
                imp = impact_for(model, out, prefill, cread, pue=pue, mix_gwp=mix_gwp)
                if not imp:
                    continue
                se_lo += imp["energy"][0]; se_hi += imp["energy"][1]
                sg_lo += imp["gwp"][0];    sg_hi += imp["gwp"][1]
            gm = (sg_lo + sg_hi) / 2
            if gm <= 0:
                continue
            rows.append({"sid": sid, "e": (se_lo + se_hi) / 2, "g": gm,
                         "tokens": s["tokens"], "tool": s["tool"],
                         "project": s["project"], "first": s["first"],
                         "last": s["last"], "n": s["n"]})
        def _short_sid(sid):
            # A recognizable 8-char handle. Claude/Cursor session ids ARE UUIDs;
            # Codex rollouts embed one after an ISO timestamp — pull the UUID's
            # leading block so the handle is distinguishing, not "rollout-".
            s = str(sid)
            m = re.search(r"[0-9a-f]{8}-[0-9a-f]{4}", s, re.IGNORECASE)
            if m:
                return m.group(0)[:8]
            s = s.rsplit("-", 1)[-1] if "-" in s else s
            return s[-8:] if len(s) > 8 else s

        rows.sort(key=lambda r: -r["g"])
        shown = rows[:15]
        if shown:
            print(f"\n  {DIM}By session (heaviest conversations):{RESET}")
            for r in shown:
                when = r["first"].strftime("%Y-%m-%d")
                if r["last"].date() != r["first"].date():
                    when += "→" + r["last"].strftime("%m-%d")
                # Actual working directory, not the git-repo-root collapse.
                proj = shorten_path(r["project"], 40) if r["project"] else "?"
                color = TOOL_COLORS.get(r["tool"], "")
                sid_short = f"{_short_sid(r['sid']):<8}"
                print(f"    {color}{sid_short}{RESET} {r['e']:>6.2f} kWh · "
                      f"{r['g']:>6.2f} kg CO₂e   {DIM}{fmt_tokens(r['tokens']):>6} tok · "
                      f"{r['n']:>3} ex · {when} · {proj}{RESET}")
            if len(rows) > len(shown):
                rest_g = sum(r["g"] for r in rows[len(shown):])
                print(f"    {DIM}… +{len(rows) - len(shown)} more sessions "
                      f"(~{rest_g:.2f} kg CO₂e){RESET}")

    if covered_out < total_out:
        miss = (total_out - covered_out) / total_out * 100
        print(f"\n  {DIM}⚠ {miss:.0f}% of output tokens are from models not in the "
              f"EcoLogits DB (excluded).{RESET}")
    print(f"  {DIM}⚠ Usage phase only (excludes hardware manufacturing). "
          f"Order-of-magnitude estimate.{RESET}\n")


# ─── Shared display: export ───────────────────────────────────────────────

def export_conversations(collect_fn, output_path: str,
                         period_name: str | None = None,
                         tool_filter: str | None = None,
                         project_filter: str | None = None,
                         session_filter: str | None = None):
    """Export all conversations to a JSON file. `project_filter` narrows to one
    project (substring on the repo path); `session_filter` to one session (id
    or short handle)."""
    print(f"\n{BOLD} Exporting conversations{RESET}")
    print(f"{tstamp()}{DIM}  Scanning transcripts...{RESET}\n")
    load_pricing()   # so per-exchange cost is computed (not left at 0)

    try:
        cutoff, cutoff_end, period_label = resolve_period(period_name)
    except ValueError as e:
        print(f"  {RED}{e}{RESET}\n")
        return
    label = f"  Period: {BOLD}{period_label}{RESET}"
    if tool_filter:
        color = TOOL_COLORS.get(tool_filter, "")
        label += f"  Tool: {color}{BOLD}{tool_filter}{RESET}"
    if project_filter:
        label += f"  Project: {BOLD}{project_filter}{RESET}"
    if session_filter:
        label += f"  Session: {BOLD}{session_filter}{RESET}"
    print(label + "\n")

    all_exchanges, tool_counts = collect_fn(cutoff, tool_filter, cutoff_end)
    if project_filter:
        all_exchanges = [e for e in all_exchanges
                         if project_matches(e.get("project"), project_filter)]
    if session_filter:
        all_exchanges = [e for e in all_exchanges
                         if session_matches(e.get("session_id"), session_filter)]
    if project_filter or session_filter:
        tool_counts = defaultdict(int)
        for e in all_exchanges:
            tool_counts[e.get("tool", "?")] += 1
    if not all_exchanges:
        print(f"  {YELLOW}No conversation data found.{RESET}\n")
        return

    for tool_name, count in sorted(tool_counts.items(), key=lambda x: -x[1]):
        color = TOOL_COLORS.get(tool_name, "")
        print(f"  {color}●{RESET} {tool_name:<12} {count:>5} exchanges")

    all_exchanges.sort(key=lambda e: e["ts"] or datetime.min.replace(tzinfo=timezone.utc))
    _warm_worktree_cache(set(e.get("project") or "unknown" for e in all_exchanges))

    export = []
    for ex in all_exchanges:
        cwd = ex.get("project")
        entry = {
            "tool":      ex.get("tool", "?"),
            "model":     ex.get("model"),
            "session":   ex.get("session_id"),
            "cwd":       cwd,
            "worktree":  normalize_project(cwd) if cwd else None,
            "timestamp": ex["ts"].isoformat() if ex["ts"] else None,
            "user":      ex["user_text"],
            "assistant": ex["assistant_texts"],
            "turns":     ex.get("num_turns", 0),
        }
        tok = ex.get("tokens") or {}
        if tok:
            entry["tokens"] = {k: tok.get(k, 0) for k in
                               ("input", "output", "cache_read", "cache_write")}
        if ex.get("cost") is not None:
            entry["cost"] = round(ex["cost"], 4)
        if ex.get("duration_s") is not None:
            entry["duration_s"] = round(ex["duration_s"], 1)
            out = tok.get("output", 0) or 0
            if ex["duration_s"] > 0 and out:   # end-to-end throughput (floor)
                entry["speed_tps"] = round(out / ex["duration_s"], 1)
        if ex.get("ttft_s") is not None:       # latency to first assistant token
            entry["ttft_s"] = round(ex["ttft_s"], 2)
        if ex.get("context_peak"):
            entry["context_tokens"] = ex["context_peak"]
        if ex.get("context_growth"):
            entry["context_growth"] = ex["context_growth"]
        if ex.get("context_sections"):     # context added this exchange, by section
            entry["context_added"] = ex.get("context_added", 0)
            entry["context_sections"] = {lbl: tk for lbl, tk in ex["context_sections"]}
        if ex.get("compactions"):
            entry["compactions"] = ex["compactions"]
        if ex.get("tools_used"):
            entry["tools_used"] = dict(ex["tools_used"])
        if ex.get("tool_errors"):
            entry["tool_errors"] = ex["tool_errors"]
        export.append(entry)

    out = Path(output_path)
    out.write_text(json.dumps(export, ensure_ascii=False, indent=2))
    size_kb = out.stat().st_size / 1024
    first_ts = next((e["timestamp"] for e in export if e["timestamp"]), "?")
    last_ts  = next((e["timestamp"] for e in reversed(export) if e["timestamp"]), "?")

    print(f"\n  {BOLD}{len(export)}{RESET} exchanges exported to {BOLD}{output_path}{RESET}")
    print(f"  {DIM}{size_kb:.0f} KB — {first_ts[:10]} to {last_ts[:10]}{RESET}\n")


# ─── Update checker ──────────────────────────────────────────────────────

_UPDATE_CACHE = Path.home() / ".cache" / "token-usage" / "update_check.json"


def _version_tuple(v: str) -> tuple:
    try:
        return tuple(int(x) for x in v.split("."))
    except (ValueError, AttributeError):
        return (0,)


def check_for_update(current_version: str) -> str | None:
    """Check PyPI for a newer version of tokstat. Returns the latest version
    string if an update is available, or None. Cached for 24 hours."""
    try:
        # Try cache first
        if _UPDATE_CACHE.exists():
            age = datetime.now() - datetime.fromtimestamp(_UPDATE_CACHE.stat().st_mtime)
            if age < timedelta(hours=24):
                data = json.loads(_UPDATE_CACHE.read_text())
                latest = data.get("latest", current_version)
                return latest if _version_tuple(latest) > _version_tuple(current_version) else None

        # Query PyPI
        req = urllib.request.Request(
            "https://pypi.org/pypi/tokstat/json",
            headers={"User-Agent": f"tokstat/{current_version}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            latest = json.loads(resp.read().decode())["info"]["version"]
        _UPDATE_CACHE.parent.mkdir(parents=True, exist_ok=True)
        _UPDATE_CACHE.write_text(json.dumps({"latest": latest}))
        return latest if _version_tuple(latest) > _version_tuple(current_version) else None
    except Exception:
        return None


def print_update_notice(current_version: str) -> None:
    """Print an update notice if a newer version is available on PyPI."""
    latest = check_for_update(current_version)
    if latest:
        print(f"\n  {BYELLOW}┌─ Update available: {current_version} → {latest}{RESET}")
        print(f"  {BYELLOW}└─ Run: pip install --upgrade tokstat{RESET}\n")


# ─── Arg parsing helpers ──────────────────────────────────────────────────

def _parse_region(args: list[str]) -> str | None:
    """Electricity-mix region for --impact, given positionally as
    `--impact <region>`; returns None → defaults to world."""
    if "--impact" in args:
        idx = args.index("--impact")
        if idx + 1 < len(args) and not args[idx + 1].startswith("-"):
            return args[idx + 1]
    return None


_PERIOD_UNITS = ("hour", "hours", "day", "days", "week", "weeks",
                 "month", "months", "year", "years")


def _parse_period(args: list[str]) -> str | None:
    for flag in ("--period", "--since"):
        if flag in args:
            idx = args.index(flag)
            if idx + 1 >= len(args):
                return None
            value = args[idx + 1]
            # Allow an unquoted "3 months" → shell splits it into "3" "months";
            # rejoin a following bare unit word so it resolves correctly.
            if (value.isdigit() and idx + 2 < len(args)
                    and args[idx + 2].lower() in _PERIOD_UNITS):
                value = f"{value} {args[idx + 2]}"
            return value
    return None
