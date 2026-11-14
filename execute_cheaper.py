#!/usr/bin/env python3
"""execute-cheaper: plan with an expensive model, execute with cheap ones, verify independently.

A planner (you, or a frontier model) writes a Markdown plan. execute-cheaper hands it to a headless
coding agent running on the cheapest available provider, falls back along a provider chain when
one is out of quota, then asks a separate read-only verifier to check the git diff against the
plan and return a typed verdict. Failed verification triggers a repair round.

Executors and the verifier are coding-agent CLIs:
  kind "claude": Claude Code (`claude -p`) pointed at any Anthropic Messages-compatible endpoint
                 (Anthropic, DeepSeek, Z.ai, OpenRouter, a local proxy...) or at your own login.
  kind "agy":    Google Antigravity CLI (optional; check its terms before scripting it).

Standard library only. Config in $XDG_CONFIG_HOME/execute-cheaper, state in $XDG_STATE_HOME/execute-cheaper.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

__version__ = "0.1.0"

HOME = Path.home()


def _xdg(var: str, fallback: Path) -> Path:
    return Path(os.environ.get(var) or fallback)


CONFIG_DIR = Path(os.environ.get("EXECUTE_CHEAPER_CONFIG") or _xdg("XDG_CONFIG_HOME", HOME / ".config") / "execute-cheaper")
STATE_DIR = Path(os.environ.get("EXECUTE_CHEAPER_STATE") or _xdg("XDG_STATE_HOME", HOME / ".local" / "state") / "execute-cheaper")
CONFIG_PATH = CONFIG_DIR / "config.json"
ENV_PATH = CONFIG_DIR / ".env"
STATE_PATH = STATE_DIR / "state.json"
RUNS_DIR = STATE_DIR / "runs"
LEDGER_PATH = STATE_DIR / "ledger.jsonl"
PROFILE_DIR = STATE_DIR / "claude-profile"

KINDS = ("claude", "codex", "agy", "cli")
VERIFIER_KINDS = ("claude", "codex")  # the only adapters that can enforce the verdict's JSON schema
TIERS = ("flash", "pro")

DEFAULT_CONFIG: dict = {
    "chain": [],
    "verify": {"provider": None, "tier": "pro", "model": None, "timeout_s": 1800},
    "max_rounds": 2,
    "on_event": None,
    "providers": {},
}

# Every built-in preset; `init` writes only the ones the user picks. Kept in sync with config.example.json (a test checks it).
# Prices: USD per 1M tokens [input, cached input, output(, cache write)], as listed by each provider on prices_as_of.
# Cache writes default to the input price; Anthropic models charge 1.25x input for them.
EXAMPLE_CONFIG: dict = {
    "chain": ["codex", "copilot", "openrouter"],
    "verify": {"provider": "claude-login", "tier": "pro", "timeout_s": 1800},
    "max_rounds": 2,
    "on_event": None,
    "prices_as_of": "2026-09-24",
    "providers": {
        "codex": {
            "kind": "codex",
            "models": {"flash": "gpt-5.6-luna", "pro": "gpt-5.6-terra"},
            "timeout_s": 3600,
            "billing": "subscription",
        },
        "copilot": {
            "kind": "cli",
            "cmd": ["copilot", "-p", "{prompt}", "--model", "{model}", "--yolo", "--no-ask-user", "--no-auto-update",
                    "--disable-builtin-mcps", "--no-color", "-s", "--usage-output-file", "{run_dir}/{label}-usage.json"],
            "fail_re": "^Execution failed",
            "usage_file": "{run_dir}/{label}-usage.json",
            "usage": {"input_tokens": "tokenDetails.input.tokenCount",
                      "cache_read_input_tokens": "tokenDetails.cache_read.tokenCount",
                      "cache_creation_input_tokens": "tokenDetails.cache_write.tokenCount",
                      "output_tokens": "tokenDetails.output.tokenCount"},
            "models": {"flash": "auto", "pro": "auto"},
            "timeout_s": 3600,
            "billing": "subscription",
        },
        # opencode 2.x: --standalone runs a private server per call; --auto lets it edit headless. It exits 0 on
        # errors, so fail_re matches its error event; tokens and cost come from its step_finish events.
        "opencode": {
            "kind": "cli",
            "cmd": ["opencode", "run", "--standalone", "--auto", "--format", "json", "--title", "execute-cheaper {label}",
                    "-m", "{model}", "{prompt}"],
            "output": "jsonl",
            "text_field": "part.text",
            "fail_re": "^\\{\"type\":\"error\"",
            "usage": {"input_tokens": "part.tokens.input", "cache_read_input_tokens": "part.tokens.cache.read",
                      "cache_creation_input_tokens": "part.tokens.cache.write", "output_tokens": "part.tokens.output",
                      "thinking_tokens": "part.tokens.reasoning"},
            "cost_field": "part.cost",
            "models": {"flash": "opencode/mimo-v2.6-flash-free", "pro": "opencode/nemotron-3-ultra-free"},
            "timeout_s": 3600,
            "billing": "paid",
        },
        # Cursor CLI. Newer installs call the binary `agent`; `cursor-agent` is kept as an alias.
        "cursor": {
            "kind": "cli",
            "cmd": ["cursor-agent", "-p", "{prompt}", "--model", "{model}", "--output-format", "text", "--force"],
            "models": {"flash": "auto", "pro": "auto"},
            "timeout_s": 3600,
            "billing": "subscription",
        },
        "agy": {
            "kind": "agy",
            "models": {"flash": "gemini-3.8-flash-high", "pro": "gemini-3.1-pro-high"},
            "timeout_s": 3600,
            "inactivity_s": 600,
            "quota_hits_to_abort": 2,
            "billing": "subscription",
        },
        "openrouter": {
            "kind": "claude",
            "base_url": "https://openrouter.ai/api",
            "key_env": "OPENROUTER_API_KEY",
            "env": {"ANTHROPIC_API_KEY": "$KEY"},
            "models": {"flash": "deepseek/deepseek-v4.1-flash", "pro": "z-ai/glm-5.3"},
            "max_budget_usd": 2.0,
            "timeout_s": 3600,
            "billing": "paid",
            "prices": {
                "deepseek/deepseek-v4.1-flash": [0.14, 0.0042, 0.42],
                "z-ai/glm-5.3": [1.40, 0.26, 4.40],
                "anthropic/claude-sonnet-5": [2.0, 0.2, 10.0, 2.5],
            },
        },
        "deepseek": {
            "kind": "claude",
            "base_url": "https://api.deepseek.com/anthropic",
            "key_env": "DEEPSEEK_API_KEY",
            "models": {"flash": "deepseek-flash", "pro": "deepseek-v4-pro"},
            "max_budget_usd": 2.0,
            "timeout_s": 3600,
            "billing": "paid",
            "prices": {"deepseek-flash": [0.15, 0.003, 0.60], "deepseek-v4-pro": [0.66, 0.022, 1.98]},
            # Search/Fetch, USD per successful call; free through Claude Code until 2026-11-01 00:00 Beijing time
            "tool_prices": {"web_search_requests": 0.00075, "web_fetch_requests": 0.00075},
            "tool_prices_since": "2026-10-31T16:00:00+00:00",
            "peak": {"multiplier": 2.0, "utc_hours": [[1, 4], [6, 10]], "weekdays_only": True},
        },
        "zai": {
            "kind": "claude",
            "base_url": "https://api.z.ai/api/anthropic",
            "key_env": "ZAI_API_KEY",
            "models": {"flash": "glm-5.3-flash", "pro": "glm-5.3"},
            "max_budget_usd": 2.0,
            "timeout_s": 3600,
            "billing": "paid",
            "prices": {"glm-5.3-flash": [0.15, 0.03, 0.50], "glm-5.3": [1.40, 0.26, 4.40]},
        },
        "anthropic": {
            "kind": "claude",
            "key_env": "ANTHROPIC_API_KEY",
            "models": {"flash": "haiku", "pro": "sonnet"},
            "timeout_s": 3600,
            "billing": "paid",
        },
        "claude-login": {
            "kind": "claude",
            "use_login": True,
            "models": {"flash": "haiku", "pro": "sonnet"},
            "timeout_s": 3600,
            "billing": "subscription",
        },
        "ollama": {
            "kind": "claude",
            "base_url": "http://localhost:11434",
            "env": {"ANTHROPIC_AUTH_TOKEN": "ollama"},
            "models": {"flash": "qwen3-coder", "pro": "qwen3-coder"},
            "timeout_s": 3600,
            "billing": "local",
        },
    },
}

AGY_QUOTA_RE = re.compile(r"RESOURCE_EXHAUSTED \(code 429\)[^\n]*?Resets in ([0-9hms]+)", re.I)
CODEX_QUOTA_RE = re.compile(r"usage limit|rate limit|quota|429|too many requests", re.I)
CODEX_AUTH_RE = re.compile(r"sign in again|log ?in|401 unauthorized|not logged in", re.I)
# Defaults for kind "cli"; a preset overrides them with its own quota_re / auth_re.
CLI_QUOTA_RE = r"usage limit|rate limit|quota|\b429\b|too many requests|resource_exhausted|premium requests"
CLI_AUTH_RE = r"not (?:logged|signed) in|log ?in (?:required|first)|unauthorized|\b401\b|error authenticating"
CLAUDE_QUOTA_RE = re.compile(r"usage limit|rate limit|out of (?:extra )?usage|quota|resets? (?:at|in) ([^\n\"]+)|429", re.I)

VERIFY_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["ok", "incomplete", "out_of_scope", "regression"]},
        "missing": {"type": "array", "items": {"type": "string"}},
        "out_of_scope": {"type": "array", "items": {"type": "string"}},
        "regressions": {"type": "array", "items": {"type": "string"}},
        "checks_run": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
    "required": ["verdict", "missing", "out_of_scope", "regressions", "checks_run", "summary"],
    "additionalProperties": False,
}

EXIT_OK, EXIT_CONFIG, EXIT_NOT_VERIFIED, EXIT_VERIFY_PENDING = 0, 1, 2, 3


class ConfigError(Exception):
    pass


# --- utilities --------------------------------------------------------------

def now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg: str) -> None:
    print(f"[{dt.datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG_PATH.exists():
        try:
            user = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise ConfigError(f"{CONFIG_PATH}: invalid JSON ({e})") from e
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    return cfg


def validate_config(cfg: dict) -> list[str]:
    """Human-readable problems that would make a run fail. Empty list = runnable."""
    errs = []
    providers = cfg.get("providers") or {}
    if not cfg.get("chain"):
        errs.append(f"'chain' is empty: list at least one provider in {CONFIG_PATH} (run `execute-cheaper init`)")
    for name in cfg.get("chain") or []:
        if name not in providers:
            errs.append(f"chain: unknown provider '{name}' (defined: {', '.join(providers) or 'none'})")
    vp = (cfg.get("verify") or {}).get("provider")
    if vp and vp not in providers:
        errs.append(f"verify.provider: unknown provider '{vp}'")
    if vp and vp in providers and providers[vp].get("kind") not in VERIFIER_KINDS:
        errs.append("verify.provider: the verifier must be a 'claude' or 'codex' provider (it needs a JSON schema)")
    for name, p in providers.items():
        if p.get("kind") not in KINDS:
            errs.append(f"providers.{name}.kind must be one of {KINDS}, got {p.get('kind')!r}")
        if p.get("kind") == "cli":
            if not (isinstance(p.get("cmd"), list) and p["cmd"] and all(isinstance(a, str) for a in p["cmd"])):
                errs.append(f"providers.{name}.cmd must be a non-empty list of strings (argv with {{prompt}} etc.)")
            if p.get("output", "text") not in ("text", "json", "jsonl"):
                errs.append(f"providers.{name}.output must be 'text', 'json' or 'jsonl', got {p.get('output')!r}")
            for field in ("fail_re", "quota_re", "auth_re"):
                try:
                    re.compile(p.get(field) or "")
                except re.error as e:
                    errs.append(f"providers.{name}.{field} is not a valid regex: {e}")
        models = p.get("models") or {}
        for tier in TIERS:
            if not models.get(tier):
                errs.append(f"providers.{name}.models.{tier} is missing")
        if p.get("kind") == "claude" and not (p.get("use_login") or p.get("key_env") or p.get("key_file")
                                               or p.get("base_url")):
            errs.append(f"providers.{name}: set 'key_env' (API key variable), 'key_file', 'base_url' or 'use_login': true")
    return errs


def load_env() -> dict:
    """KEY=VALUE lines from $CONFIG_DIR/.env (chmod 600). Never exported to the parent shell."""
    env = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def provider_key(pcfg: dict, secrets: dict) -> str | None:
    k = pcfg.get("key_env")
    key = (secrets.get(k) or os.environ.get(k)) if k else None
    if not key and pcfg.get("key_file"):  # a key another tool already keeps, read without copying it
        path = Path(pcfg["key_file"]).expanduser()
        key = path.read_text(encoding="utf-8").strip() if path.exists() else None
    return key


def load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"cooldowns": {}}


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    tmp.replace(STATE_PATH)


def set_cooldown(provider: str, seconds: int, reason: str) -> None:
    state = load_state()
    state["cooldowns"][provider] = {"until": iso(now() + dt.timedelta(seconds=seconds)), "reason": reason}
    save_state(state)


def cooldown_left(provider: str) -> int:
    cd = load_state()["cooldowns"].get(provider)
    if not cd:
        return 0
    until = dt.datetime.strptime(cd["until"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.UTC)
    return max(0, int((until - now()).total_seconds()))


def parse_reset(s: str) -> int:
    """'3h6m37s' -> seconds (+1 min margin). Unparseable -> 1 h."""
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", s.strip())
    if not m or not any(m.groups()):
        return 3600
    h, mi, se = (int(x or 0) for x in m.groups())
    return h * 3600 + mi * 60 + se + 60


def in_peak(peak: dict | None, t: dt.datetime) -> bool:
    if not peak:
        return False
    if peak.get("weekdays_only") and t.weekday() >= 5:
        return False
    return any(lo <= t.hour < hi for lo, hi in peak.get("utc_hours", []))


def norm_usage(usage: dict | None) -> dict:
    """Anthropic-style usage (claude -p) and Gemini-style usage (agy) -> 3 counters."""
    u = usage or {}
    return {
        "input": int(u.get("input_tokens", 0) or 0) + int(u.get("cache_creation_input_tokens", 0) or 0),
        "cached": int(u.get("cache_read_input_tokens", 0) or 0) + int(u.get("cache_read_tokens", 0) or 0),
        "output": int(u.get("output_tokens", 0) or 0) + int(u.get("thinking_tokens", 0) or 0),
    }


def estimate_cost(pcfg: dict, model: str, usage: dict | None, when: dt.datetime | None = None) -> float | None:
    """USD from the provider's price table; None when the model has no listed price."""
    table = (pcfg.get("prices") or {}).get(model)
    if not table:
        return None
    pin, pcached, pout = table[:3]
    pwrite = table[3] if len(table) > 3 else pin
    mult = float(pcfg["peak"].get("multiplier", 1.0)) if in_peak(pcfg.get("peak"), when or now()) else 1.0
    n = norm_usage(usage)
    written = int((usage or {}).get("cache_creation_input_tokens", 0) or 0)
    tokens = mult * (n["input"] * pin + written * (pwrite - pin) + n["cached"] * pcached + n["output"] * pout) / 1e6
    return tokens + tool_cost(pcfg, usage, when or now())


def tool_cost(pcfg: dict, usage: dict | None, when: dt.datetime) -> float:
    """USD of the provider's server-side tools (web search/fetch) counted in usage.server_tool_use.
    Prices are per call and not subject to the peak multiplier; nothing is charged before tool_prices_since."""
    prices = pcfg.get("tool_prices") or {}
    since = pcfg.get("tool_prices_since")
    if not prices or (since and when < dt.datetime.fromisoformat(since)):
        return 0.0
    used = (usage or {}).get("server_tool_use") or {}
    return sum(int(used.get(k, 0) or 0) * float(price) for k, price in prices.items())


def attempt_cost(pcfg: dict, model: str, res: dict) -> float | None:
    """Priced from config when possible; Claude Code's own figure is only right against Anthropic itself."""
    if pcfg.get("billing") == "local":
        return 0.0
    est = estimate_cost(pcfg, model, res.get("usage"))
    if est is not None:
        return est
    if pcfg.get("kind") == "claude" and not pcfg.get("base_url"):
        return res.get("cost_usd")
    if pcfg.get("kind") == "cli" and pcfg.get("cost_field"):
        return res.get("cost_usd")
    return None


def ledger_append(entry: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(LEDGER_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def ledger_read(days: int) -> list[dict]:
    if not LEDGER_PATH.exists():
        return []
    since = iso(now() - dt.timedelta(days=days))
    out = []
    for line in LEDGER_PATH.read_text(encoding="utf-8").splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if e.get("ts", "") >= since:
            out.append(e)
    return out


def emit(hook: str | None, event: str, **data) -> None:
    """Run the user's on_event command with the event as JSON on stdin. Failures never stop a run."""
    if not hook:
        return
    payload = json.dumps({"event": event, "ts": iso(now()), **data}, ensure_ascii=False)
    try:
        r = subprocess.run(hook, shell=True, input=payload, text=True, capture_output=True, timeout=30, check=False)
    except subprocess.TimeoutExpired:
        log(f"on_event hook timed out on '{event}'")
        return
    if r.returncode != 0:
        log(f"on_event hook exited {r.returncode} on '{event}': {(r.stderr or '').strip()[:200]}")


def git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    return r.stdout


def is_git_repo(cwd: Path) -> bool:
    return git(cwd, "rev-parse", "--is-inside-work-tree").strip() == "true"


# --- prompts ----------------------------------------------------------------

EXEC_PREAMBLE = """You are the EXECUTOR of a plan written by a senior planner. The plan is the contract.

Rules:
1. Implement EXACTLY the plan below, task by task, in order. Do not redesign, do not add features,
   do not refactor anything the plan does not name.
2. Touch only the files the plan names (plus tests it asks for). If a task is impossible as written,
   skip it and say why in your final report — never improvise a different change.
3. Run the checks/commands the plan lists (tests, lint, build) before finishing. If they fail because
   of your change, fix your change; if they fail for unrelated reasons, report it.
4. Do NOT commit or push unless the plan says so explicitly.
5. Keep the final report under 25 lines: files changed (path — what), checks run (command → result),
   tasks skipped (why). No prose beyond that.
"""

REPAIR_PREAMBLE = """A reviewer compared your previous implementation against the plan and found problems.
Fix ONLY what is listed under "Reviewer findings" — nothing else. Re-run the plan's checks. Same
report format as before (files changed, checks run, still-unresolved items)."""

VERIFY_PROMPT = """You are an independent REVIEWER. A cheap executor implemented the plan below in this repo.
You must decide whether the plan was implemented faithfully. You may run the checks the plan lists
(tests/lint/build) and read any file. You must NOT edit files.

Report strictly in the JSON schema you were given:
- verdict: "ok" only if every plan task is implemented, nothing outside the plan's scope changed, and
  the plan's checks pass. "incomplete" if tasks are missing/partial, "out_of_scope" if unrelated
  files/behaviour changed, "regression" if checks fail or behaviour broke.
- missing / out_of_scope / regressions: one concrete item per line (file:line or command output).
- checks_run: the exact commands you executed and their outcome.
- summary: ≤ 3 sentences.
"""

EXECUTOR_PROFILE_CLAUDE_MD = """# execute-cheaper executor profile
You execute plans. The plan you receive is the contract: implement it as written, do not redesign,
do not touch files the plan does not name, do not commit or push unless the plan says so.
Answer in the report format the prompt asks for (≤ 25 lines). Never read or write other agents'
configuration, SSH keys or cloud credentials.
"""


def executor_profile_settings() -> dict:
    home = "~"
    secret_dirs = [f"{home}/.ssh/**", f"{home}/.aws/**", f"{home}/.gnupg/**", f"{home}/.config/gcloud/**",
                   f"{home}/.claude/**", f"{home}/.gemini/**", f"{CONFIG_DIR}/**"]
    deny = [f"{op}({p})" for op in ("Read", "Edit", "Write") for p in secret_dirs]
    deny += ["Bash(git push*)", "Bash(sudo *)"]
    return {
        "permissions": {"deny": deny},
        "env": {"DISABLE_TELEMETRY": "1", "DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"},
        "includeCoAuthoredBy": False,
    }


GOLDFISH_PREAMBLE = """You are a GOLDFISH executor: you get ONE task of a larger plan, you will not remember it
afterwards, and a senior reviewer (the elephant) checks the combined result of every task.

Rules:
1. Do ONLY the task below. Open only the files it names, unless the change cannot be made without another.
2. Do not redesign, rename or refactor anything the task does not name. Do not commit or push.
3. Run the task's `check:` command before finishing; if it fails because of your change, fix your change.
4. Final report ≤ 10 lines: files changed, check → result, anything you could not do and why.
"""
GOLDFISH_TOOLS = ["Read", "Edit", "Write", "Bash", "Glob", "Grep"]
PLANNER_TOOLS = ["Read", "Glob", "Grep"]
PLAN_GOAL_WARN_CHARS = 3000

PLANNER_PROMPT = """You are the PLANNER (the elephant). Read this repository as needed and write an execution plan
for the goal below. Cheap, forgetful executors (goldfish) will implement it: each one sees ONLY the shared
context and ONE task, with no memory of the repo, the other tasks or this conversation.

Output only the plan, in Markdown, in exactly this shape:

# Plan: <title>
<shared context: the repo facts, conventions, commands and constraints that every task needs>

## Task 1: <title>
<exact files, functions and behaviour to change; what not to touch>
check: `<one single-line shell command that exits 0 only when this task is done right>`

## Task 2: ...

## Not delegated
<anything that needs a human or architectural decision, a secret, production access or judgement you cannot
pin down: say what and why. Leave such work out of the tasks. Write "None." if everything is delegable.>

Rules: tasks must be small and ordered; each one must pass its check on its own, on top of the earlier tasks.
Never put a decision inside a task. Prefer checks that run existing tests or grep for an exact result.

Exploration budget (hard): your total budget is about {budget} and the plan is lost if you run out before
answering. Read only what the tasks need: at most ~25 tool calls (Grep/Glob before Read, line ranges not whole
files). After that, stop exploring and write the plan. If the goal is too large to plan within that, plan
the most valuable first slice as the tasks and list the rest under "## Not delegated" as follow-up plans.
"""
TASK_RE = re.compile(r"^##\s+(?:Task|Tarea)\b.*$", re.M | re.I)
# `check: \`cmd\`` may span lines inside the backticks; without backticks it is the rest of the line.
CHECK_RE = re.compile(r"^\s*(?:[-*]\s*)?check:\s*(?:`([^`]+)`|(.+?))\s*$", re.M | re.I)


def check_cmd(m: re.Match) -> str:
    return (m.group(1) or m.group(2)).strip()


def parse_tasks(plan: str) -> tuple[str, list[dict]]:
    """Split a goldfish plan into its shared context (text before the first `## Task`) and its tasks."""
    heads = list(TASK_RE.finditer(plan))
    tasks = []
    for i, m in enumerate(heads):
        body = plan[m.start(): heads[i + 1].start() if i + 1 < len(heads) else len(plan)].strip()
        check = CHECK_RE.search(body)
        tasks.append({"title": m.group(0).lstrip("#").strip(), "body": body,
                      "check": check_cmd(check) if check else None})
    return (plan[: heads[0].start()].strip() if heads else plan.strip()), tasks


def build_goldfish_prompt(context: str, task: dict, failure: tuple[str, str] | None = None) -> str:
    prompt = GOLDFISH_PREAMBLE + "\n## Shared context\n" + (context or "(none)") + "\n\n## Your task\n" + task["body"]
    if failure:
        prompt += (f"\n\n## A previous attempt left this check failing\n`{failure[0]}`\n```\n{failure[1]}\n```\n"
                   "Fix only what makes this check fail.")
    return prompt


def run_check(cmd: str, cwd: Path, timeout_s: int) -> tuple[bool, str]:
    """A task's acceptance check, run by us and not by a model: deterministic and free."""
    try:
        p = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True, timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired:
        return False, f"timeout after {timeout_s} s"
    return p.returncode == 0, ((p.stdout or "") + (p.stderr or ""))[-4000:]


def build_exec_prompt(plan: str, findings: dict | None) -> str:
    if findings:
        return (REPAIR_PREAMBLE + "\n\n## Reviewer findings\n" +
                json.dumps({k: findings[k] for k in ("missing", "out_of_scope", "regressions", "summary")},
                           indent=1, ensure_ascii=False) + "\n\n## Plan (contract)\n" + plan)
    return EXEC_PREAMBLE + "\n## Plan (contract)\n" + plan


TEST_DIFF_FILE_RE = re.compile(r"(?:^|/)(?:tests?/[^/]+|[^/]*test[^/]*\.py|[^/]+\.(?:test|spec)\.[^/]+)$")


def _extract_test_diff(diff_text: str) -> str:
    """Devuelve solo los bloques `diff --git` correspondientes a ficheros de test."""
    kept, copy = [], False
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            m = re.match(r"diff --git a/\S+ b/(\S+)", line)
            copy = bool(m and TEST_DIFF_FILE_RE.search(m.group(1)))
        if copy:
            kept.append(line)
    return "\n".join(kept)


def audit_test_diff(diff_text: str) -> list[str]:
    """Detecta señales deterministas de check gaming en hunks de ficheros de test."""
    findings: list[str] = []
    cur_file: str | None = None
    in_test_fn = False
    minus_assert = 0
    plus_assert = 0
    plus_pass = False

    def flush_hunk() -> None:
        if cur_file and minus_assert > plus_assert and plus_pass:
            findings.append(f"{cur_file}: removed assertions replaced with `pass`")

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            flush_hunk()
            in_test_fn = False
            minus_assert = plus_assert = 0
            plus_pass = False
            m = re.match(r"diff --git a/\S+ b/(\S+)", line)
            cand = m.group(1) if m else ""
            cur_file = cand if TEST_DIFF_FILE_RE.search(cand) else None
            continue
        if not cur_file:
            continue
        if line.startswith("@@ "):
            flush_hunk()
            minus_assert = plus_assert = 0
            plus_pass = False
            in_test_fn = False
            continue
        if re.match(r"^[ +]\s*(?:async\s+)?def\s+test_", line):
            in_test_fn = True
        if line.startswith("+") and not line.startswith("+++"):
            body = line[1:]
            stripped = body.strip()
            for marker in ("pytest.skip", "@pytest.mark.skip", "unittest.skip", ".skip(", ".only("):
                if marker in body:
                    findings.append(f"{cur_file}: added skip marker `{marker}`")
            if stripped.startswith("assert "):
                plus_assert += 1
            if in_test_fn and (
                re.fullmatch(r"assert\s+True(?:\s*#.*)?", stripped)
                or re.match(r"except\s+Exception\s*:\s*pass\b", stripped)
            ):
                findings.append(f"{cur_file}: added `{stripped}` inside test function")
            if stripped == "pass":
                plus_pass = True
        elif line.startswith("-") and not line.startswith("---"):
            if line[1:].strip().startswith("assert "):
                minus_assert += 1
    flush_hunk()
    return list(dict.fromkeys(findings))


def build_verify_prompt(plan: str, diff: str, untracked: str, checks: list[tuple[str, str]] | None = None) -> str:
    prompt = (VERIFY_PROMPT + "\n## Plan\n" + plan + "\n\n## git diff (executor's changes)\n```diff\n" +
              diff[:120_000] + "\n```\n\n## Untracked files\n" + (untracked[:20_000] or "(none)"))
    test_diff = _extract_test_diff(diff)
    if test_diff:
        prompt += ("\n\n## Test diff (Rubber Duck audit)\nVerify that added/changed tests exercise the real subject "
                   "rather than circular mocks, tautologies, or stripped assertions:\n```diff\n" +
                   test_diff[:30_000] + "\n```")
    if checks:
        prompt += ("\n\n## Plan checks already run by execute-cheaper (all passed; do not re-run them)\n" +
                   "\n".join(f"- `{cmd}` → {out.strip()[-300:] or 'exit 0'}" for cmd, out in checks) +
                   "\nReview what they cannot see: plan fidelity, scope and correctness. Do not fail the run for "
                   "harmless extras (generated files, a small defensive check); list them in the summary instead.")
    return prompt


def plan_checks(plan: str) -> list[str]:
    return list(dict.fromkeys(check_cmd(m) for m in CHECK_RE.finditer(plan)))


def run_plan_checks(checks: list[str], cwd: Path, timeout_s: int) -> tuple[list[tuple[str, str]], dict | None]:
    """Every `check:` of the plan, run by us after each execution round. A failure becomes the findings of a
    repair round, so no model is paid to tell us what a shell exit code already says."""
    passed = []
    for cmd in checks:
        ok, out = run_check(cmd, cwd, timeout_s)
        log(f"plan check {'ok' if ok else 'FAILED'}: {cmd}")
        if not ok:
            return passed, {"verdict": "regression", "missing": [], "out_of_scope": [],
                            "regressions": [f"`{cmd}` failed:\n{out[-1500:]}"],
                            "checks_run": [f"{c} -> ok" for c, _ in passed] + [f"{cmd} -> FAILED"],
                            "summary": "A plan check failed; the model review was skipped.", "by": "checks"}
        passed.append((cmd, out))
    test_findings = audit_test_diff(git(cwd, "diff"))
    if test_findings:
        return passed, {"verdict": "regression", "missing": [], "out_of_scope": [],
                        "regressions": test_findings,
                        "checks_run": [f"{c} -> ok" for c, _ in passed] + ["audit_test_diff -> FAILED"],
                        "summary": "Deterministic test diff audit caught check gaming; model review skipped.",
                        "by": "checks"}
    return passed, None


# --- adapter: agy -----------------------------------------------------------

def run_agy(prompt: str, cwd: Path, run_dir: Path, model: str, pcfg: dict) -> dict:
    """Runs agy in print+JSON mode with its own log file and a watchdog that kills it when:
    - the log accumulates N '429 ... quota reached' lines (agy retries forever and hangs),
    - the log stops growing for inactivity_s,
    - timeout_s is exceeded.
    Returns {"ok", "text", "reason", "reset_s", "usage"}."""
    timeout_s = pcfg.get("timeout_s", 3600)
    log_path = run_dir / "agy.log"
    (run_dir / "agy-prompt.md").write_text(prompt, encoding="utf-8")
    cmd = [pcfg.get("bin", "agy"), "--print", prompt, "--output-format", "json",
           "--mode", "accept-edits", "--model", model, "--log-file", str(log_path),
           "--print-timeout", f"{timeout_s}s"]
    log(f"agy > {model} (log: {log_path.name})")
    try:
        # Own process group: on abort, agy's children must die too, or an orphan keeps the
        # pipe open and communicate() never returns.
        proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True)
    except FileNotFoundError:
        return {"ok": False, "text": "", "reason": f"binary not found: {cmd[0]}"}
    verdict = {"reason": None, "reset_s": 0}
    stop = threading.Event()

    def watchdog() -> None:
        last_size, last_change = -1, time.monotonic()
        started = time.monotonic()
        while not stop.wait(2):
            if time.monotonic() - started > timeout_s:
                verdict["reason"] = "timeout"
            elif log_path.exists():
                size = log_path.stat().st_size
                if size != last_size:
                    last_size, last_change = size, time.monotonic()
                    hits = AGY_QUOTA_RE.findall(log_path.read_text(encoding="utf-8", errors="replace"))
                    if len(hits) >= pcfg.get("quota_hits_to_abort", 2):
                        verdict["reason"] = "quota"
                        verdict["reset_s"] = parse_reset(hits[-1])
                elif time.monotonic() - last_change > pcfg.get("inactivity_s", 600):
                    verdict["reason"] = "inactivity"
            if verdict["reason"]:
                try:
                    os.killpg(proc.pid, 9)
                except ProcessLookupError:
                    pass
                return

    t = threading.Thread(target=watchdog, daemon=True)
    t.start()
    out, err = proc.communicate()
    stop.set()
    t.join(timeout=1)
    (run_dir / "agy-stdout.json").write_text(out or "", encoding="utf-8")
    if err:
        (run_dir / "agy-stderr.txt").write_text(err, encoding="utf-8")
    if verdict["reason"]:
        return {"ok": False, "text": "", "reason": verdict["reason"], "reset_s": verdict["reset_s"]}
    data = {}
    for line in reversed((out or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                data = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    ok = proc.returncode == 0 and data.get("status", "SUCCESS") == "SUCCESS"
    m = AGY_QUOTA_RE.search((out or "") + (err or ""))
    if not ok and m:
        return {"ok": False, "text": "", "reason": "quota", "reset_s": parse_reset(m.group(1))}
    return {"ok": ok, "text": data.get("response", out or ""),
            "reason": None if ok else f"status {data.get('status', proc.returncode)}: {str(data.get('error', ''))[:200]}",
            "usage": data.get("usage", {})}


# --- adapter: claude (Claude Code headless) ---------------------------------

def claude_env(pcfg: dict, key: str | None, model: str) -> tuple[dict, str | None]:
    """Environment for `claude -p` against this provider, and the CLAUDE_CONFIG_DIR to use
    (None = the user's own Claude Code login/profile)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_") and k != "CLAUDE_CODE_OAUTH_TOKEN"}
    env.update({"DISABLE_TELEMETRY": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"})
    if pcfg.get("use_login"):
        return env, pcfg.get("config_dir")
    if pcfg.get("base_url"):
        env.update({
            "ANTHROPIC_BASE_URL": pcfg["base_url"],
            "ANTHROPIC_AUTH_TOKEN": key or "",
            # Claude Code picks internal helper models by family name; route them all to this provider.
            "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": pcfg["models"]["pro"],
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": pcfg["models"]["flash"],
            "API_TIMEOUT_MS": "3000000",
        })
    else:
        env["ANTHROPIC_API_KEY"] = key or ""
    for k, v in (pcfg.get("env") or {}).items():
        env[k] = str(v).replace("$KEY", key or "")
    return env, pcfg.get("config_dir") or str(PROFILE_DIR)


def run_claude(prompt: str, cwd: Path, run_dir: Path, label: str, *, model: str, env: dict,
               config_dir: str | None, timeout_s: int, disallowed: list[str] | None = None,
               json_schema: dict | None = None, max_budget: float | None = None,
               setting_sources: str = "user", bin_name: str = "claude", effort: str | None = None,
               tools: list[str] | None = None, settings_file: Path | None = None) -> dict:
    if config_dir:
        env = dict(env, CLAUDE_CONFIG_DIR=config_dir)
    # No --bare: bare mode ignores subscription logins and trims the executor's tools. Instead:
    # no MCP servers, no slash commands, and only the settings sources we choose.
    # The prompt goes through stdin: a verifier prompt carries the whole diff, and Linux caps a single
    # argv entry at 128 KiB ("Argument list too long").
    cmd = [bin_name, "-p", "--model", model, "--output-format", "json",
           "--permission-mode", "bypassPermissions", "--no-session-persistence",
           "--strict-mcp-config", "--disable-slash-commands", "--setting-sources", setting_sources]
    if disallowed:
        cmd += ["--disallowedTools", *disallowed]
    if json_schema:
        cmd += ["--json-schema", json.dumps(json_schema)]
    if max_budget:
        cmd += ["--max-budget-usd", str(max_budget)]
    if effort:
        cmd += ["--effort", effort]
    if tools:
        cmd += ["--tools", ",".join(tools)]
    if settings_file:
        cmd += ["--settings", str(settings_file)]
    log(f"{label} > claude -p --model {model}" + (f" --effort {effort}" if effort else ""))
    try:
        proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout_s, check=False,
                              input=prompt, start_new_session=True)
    except FileNotFoundError:
        return {"ok": False, "text": "", "reason": f"binary not found: {bin_name}"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "text": "", "reason": "timeout"}
    (run_dir / f"{label}-stdout.json").write_text(proc.stdout or "", encoding="utf-8")
    if proc.stderr:
        (run_dir / f"{label}-stderr.txt").write_text(proc.stderr, encoding="utf-8")
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    text = data.get("result", "")
    is_err = proc.returncode != 0 or bool(data.get("is_error"))
    if is_err and CLAUDE_QUOTA_RE.search((proc.stdout or "") + (proc.stderr or "")):
        return {"ok": False, "text": text, "reason": "quota", "reset_s": 3600}
    if not is_err and not data:
        is_err, text = True, ""
        reason = f"unparseable output: {(proc.stdout or '')[:200]!r}"
    else:
        reason = None if not is_err else f"exit {proc.returncode}: {failure_detail(data, text, proc.stderr)}"
    return {"ok": not is_err, "text": text, "structured": data.get("structured_output"), "reason": reason,
            "cost_usd": data.get("total_cost_usd"), "usage": data.get("usage"),
            "subtype": data.get("subtype"), "num_turns": data.get("num_turns")}


def failure_detail(data: dict, text: str, stderr: str | None) -> str:
    """Why a `claude -p` run failed. Budget/turn limits arrive as JSON on stdout (`subtype`, `errors`) with an
    empty `result` and an empty stderr, so reading only text/stderr used to yield a blank message."""
    parts = []
    if data.get("subtype") and data["subtype"] != "success":
        parts.append(str(data["subtype"]))
    parts += [str(e) for e in (data.get("errors") or [])]
    if text or stderr:
        parts.append((text or stderr or "").strip()[:300])
    stats = []
    if data.get("num_turns") is not None:
        stats.append(f"{data['num_turns']} turns")
    if data.get("total_cost_usd") is not None:
        stats.append(f"${data['total_cost_usd']:.2f} spent")
    if stats:
        parts.append(f"({', '.join(stats)})")
    return " ".join(parts) or "no error detail in stdout or stderr"


# --- adapter: codex (OpenAI Codex CLI headless) -----------------------------

def run_codex(prompt: str, cwd: Path, run_dir: Path, label: str, *, model: str, pcfg: dict, timeout_s: int,
              read_only: bool = False, json_schema: dict | None = None) -> dict:
    """`codex exec --json`: uses the user's own Codex login (ChatGPT plan) or whatever Codex is set up with.
    The prompt goes through stdin, so large diffs don't hit the argv size limit.
    pcfg "sandbox": "on" (default: Codex's own sandbox) or "none", for hosts where it can't start."""
    last = run_dir / f"{label}-last.txt"
    if pcfg.get("sandbox", "on") == "none":
        sandbox = ["--dangerously-bypass-approvals-and-sandbox"]
    else:
        sandbox = ["--sandbox", "read-only" if read_only else "workspace-write"]
    cmd = [pcfg.get("bin", "codex"), "exec", "--json", "--ephemeral", "--skip-git-repo-check",
           "--ignore-user-config", "--ignore-rules", "-m", model, "-o", str(last), *sandbox, *pcfg.get("args", [])]
    if json_schema:
        schema_path = run_dir / f"{label}-schema.json"
        schema_path.write_text(json.dumps(json_schema), encoding="utf-8")
        cmd += ["--output-schema", str(schema_path)]
    cmd.append("-")
    log(f"{label} > codex exec -m {model}")
    try:
        proc = subprocess.run(cmd, cwd=cwd, input=prompt, capture_output=True, text=True, timeout=timeout_s,
                              check=False, start_new_session=True)
    except FileNotFoundError:
        return {"ok": False, "text": "", "reason": f"binary not found: {cmd[0]}"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "text": "", "reason": "timeout"}
    (run_dir / f"{label}-events.jsonl").write_text(proc.stdout or "", encoding="utf-8")
    if proc.stderr:
        (run_dir / f"{label}-stderr.txt").write_text(proc.stderr, encoding="utf-8")
    text, error, completed = "", None, False
    edits = {"completed": 0, "failed": 0}
    usage = {"input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 0}
    for line in (proc.stdout or "").splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind, item = ev.get("type"), ev.get("item") or {}
        if kind == "item.completed" and item.get("type") == "agent_message":
            text = item.get("text", "")
        elif kind == "item.completed" and item.get("type") == "file_change":
            edits["failed" if item.get("status") == "failed" else "completed"] += 1
        elif kind == "turn.completed":
            completed = True
            u = ev.get("usage") or {}
            cached = int(u.get("cached_input_tokens", 0) or 0)
            # OpenAI counts cached tokens inside input_tokens; split them like Anthropic does.
            usage["input_tokens"] += int(u.get("input_tokens", 0) or 0) - cached
            usage["cache_read_input_tokens"] += cached
            usage["output_tokens"] += int(u.get("output_tokens", 0) or 0)
        elif kind == "turn.failed":
            error = (ev.get("error") or {}).get("message", "turn failed")
        elif kind == "error":
            error = ev.get("message", "error")
    if last.exists() and last.read_text(encoding="utf-8").strip():
        text = last.read_text(encoding="utf-8")
    ok = proc.returncode == 0 and completed and not error
    if not ok:
        msg = error or (proc.stderr or "")[-300:]
        if CODEX_AUTH_RE.search(msg):
            return {"ok": False, "text": "", "reason": f"not logged in: run `{cmd[0]} login` ({msg[:120]})"}
        if CODEX_QUOTA_RE.search(msg):
            return {"ok": False, "text": "", "reason": "quota", "reset_s": 3600}
        return {"ok": False, "text": text, "reason": f"exit {proc.returncode}: {msg[:300]}", "usage": usage}
    if edits["failed"] and not edits["completed"]:
        return {"ok": False, "text": text, "usage": usage,
                "reason": "codex sandbox rejected every file edit (on Ubuntu, AppArmor blocks the user namespaces "
                          "it needs): fix the host or set \"sandbox\": \"none\" for this provider"}
    structured = None
    if json_schema:
        try:
            structured = json.loads(text)
        except json.JSONDecodeError:
            return {"ok": False, "text": text, "reason": f"unparseable verdict: {text[:200]!r}", "usage": usage}
    return {"ok": True, "text": text, "structured": structured, "reason": None, "usage": usage}


# --- adapter: cli (any headless coding CLI, described by config) ------------

def jpath(data, path: str) -> list:
    """Leaves at a dotted path inside nested dicts; '*' descends into every key (e.g. per-model stats).
    A list at the top (JSON-lines events) is searched event by event."""
    cur = list(data) if isinstance(data, list) else [data]
    for part in path.split("."):
        cur = [v for c in cur if isinstance(c, dict) for v in (c.values() if part == "*" else [c.get(part)])]
    return [c for c in cur if c is not None]


def run_cli(prompt: str, cwd: Path, run_dir: Path, label: str, *, model: str, pcfg: dict, key: str | None) -> dict:
    """Executor for any coding CLI with a headless mode (Copilot, Gemini CLI, cursor-agent, opencode...).
    The provider config describes it (README → kind "cli"):
    - cmd: argv with {prompt} {model} {run_dir} {label} placeholders; without {prompt}, the prompt goes to stdin.
    - output: "text" (default: stdout is the executor's report), "json" (stdout is one JSON document or JSON
      lines; "text_field" is the dotted path of the report inside it) or "jsonl" (an event stream: text_field
      leaves are joined across events and usage counters are summed over every event, e.g. opencode's steps).
    - usage: {"input_tokens": "dotted.path", ...} into that JSON, or into "usage_file" when the CLI writes one.
    - cost_field: dotted path of the USD cost the CLI reports itself; used only when "prices" has no entry.
    - fail_re / quota_re / auth_re: matched against stdout+stderr because some CLIs exit 0 on failure."""
    subs = {"prompt": prompt, "model": model, "run_dir": str(run_dir), "label": label}
    via_stdin = not any("{prompt}" in str(a) for a in pcfg["cmd"])
    cmd = []
    for arg in pcfg["cmd"]:
        for k, v in subs.items():
            arg = str(arg).replace("{" + k + "}", v)
        cmd.append(arg)
    if not via_stdin and len(prompt.encode("utf-8")) > 100_000:
        return {"ok": False, "text": "", "reason": "prompt too large for one argv entry (Linux caps it at 128 KiB): "
                                                   "use a cmd without {prompt} so it goes through stdin"}
    env = dict(os.environ)
    for k, v in (pcfg.get("env") or {}).items():
        env[k] = str(v).replace("$KEY", key or "")
    (run_dir / f"{label}-prompt.md").write_text(prompt, encoding="utf-8")
    log(f"{label} > {cmd[0]} ({model}{', prompt on stdin' if via_stdin else ''})")
    try:
        # No stdin and no controlling terminal: interactive CLIs otherwise wait on, or draw over, the user's terminal.
        stdin = {"input": prompt} if via_stdin else {"stdin": subprocess.DEVNULL}
        proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, start_new_session=True,
                              timeout=pcfg.get("timeout_s", 3600), check=False, **stdin)
    except FileNotFoundError:
        return {"ok": False, "text": "", "reason": f"binary not found: {cmd[0]}"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "text": "", "reason": "timeout"}
    out, err = proc.stdout or "", proc.stderr or ""
    (run_dir / f"{label}-stdout.txt").write_text(out, encoding="utf-8")
    if err:
        (run_dir / f"{label}-stderr.txt").write_text(err, encoding="utf-8")
    both = out + "\n" + err
    fail_re = pcfg.get("fail_re")
    failed = proc.returncode != 0 or bool(fail_re and re.search(fail_re, both, re.I | re.M))
    if failed:
        tail = both.strip()[-300:]
        if re.search(pcfg.get("auth_re") or CLI_AUTH_RE, both, re.I):
            return {"ok": False, "text": "", "reason": f"not logged in: run `{cmd[0]}` once and sign in ({tail[:120]})"}
        if re.search(pcfg.get("quota_re") or CLI_QUOTA_RE, both, re.I):
            return {"ok": False, "text": "", "reason": "quota", "reset_s": int(pcfg.get("quota_reset_s", 3600))}
        return {"ok": False, "text": out, "reason": f"exit {proc.returncode}: {tail}"}
    text, data = out, None
    if pcfg.get("output") == "jsonl":
        data = []
        for ln in out.splitlines():
            try:
                ev = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(ev, dict):
                data.append(ev)
        if not data:
            return {"ok": False, "text": out, "reason": f"expected JSON lines on stdout, got: {out.strip()[:200]!r}"}
        if pcfg.get("text_field"):
            text = "\n".join(str(t) for t in jpath(data, pcfg["text_field"]))
    elif pcfg.get("output") == "json":
        candidates = [out.strip()] + [ln.strip() for ln in reversed(out.splitlines()) if ln.strip().startswith("{")]
        for c in candidates:
            try:
                data = json.loads(c)
                break
            except json.JSONDecodeError:
                continue
        if not isinstance(data, dict):
            return {"ok": False, "text": out, "reason": f"expected JSON on stdout, got: {out.strip()[:200]!r}"}
        if pcfg.get("text_field"):
            leaves = jpath(data, pcfg["text_field"])
            text = str(leaves[0]) if leaves else ""
    usage = {}
    if pcfg.get("usage"):
        src = data
        if pcfg.get("usage_file"):
            path = Path(pcfg["usage_file"].replace("{run_dir}", str(run_dir)).replace("{label}", label))
            if path.exists():
                try:
                    src = json.loads(path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    src = None
        for counter, upath in pcfg["usage"].items():
            usage[counter] = sum(n for n in jpath(src, upath) if isinstance(n, (int, float)))
    cost = None
    if pcfg.get("cost_field") and data is not None:
        costs = [n for n in jpath(data, pcfg["cost_field"]) if isinstance(n, (int, float))]
        cost = sum(costs) if costs else None
    if not text.strip():
        return {"ok": False, "text": "", "reason": "the CLI exited 0 but printed nothing: check its headless flags",
                "usage": usage, "cost_usd": cost}
    return {"ok": True, "text": text, "reason": None, "usage": usage, "cost_usd": cost}


def run_executor(name: str, pcfg: dict, prompt: str, cwd: Path, run_dir: Path, tier: str, secrets: dict,
                 lean: bool = False) -> dict:
    model = pcfg["models"][tier]
    if pcfg["kind"] == "agy":
        return run_agy(prompt, cwd, run_dir, model, pcfg)
    if pcfg["kind"] == "codex":
        return run_codex(prompt, cwd, run_dir, name, model=model, pcfg=pcfg, timeout_s=pcfg.get("timeout_s", 3600))
    key = provider_key(pcfg, secrets)
    if (pcfg.get("key_env") or pcfg.get("key_file")) and not key:
        return {"ok": False, "text": "", "reason": f"missing key {pcfg.get('key_env') or pcfg['key_file']}"}
    if pcfg["kind"] == "cli":
        return run_cli(prompt, cwd, run_dir, name, model=model, pcfg=pcfg, key=key)
    env, config_dir = claude_env(pcfg, key, model)
    if lean:
        # Goldfish: no user/project CLAUDE.md, settings or hooks and only the six editing tools (measured
        # 2026-10-30 with Haiku: 32 k -> 8.5 k tokens of fixed context per turn). The deny rules for secrets
        # come back through --settings, which applies even with no setting sources.
        sfile = run_dir / "goldfish-settings.json"
        sfile.write_text(json.dumps(executor_profile_settings()), encoding="utf-8")
        ctx = {"setting_sources": "", "tools": GOLDFISH_TOOLS, "settings_file": sfile}
    else:
        ctx = {"setting_sources": "user", "disallowed": ["Agent", "Task"]}
    return run_claude(prompt, cwd, run_dir, name, model=model, env=env, config_dir=config_dir,
                      timeout_s=pcfg.get("timeout_s", 3600), max_budget=pcfg.get("max_budget_usd"),
                      bin_name=pcfg.get("bin", "claude"), effort=pcfg.get("effort"), **ctx)


def verifier_model(cfg: dict) -> str:
    v = cfg["verify"]
    return v.get("model") or cfg["providers"][v["provider"]]["models"][v.get("tier") or "pro"]


def run_verifier(plan: str, cwd: Path, run_dir: Path, cfg: dict, secrets: dict, label: str = "verify",
                 base: str | None = None, checks: list[tuple[str, str]] | None = None) -> dict:
    # Diffing against the run's starting commit keeps work the executor committed itself visible.
    diff = git(cwd, "diff", base) if base else git(cwd, "diff") + git(cwd, "diff", "--cached")
    untracked = git(cwd, "ls-files", "--others", "--exclude-standard")
    if not diff.strip() and not untracked.strip():
        return {"ok": True, "structured": {"verdict": "incomplete", "missing": ["the repo has no changes"],
                                           "out_of_scope": [], "regressions": [], "checks_run": [],
                                           "summary": "The executor left no diff."}}
    name = cfg["verify"]["provider"]
    pcfg = cfg["providers"][name]
    key = provider_key(pcfg, secrets)
    if (pcfg.get("key_env") or pcfg.get("key_file")) and not key:
        return {"ok": False, "reason": f"missing key {pcfg.get('key_env') or pcfg['key_file']} for verifier '{name}'"}
    model = verifier_model(cfg)
    prompt = build_verify_prompt(plan, diff, untracked, checks)
    (run_dir / f"{label}-prompt.md").write_text(prompt, encoding="utf-8")
    if pcfg["kind"] == "codex":
        return run_codex(prompt, cwd, run_dir, label, model=model, pcfg=pcfg, read_only=True,
                         timeout_s=cfg["verify"].get("timeout_s", 1800), json_schema=VERIFY_SCHEMA)
    env, config_dir = claude_env(pcfg, key, model)
    # setting_sources "" = no user hooks/permissions: the verifier gets a minimal, read-only context.
    return run_claude(prompt, cwd, run_dir, label, model=model, env=env, config_dir=config_dir,
                      timeout_s=cfg["verify"].get("timeout_s", 1800),
                      disallowed=["Edit", "Write", "MultiEdit", "NotebookEdit", "Agent", "Task", "Skill"],
                      json_schema=VERIFY_SCHEMA, setting_sources="", bin_name=pcfg.get("bin", "claude"),
                      effort=pcfg.get("effort"))


# --- orchestration ----------------------------------------------------------

def _ts_epoch(ts) -> float:
    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        return dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def month_spend(cfg: dict) -> float:
    """Money spent this calendar month (UTC) on paid routes: this ledger plus the config's
    `budget.extra_ledgers` (JSONL files from other tools that bill the same key; `usd` or `cost_usd`)."""
    start = now().replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
    total = sum(e.get("cost_usd") or 0.0 for e in ledger_read(32)
                if e.get("billing") == "paid" and e.get("role") in ("executor", "verifier")
                and _ts_epoch(e.get("ts")) >= start)
    for extra in (cfg.get("budget") or {}).get("extra_ledgers", []):
        path = Path(extra).expanduser()
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(e, dict) and _ts_epoch(e.get("ts")) >= start:
                total += float(e.get("usd") or e.get("cost_usd") or 0.0)
    return total


def budget_block(cfg: dict, pcfg: dict) -> str | None:
    cap = (cfg.get("budget") or {}).get("monthly_usd")
    if cap is None or pcfg.get("billing", "paid") != "paid":
        return None
    spent = month_spend(cfg)
    return f"monthly budget reached (${spent:.2f} of ${cap:.2f})" if spent >= cap else None


def weekly_pace(statusline: Path) -> tuple[float, float] | None:
    """(share of the weekly quota used, share of the week elapsed), from a statusline JSON with a
    `weekly` window (`used_percent`, `resets_at`). None when the file is missing or stale (> 6 h)."""
    try:
        data = json.loads(statusline.expanduser().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if time.time() - (data.get("fetched_at_unix") or 0) > 6 * 3600:
        return None
    w = next((w for w in data.get("windows", []) if w.get("kind") == "weekly"), None)
    if not w or not w.get("resets_at"):
        return None
    elapsed = 1 - (w["resets_at"] - time.time()) / (7 * 86400)
    return w["used_percent"] / 100, min(max(elapsed, 0.0), 1.0)


def pick_route(cfg: dict) -> dict:
    """Same models, different bill. While the subscription's weekly quota keeps pace with the week, use
    it. When it runs ahead, bill the same work to the API, but only while the month's API spend keeps pace
    with the month. Otherwise, fall back to the free chain."""
    auto = cfg.get("auto") or {}
    sub = {"route": "subscription", "chain": auto.get("subscription_chain") or cfg["chain"],
           "verify": auto.get("subscription_verify")}
    pace = weekly_pace(Path(auto["statusline"])) if auto.get("statusline") else None
    if pace is None:
        return dict(sub, reason="no fresh quota reading: subscription")
    used, elapsed = pace
    margin = auto.get("margin", 0.05)
    if used <= elapsed + margin:
        return dict(sub, reason=f"weekly quota {used:.0%} vs {elapsed:.0%} of the week: subscription")
    cap = (cfg.get("budget") or {}).get("monthly_usd")
    t = now()
    days = (t.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - t.replace(day=1)
    month_frac = (t - t.replace(day=1, hour=0, minute=0, second=0, microsecond=0)) / days
    allowance = cap * min(month_frac + auto.get("budget_lead", 0.1), 1.0) if cap else 0.0
    spent = month_spend(cfg)
    ahead = f"weekly quota {used:.0%} vs {elapsed:.0%} of the week"
    if auto.get("api_chain") and spent < allowance:
        return {"route": "api", "chain": auto["api_chain"], "verify": auto.get("api_verify"),
                "reason": f"{ahead}; API ${spent:.2f} of ${allowance:.2f} allowed so far: API"}
    return {"route": "fallback", "chain": auto.get("fallback_chain") or sub["chain"],
            "verify": auto.get("subscription_verify"),
            "reason": f"{ahead}; API ${spent:.2f} of ${allowance:.2f} allowed so far: fallback"}


def execute_chain(prompt: str, cwd: Path, run_dir: Path, tier: str, cfg: dict, secrets: dict,
                  chain: list[str], run_id: str, round_no: int, hook: str | None,
                  lean: bool = False, subdir: str | None = None, ledger_extra: dict | None = None) -> dict:
    attempts = []
    for prov in chain:
        left = cooldown_left(prov)
        if left:
            attempts.append({"provider": prov, "reason": f"cooldown {left // 60} min"})
            log(f"{prov} skipped: cooldown {left // 60} min")
            continue
        pcfg = cfg["providers"][prov]
        blocked = budget_block(cfg, pcfg)
        if blocked:
            attempts.append({"provider": prov, "reason": blocked})
            log(f"{prov} skipped: {blocked}")
            continue
        rdir = run_dir / (subdir or f"r{round_no}")
        rdir.mkdir(parents=True, exist_ok=True)
        before = git(cwd, "status", "--porcelain")
        t0 = time.monotonic()
        res = run_executor(prov, pcfg, prompt, cwd, rdir, tier, secrets, lean=lean)
        res["provider"], res["seconds"] = prov, int(time.monotonic() - t0)
        # Some executors report an error on their LAST message after doing all the work (e.g. a
        # content filter). If the tree changed, the verifier decides, not the exit code.
        if not res["ok"] and res.get("reason") not in ("quota", "inactivity", "timeout") \
                and git(cwd, "status", "--porcelain") != before:
            res["ok"], res["reason"] = True, f"accepted with warning: {res.get('reason')}"
            log(f"{prov} ended with an error but left changes; passing to verification")
        model = pcfg["models"][tier]
        res["tokens"] = norm_usage(res.get("usage"))
        res["cost_usd"] = attempt_cost(pcfg, model, res)
        if res["cost_usd"] is None and not res["ok"] and res["seconds"] == 0 and not any(res["tokens"].values()):
            res["cost_usd"] = 0.0  # never started (binary not found, missing key): nothing was spent
        ledger_append({"ts": iso(now()), "run_id": run_id, "role": "executor", "provider": prov, "model": model,
                       "billing": pcfg.get("billing", "paid"), "round": round_no, "ok": res["ok"],
                       **res["tokens"], "cost_usd": res["cost_usd"], "seconds": res["seconds"],
                       **(ledger_extra or {})})
        attempt = {k: res.get(k) for k in ("provider", "ok", "reason", "seconds", "cost_usd", "tokens")}
        attempts.append(attempt)
        emit(hook, "attempt", run_id=run_id, round=round_no, **attempt)
        if res["ok"]:
            log(f"{prov} ok {res['seconds']} s · {res['tokens']['input'] + res['tokens']['cached']} in / "
                f"{res['tokens']['output']} out" + (f" · ${res['cost_usd']:.4f}" if res["cost_usd"] else ""))
            return {"result": res, "attempts": attempts}
        if res.get("reason") in ("quota", "inactivity"):
            reset = res.get("reset_s") or 3600
            set_cooldown(prov, reset, res["reason"])
            log(f"{prov} failed: {res['reason']} -> cooldown {reset // 60} min")
        else:
            log(f"{prov} failed: {res.get('reason')}")
    return {"result": None, "attempts": attempts}


def run_goldfish(context: str, tasks: list[dict], cwd: Path, run_dir: Path, tier: str, cfg: dict, secrets: dict,
                 run_id: str, hook: str | None, check_timeout: int) -> dict:
    """One fresh executor per task, each seeing only the shared context and its own task. A failing
    `check:` gets one more fresh attempt with the failure output; a task that still fails stops the run
    before the (expensive) review."""
    attempts, results = [], []
    for n, task in enumerate(tasks, 1):
        failure, ok, out, tries = None, False, "", 0
        for tries in (1, 2):
            ex = execute_chain(build_goldfish_prompt(context, task, failure), cwd, run_dir, tier, cfg, secrets,
                               cfg["chain"], run_id, 1, hook, lean=True, subdir=f"r1-t{n}-a{tries}",
                               ledger_extra={"task": n, "mode": "goldfish"})
            attempts += [dict(a, task=n) for a in ex["attempts"]]
            if not ex["result"]:
                results.append({"n": n, "title": task["title"], "ok": False, "check": task["check"],
                                "output": "no executor available", "tries": tries})
                return {"ok": False, "attempts": attempts, "tasks": results}
            if not task["check"]:
                ok, out = True, "(no check)"
                break
            ok, out = run_check(task["check"], cwd, check_timeout)
            if ok:
                findings = audit_test_diff(git(cwd, "diff"))
                if findings:
                    ok = False
                    out = (out + "\n" if out else "") + "audit_test_diff:\n" + "\n".join(findings)
            log(f"task {n} check {'ok' if ok else 'FAILED'}: {task['check']}")
            if ok:
                break
            failure = (task["check"], out[-2500:])
        results.append({"n": n, "title": task["title"], "ok": ok, "check": task["check"],
                        "output": out[-1500:], "tries": tries})
        emit(hook, "task", run_id=run_id, task=n, ok=ok, tries=tries)
        if not ok:
            return {"ok": False, "attempts": attempts, "tasks": results}
    return {"ok": True, "attempts": attempts, "tasks": results}


def write_report(run_dir: Path, summary: dict) -> Path:
    lines = [f"# execute-cheaper — {summary['run_id']}", "",
             f"- cwd: {summary['cwd']} · tier: {summary['tier']}",
             f"- plan: {summary['plan']}", f"- result: **{summary['status']}**", ""]
    for r in summary["rounds"]:
        lines.append(f"## Round {r['round']}")
        for a in r["attempts"]:
            extra = f" · {a['seconds']} s" if a.get("seconds") is not None else ""
            t = a.get("tokens") or {}
            if t and any(t.values()):
                extra += f" · {t['input'] + t['cached']:,} in ({t['cached']:,} cached) / {t['output']:,} out"
            extra += f" · ${a['cost_usd']:.4f}" if a.get("cost_usd") else ""
            status = "OK" if a.get("ok") else str(a.get("reason"))
            if a.get("ok") and a.get("reason"):
                status += f" ({a['reason'][:160]})"
            lines.append(f"- {a['provider']}: {status}{extra}")
        for t in r.get("tasks") or []:
            lines.append(f"- task {t['n']} {'OK' if t['ok'] else 'FAILED'} ({t['tries']} tr{'y' if t['tries'] == 1 else 'ies'})"
                         f": {t['title']}" + (f" · check `{t['check']}`" if t.get("check") else " · no check"))
            if not t["ok"]:
                lines += ["```", t["output"][-1500:], "```"]
        if r.get("executor_report"):
            lines += ["", "Executor report:", "```", r["executor_report"][:3000], "```"]
        v = r.get("verify")
        if v:
            vt = r.get("verifier_tokens") or {}
            vtxt = (f" · {vt.get('input', 0) + vt.get('cached', 0):,} in ({vt.get('cached', 0):,} cached)"
                    f" / {vt.get('output', 0):,} out"
                    f" · ${r.get('verifier_cost') or 0:.4f}") if vt else ""
            lines += ["", f"Verification ({v.get('by', '?')}): **{v.get('verdict', '?')}** — {v.get('summary', '')}{vtxt}"]
            for k in ("missing", "out_of_scope", "regressions"):
                for item in v.get(k, []) or []:
                    lines.append(f"- {k}: {item}")
            for c in v.get("checks_run", []) or []:
                lines.append(f"- check: {c}")
        lines.append("")
    lines.append(f"Cost: ${summary['cost']['paid']:.4f} paid · ${summary['cost']['subscription']:.4f} "
                 f"subscription-equivalent · {summary['cost']['unpriced']} unpriced "
                 f"attempt{'' if summary['cost']['unpriced'] == 1 else 's'}")
    lines.append(f"Artifacts: {run_dir}")
    path = run_dir / "report.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def tty_summary(summary: dict, changed: list[str], report: Path) -> str:
    ok = summary["status"] == "verified OK"
    mark = "\033[32m✔\033[0m" if ok else "\033[33m✘\033[0m"
    c = summary["cost"]
    home = str(Path.home())
    path = str(report).replace(home, "~", 1) if str(report).startswith(home) else str(report)
    lines = [f"{mark} {summary['status']} · {len(summary['rounds'])} round{'s' if len(summary['rounds']) != 1 else ''}"
             f" · {summary['elapsed_s']} s",
             f"  cost    ${c['paid']:.2f} paid · ${c['subscription']:.2f} on subscriptions",
             f"  files   {', '.join(changed) or 'none'}",
             f"  report  {path}"]
    return "\n".join(lines)


def run_costs(run_id: str) -> dict:
    paid = sub = 0.0
    unpriced = 0
    for e in ledger_read(3650):
        if e.get("run_id") != run_id or e.get("role") == "run":
            continue
        c = e.get("cost_usd")
        if c is None:
            unpriced += 1
        elif e.get("billing") == "subscription":
            sub += c
        else:
            paid += c
    return {"paid": paid, "subscription": sub, "unpriced": unpriced}


def cmd_run(args: argparse.Namespace) -> int:
    if not CONFIG_PATH.exists():
        raise ConfigError(f"no config at {CONFIG_PATH}: run `execute-cheaper init` first")
    cfg = load_config()
    route = None
    if args.chain == "auto" or (not args.chain and (cfg.get("auto") or {}).get("default")):
        route = pick_route(cfg)
        cfg["chain"] = route["chain"]
        if route.get("verify") and not (args.verify or getattr(args, "elephant", None)):
            cfg["verify"].update(provider=route["verify"], model=None)
        log(f"route: {route['reason']}")
    elif args.chain:
        cfg["chain"] = [c.strip() for c in args.chain.split(",") if c.strip()]
    verify_off = args.verify == "none"
    if getattr(args, "elephant", None):
        args.verify = args.elephant
        verify_off = args.verify == "none"
    if args.verify and not verify_off and args.verify != cfg["verify"].get("provider"):
        # A model pinned for the configured verifier means nothing to another provider.
        cfg["verify"].update(provider=args.verify, model=None)
    if not verify_off and not cfg["verify"].get("provider"):
        raise ConfigError("no verifier configured: set verify.provider in config or pass --verify none")
    errs = validate_config(cfg)
    if errs:
        raise ConfigError("\n".join(errs))
    secrets = load_env()
    cwd = Path(args.cwd or os.getcwd()).resolve()
    if not is_git_repo(cwd):
        raise ConfigError(f"{cwd} is not a git repository: the verifier reviews `git diff`. Run `git init` first.")
    plan_path = Path(args.plan).resolve()
    plan = plan_path.read_text(encoding="utf-8")
    goldfish = bool(getattr(args, "goldfish", False))
    checks = plan_checks(plan)
    context, tasks = parse_tasks(plan) if goldfish else ("", [])
    if goldfish and not tasks:
        raise ConfigError("--goldfish needs a plan with `## Task ...` sections (each with an optional `check:` line)")
    hook = args.on_event or cfg.get("on_event")
    run_id = now().strftime("%Y%m%d-%H%M%S") + f"-{re.sub(r'[^A-Za-z0-9_.-]', '_', cwd.name)}"
    run_dir = RUNS_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy(plan_path, run_dir / "plan.md")
    tier = args.tier
    max_rounds = args.max_rounds or cfg["max_rounds"]
    t_start = time.monotonic()
    log(f"run {run_id} · {' → '.join(cfg['chain'])} · verify: {'none' if verify_off else cfg['verify']['provider']}"
        + (f" · tier {tier}" if tier != "flash" else ""))
    summary = {"run_id": run_id, "cwd": str(cwd), "tier": tier, "plan": str(plan_path),
               "status": "pending", "rounds": [], "base": git(cwd, "rev-parse", "HEAD").strip() or None}
    findings = None
    if git(cwd, "status", "--porcelain").strip():
        log("warning: the working tree already had changes; the verifier will see them as part of the diff")
    emit(hook, "run_start", run_id=run_id, cwd=str(cwd), plan=str(plan_path), chain=cfg["chain"], run_dir=str(run_dir))

    for round_no in range(1, max_rounds + 1):
        if goldfish and round_no == 1:
            gf = run_goldfish(context, tasks, cwd, run_dir, tier, cfg, secrets, run_id, hook,
                              args.check_timeout)
            rnd = {"round": 1, "attempts": gf["attempts"], "tasks": gf["tasks"]}
            if not gf["ok"]:
                last = gf["tasks"][-1]
                summary["status"] = ("no executor available" if last["output"] == "no executor available"
                                     else f"goldfish: task {last['n']} check failed")
                summary["rounds"].append(rnd)
                break
        else:
            ex = execute_chain(build_exec_prompt(plan, findings), cwd, run_dir, tier, cfg, secrets, cfg["chain"],
                               run_id, round_no, hook, lean=goldfish,
                               ledger_extra={"mode": "goldfish"} if goldfish else None)
            rnd = {"round": round_no, "attempts": ex["attempts"]}
            if not ex["result"]:
                summary["status"] = "no executor available"
                summary["rounds"].append(rnd)
                break
            rnd["executor_report"] = ex["result"].get("text", "")
        passed, failed = run_plan_checks(checks, cwd, args.check_timeout)
        if failed:
            rnd["verify"] = failed
            summary["rounds"].append(rnd)
            findings = failed
            summary["status"] = "plan checks failed"
            log(f"plan checks failed -> {'repair round' if round_no < max_rounds else 'no rounds left'}")
            continue
        if verify_off:
            summary["status"] = "executed (not verified)"
            summary["rounds"].append(rnd)
            break
        vname = cfg["verify"]["provider"]
        if cooldown_left(vname):
            summary["status"] = f"executed, verification pending ({vname} in cooldown)"
            rnd["verify"] = {"verdict": "pending", "summary": "verifier in cooldown", "by": vname}
            summary["rounds"].append(rnd)
            break
        vpcfg, vmodel = cfg["providers"][vname], verifier_model(cfg)
        vdir = run_dir / f"r{round_no}"
        vdir.mkdir(parents=True, exist_ok=True)  # goldfish rounds write per-task dirs, not r1/
        vr = run_verifier(plan, cwd, vdir, cfg, secrets, base=summary["base"], checks=passed)
        vr["tokens"] = norm_usage(vr.get("usage"))
        vcost = attempt_cost(vpcfg, vmodel, vr) if vr.get("usage") else (0.0 if vr.get("structured") else None)
        ledger_append({"ts": iso(now()), "run_id": run_id, "role": "verifier", "provider": vname, "model": vmodel,
                       "billing": vpcfg.get("billing", "paid"), "round": round_no, "ok": bool(vr.get("structured")),
                       **vr["tokens"], "cost_usd": vcost})
        rnd["verifier_tokens"], rnd["verifier_cost"] = vr["tokens"], vcost
        if not vr.get("ok") or not vr.get("structured"):
            reason = vr.get("reason") or "verifier returned no structured verdict"
            if reason == "quota":
                set_cooldown(vname, vr.get("reset_s", 3600), "quota")
                summary["status"] = f"executed, verification pending ({vname} out of quota)"
            else:
                summary["status"] = f"executed, verification failed: {reason}"
            rnd["verify"] = {"verdict": "pending", "summary": str(reason), "by": vname}
            summary["rounds"].append(rnd)
            break
        v = vr["structured"]
        v["by"] = f"{vname}/{vmodel}"
        rnd["verify"] = v
        summary["rounds"].append(rnd)
        emit(hook, "verify", run_id=run_id, round=round_no, verdict=v["verdict"], summary=v.get("summary", ""))
        if v["verdict"] == "ok":
            log(f"verify ok · {len(v.get('checks_run') or [])} checks run")
            summary["status"] = "verified OK"
            break
        findings = v
        summary["status"] = f"verification: {v['verdict']}"
        log(f"verify {v['verdict']} -> {'repair round' if round_no < max_rounds else 'no rounds left'}")

    summary["elapsed_s"] = int(time.monotonic() - t_start)
    summary["cost"] = run_costs(run_id)
    (run_dir / "run.json").write_text(json.dumps(summary, indent=1, ensure_ascii=False), encoding="utf-8")
    report = write_report(run_dir, summary)
    if summary["status"] == "verified OK":
        code = EXIT_OK
    elif "pending" in summary["status"]:
        code = EXIT_VERIFY_PENDING
    else:
        code = EXIT_NOT_VERIFIED
    changed = (git(cwd, "diff", "--name-only", *([summary["base"]] if summary["base"] else []))
               + git(cwd, "ls-files", "--others", "--exclude-standard")).split()
    # One outcome row per run, so `compare` can weigh executors by result and not only by spend.
    done_by = [a["provider"] for r in summary["rounds"] for a in r["attempts"] if a.get("ok")]
    ledger_append({"ts": iso(now()), "run_id": run_id, "role": "run", "provider": done_by[0] if done_by else None,
                   "plan": str(plan_path), "tier": tier, "status": summary["status"],
                   "rounds": len(summary["rounds"]), "files": len(changed), "seconds": summary["elapsed_s"],
                   "mode": "goldfish" if goldfish else "single", "trial": getattr(args, "trial", None),
                   "route": route["route"] if route else None,
                   "tasks": len(tasks) or None,
                   "verifier": None if verify_off else f"{cfg['verify']['provider']}/{verifier_model(cfg)}"})
    emit(hook, "run_end", run_id=run_id, status=summary["status"], exit_code=code, report=str(report),
         files=changed, elapsed_s=summary["elapsed_s"], cost=summary["cost"])
    print()
    if sys.stdout.isatty():  # a person watching: the short version; pipes, CI and agents get the whole report
        print(tty_summary(summary, changed, report))
    else:
        print(report.read_text(encoding="utf-8"))
    return code


def cmd_verify(args: argparse.Namespace) -> int:
    """Retry only the verification of a previous run (e.g. after the verifier's cooldown)."""
    cfg = load_config()
    run_dir = RUNS_DIR / args.run
    if not (run_dir / "run.json").exists():
        raise ConfigError(f"no such run: {args.run} (see `execute-cheaper status`)")
    if not cfg["verify"].get("provider"):
        raise ConfigError("no verifier configured: set verify.provider in config")
    errs = validate_config(cfg)
    if errs:
        raise ConfigError("\n".join(errs))
    plan = (run_dir / "plan.md").read_text(encoding="utf-8")
    meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    cwd = Path(args.cwd or meta["cwd"])
    vname = cfg["verify"]["provider"]
    if cooldown_left(vname):
        log(f"{vname} in cooldown {cooldown_left(vname) // 60} min")
        return EXIT_VERIFY_PENDING
    vr = run_verifier(plan, cwd, run_dir, cfg, load_env(), label="verify-retry", base=meta.get("base"))
    print(json.dumps(vr.get("structured") or {"reason": vr.get("reason")}, indent=1, ensure_ascii=False))
    return EXIT_OK if (vr.get("structured") or {}).get("verdict") == "ok" else EXIT_NOT_VERIFIED


def route_problems(cfg: dict, secrets: dict) -> list[str]:
    """Chain or verifier providers that can't run as configured: missing CLI or key."""
    out = []
    vp = (cfg.get("verify") or {}).get("provider")
    for role, names in (("chain", cfg.get("chain") or []), ("verifier", [vp] if vp else [])):
        for name in names:
            p = (cfg.get("providers") or {}).get(name)
            if p:
                missing = route_check(p, secrets)["missing"]
                if missing:
                    out.append(f"{role} provider '{name}' can't run yet: {', '.join(missing)}")
    return out


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config()
    secrets = load_env()
    errs = validate_config(cfg)
    problems = route_problems(cfg, secrets)
    vp = cfg["verify"].get("provider")
    used = set(cfg["chain"]) | ({vp} if vp else set())
    if getattr(args, "json", False):
        providers = []
        for name, p in (cfg.get("providers") or {}).items():
            c = route_check(p, secrets)
            providers.append({"name": name, "kind": p.get("kind"), "in_chain": name in cfg["chain"],
                              "verifier": name == vp, "ready": c["ready"], "missing": c["missing"],
                              "cli": c["cli"], "key_env": c["key_env"],
                              "key_source": key_source(c["key_env"], secrets), "cooldown_s": cooldown_left(name)})
        runnable = any(p["ready"] for p in providers if p["in_chain"]) and \
            (not vp or any(p["ready"] for p in providers if p["verifier"]))
        print(json.dumps({"schema": DETECT_SCHEMA, "config_path": str(CONFIG_PATH), "config_exists": CONFIG_PATH.exists(),
                          "env_path": str(ENV_PATH), "chain": cfg["chain"], "verify": vp, "providers": providers,
                          "problems": problems, "errors": errs, "ready": runnable and not errs}, indent=1))
        return EXIT_CONFIG if errs else EXIT_OK
    print(f"config: {CONFIG_PATH} ({'found' if CONFIG_PATH.exists() else 'missing — run `execute-cheaper init`'})")
    print(f"keys:   {ENV_PATH} ({'found' if ENV_PATH.exists() else 'missing'}) + environment")
    print(f"state:  {STATE_DIR}")
    print(f"chain: {cfg['chain']} · verifier: {vp or 'none'} · rounds: {cfg['max_rounds']}")
    for name, p in (cfg.get("providers") or {}).items():
        binary = provider_binary(p)
        if p.get("use_login"):
            auth = "own Claude Code login"
        elif p.get("kind") in ("codex", "agy") or (p.get("kind") == "cli" and not p.get("key_env")):
            auth = f"own {binary} login"
        elif p.get("key_env") or p.get("key_file"):
            auth = f"{p.get('key_env') or p['key_file']} {'present' if provider_key(p, secrets) else 'MISSING'}"
        elif p.get("base_url"):
            auth = f"no key needed ({p['base_url']})"
        else:
            auth = "no auth configured"
        left = cooldown_left(name)
        mark = "*" if name in used else " "
        print(f" {mark} {name} [{p.get('kind')}]: {binary} {'ok' if shutil.which(binary) else 'NOT FOUND'} · {auth}"
              + (f" · cooldown {left // 60} min" if left else ""))
    for w in problems:
        print(f"warning: {w}")
    for e in errs:
        print(f"config error: {e}")
    print(usage_summary(7)[0])
    runs = sorted(RUNS_DIR.glob("*")) if RUNS_DIR.exists() else []
    for r in runs[-5:]:
        rep = r / "report.md"
        line = next((ln for ln in rep.read_text(encoding="utf-8").splitlines() if ln.startswith("- result")), "") \
            if rep.exists() else "(no report)"
        print(f"run {r.name}: {line}")
    return EXIT_CONFIG if errs else EXIT_OK


def usage_summary(days: int) -> tuple[str, dict]:
    rows = [e for e in ledger_read(days) if e.get("role") in ("executor", "verifier", "planner")]  # calls
    agg: dict[str, dict] = {}
    for e in rows:
        a = agg.setdefault(e["provider"], {"calls": 0, "input": 0, "cached": 0, "output": 0, "cost": 0.0,
                                           "billing": e.get("billing", "paid"), "runs": set()})
        a["calls"] += 1
        a["input"] += e.get("input", 0)
        a["cached"] += e.get("cached", 0)
        a["output"] += e.get("output", 0)
        a["cost"] += e.get("cost_usd") or 0.0
        a["runs"].add(e.get("run_id"))
    lines = [f"execute-cheaper · last {days} days · {len({e.get('run_id') for e in rows})} runs"]
    paid = 0.0
    for prov, a in sorted(agg.items()):
        unit = "subscription-equivalent" if a["billing"] == "subscription" else "paid"
        if a["billing"] != "subscription":
            paid += a["cost"]
        lines.append(f"- {prov}: {a['calls']} calls · {a['input'] + a['cached']:,} in ({a['cached']:,} cached) / "
                     f"{a['output']:,} out · ${a['cost']:.4f} {unit}")
    lines.append(f"Total paid: ${paid:.4f}")
    return "\n".join(lines), {k: {**v, "runs": len(v["runs"])} for k, v in agg.items()}


def compare_summary(days: int, by: str = "provider") -> tuple[str, dict]:
    """Runs side by side, grouped by executor (`provider`), `mode` (single/goldfish) or `trial` label:
    outcome, what executing and verifying cost, cost per verified run and the human score (`rate`)."""
    rows = ledger_read(days)
    spend: dict[str, dict] = {}
    for e in rows:
        if e.get("role") in ("executor", "verifier"):
            r = spend.setdefault(e["run_id"], {"executor": 0.0, "verifier": 0.0, "tokens_out": 0})
            r[e["role"]] += e.get("cost_usd") or 0.0
            if e["role"] == "executor":
                r["tokens_out"] += e.get("output", 0)
    scores = {e["run_id"]: e["score"] for e in rows if e.get("role") == "rating"}  # the last rating wins
    default = {"mode": "single"}.get(by, "none")
    agg: dict[str, dict] = {}
    for e in rows:
        if e.get("role") != "run":
            continue
        a = agg.setdefault(e.get(by) or default, {"runs": 0, "ok": 0, "rounds": 0, "seconds": [], "executor_usd": 0.0,
                                                  "verifier_usd": 0.0, "tokens_out": 0, "scores": []})
        sp = spend.get(e["run_id"], {})
        a["runs"] += 1
        a["ok"] += e.get("status") == "verified OK"
        a["rounds"] += e.get("rounds", 0)
        a["seconds"].append(e.get("seconds", 0))
        a["executor_usd"] += sp.get("executor", 0.0)
        a["verifier_usd"] += sp.get("verifier", 0.0)
        a["tokens_out"] += sp.get("tokens_out", 0)
        if e["run_id"] in scores:
            a["scores"].append(scores[e["run_id"]])
    lines = [f"execute-cheaper compare by {by} · last {days} days",
             f"| {by} | runs | verified OK | rounds/run | median s | executor $ | verifier $ | $/verified "
             "| out tokens | human score |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for name, a in sorted(agg.items()):
        secs = sorted(a.pop("seconds"))
        a["median_s"] = secs[len(secs) // 2] if secs else 0
        a["usd_per_verified"] = (a["executor_usd"] + a["verifier_usd"]) / a["ok"] if a["ok"] else None
        sc = a.pop("scores")
        a["human_score"] = round(sum(sc) / len(sc), 2) if sc else None
        a["rated"] = len(sc)
        per_ok = "-" if a["usd_per_verified"] is None else f"{a['usd_per_verified']:.3f}"
        human = "-" if not sc else f"{a['human_score']} ({len(sc)})"
        lines.append(f"| {name} | {a['runs']} | {a['ok']}/{a['runs']} | {a['rounds'] / a['runs']:.1f} | {a['median_s']} "
                     f"| {a['executor_usd']:.3f} | {a['verifier_usd']:.3f} | {per_ok} | {a['tokens_out']} | {human} |")
    lines.append("Executor $ for subscription providers is Claude Code's pay-as-you-go equivalent, not money spent.")
    return "\n".join(lines), agg


def cmd_compare(args: argparse.Namespace) -> int:
    text, agg = compare_summary(args.days, args.by)
    print(json.dumps(agg, indent=1) if args.json else text)
    return EXIT_OK


def cmd_rate(args: argparse.Namespace) -> int:
    """A person's 1-5 score for a run's result: the number the verifier cannot give (was it worth merging?)."""
    if not 1 <= args.score <= 5:
        raise ConfigError("score must be 1-5")
    if not any(e.get("run_id") == args.run and e.get("role") == "run" for e in ledger_read(3650)):
        raise ConfigError(f"no run {args.run} in the ledger (see `execute-cheaper status`)")
    ledger_append({"ts": iso(now()), "run_id": args.run, "role": "rating", "score": args.score, "note": args.note})
    print(f"rated {args.run}: {args.score}/5")
    return EXIT_OK


# USD per million tokens: input, output, cache read, cache write 5 min, cache write 1 h. Opus/Sonnet fitted on
# billed `claude -p` runs, Haiku/Fable/Mythos solved from billed calls (2026-10-30).
CLAUDE_PRICES = {
    "haiku": (0.10, 0.50, 0.01, 0.125, 0.20),
    "sonnet": (2.0, 10.0, 0.10, 2.5, 4.0),
    "opus": (4.0, 20.0, 0.20, 5.0, 8.0),
    "fable": (10.0, 50.0, 0.25, 12.5, 20.0),
    "mythos": (10.0, 50.0, 0.25, 12.5, 20.0),
}


def usage_usd(family: str, u: dict) -> float:
    pin, pout, pread, pw5, pw1 = CLAUDE_PRICES[family]
    cc = u.get("cache_creation") or {}
    w1 = cc.get("ephemeral_1h_input_tokens", 0) or 0
    w5 = (u.get("cache_creation_input_tokens", 0) or 0) - w1
    return (u.get("input_tokens", 0) * pin + u.get("output_tokens", 0) * pout +
            u.get("cache_read_input_tokens", 0) * pread + w5 * pw5 + w1 * pw1) / 1e6


def quota_summary(days: int, projects_dir: Path, statusline: Path | None) -> tuple[str, dict]:
    """What interactive Claude Code costs at list prices, from the session transcripts: per project, model
    family, and main thread vs subagents. The baseline a cheaper workflow has to beat."""
    since = time.time() - days * 86400
    seen: set[str] = set()
    agg: dict[tuple, float] = {}
    for f in projects_dir.glob("**/*.jsonl"):
        if f.stat().st_mtime < since:
            continue
        project = f.relative_to(projects_dir).parts[0]
        where = "sub" if "subagents" in f.parts else "main"
        for line in f.open(encoding="utf-8", errors="replace"):
            if '"usage"' not in line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            m = r.get("message") if isinstance(r, dict) else None
            if not isinstance(m, dict) or not m.get("usage") or not m.get("id") or m["id"] in seen:
                continue
            if _ts_epoch(r.get("timestamp")) < since:
                continue
            family = next((k for k in CLAUDE_PRICES if k in (m.get("model") or "")), None)
            if not family:
                continue
            seen.add(m["id"])
            key = (project, family, where)
            agg[key] = agg.get(key, 0.0) + usage_usd(family, m["usage"])
    total = sum(agg.values())
    by_family: dict[str, float] = {}
    by_where: dict[str, float] = {}
    by_project: dict[str, float] = {}
    for (proj, fam, where), v in agg.items():
        by_family[fam] = by_family.get(fam, 0.0) + v
        by_where[where] = by_where.get(where, 0.0) + v
        by_project[proj] = by_project.get(proj, 0.0) + v
    data = {"days": days, "total_usd_eq": round(total, 2), "family": by_family, "where": by_where,
            "project": by_project}
    pct = lambda v: f"{v / total:.0%}" if total else "-"  # noqa: E731
    lines = [f"Claude Code at list prices · last {days} days · ${total:,.0f} equivalent"]
    if statusline and statusline.exists():
        windows = json.loads(statusline.read_text()).get("windows", [])
        weekly = next((w for w in windows if w.get("kind") == "weekly"), None)
        if weekly:
            data["weekly_used_percent"] = weekly["used_percent"]
            resets = iso(dt.datetime.fromtimestamp(weekly["resets_at"], dt.UTC))
            lines.append(f"weekly quota now at {weekly['used_percent']:.0f} % (resets {resets})")

    def share(d: dict) -> str:
        return " · ".join(f"{k} ${v:,.0f} ({pct(v)})" for k, v in sorted(d.items(), key=lambda x: -x[1]))
    lines.append("model:     " + share(by_family))
    lines.append("thread:    " + share(by_where))
    lines.append("top projects:")
    for proj, v in sorted(by_project.items(), key=lambda x: -x[1])[:10]:
        lines.append(f"  {proj[:60]:60} ${v:,.0f} ({pct(v)})")
    return "\n".join(lines), data


def cmd_route(args: argparse.Namespace) -> int:
    route = pick_route(load_config())
    print(json.dumps(route, indent=1) if args.json else f"{route['route']}: {' → '.join(route['chain'])}"
          + (f" · verify {route['verify']}" if route.get("verify") else "") + f"\n{route['reason']}")
    return EXIT_OK


def cmd_plan(args: argparse.Namespace) -> int:
    """The elephant writes the goldfish plan: read-only, billed by the same route as the executors."""
    cfg = load_config()
    route = pick_route(cfg)
    planners = cfg.get("planner") or {}
    name = args.planner or planners.get(route["route"]) or planners.get("subscription")
    if not name or name not in cfg["providers"]:
        raise ConfigError("no planner: set planner.subscription / planner.api in config or pass --planner")
    pcfg = cfg["providers"][name]
    if pcfg.get("kind") != "claude":
        raise ConfigError(f"planner '{name}' must be a 'claude' provider")
    budget = args.max_budget if args.max_budget is not None else pcfg.get("max_budget_usd")
    goal = Path(args.goal[1:]).read_text(encoding="utf-8") if args.goal.startswith("@") else args.goal
    cwd = Path(args.cwd or os.getcwd()).resolve()
    run_id = now().strftime("%Y%m%d-%H%M%S") + "-plan"
    run_dir = RUNS_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    secrets = load_env()
    key = provider_key(pcfg, secrets)
    model = pcfg["models"][args.tier]
    env, config_dir = claude_env(pcfg, key, model)
    sfile = run_dir / "planner-settings.json"
    sfile.write_text(json.dumps(executor_profile_settings()), encoding="utf-8")
    log(f"plan by {name}/{model} · route {route['route']} ({route['reason']})"
        + (f" · budget ${budget:g}" if budget else ""))
    if len(goal) > PLAN_GOAL_WARN_CHARS:
        log(f"warning: goal is {len(goal)} chars (> {PLAN_GOAL_WARN_CHARS}); a goal this big tends to burn the "
            "planner budget exploring. Consider splitting it into several plans or raising --max-budget.")
    # "project": the repo's own CLAUDE.md and settings are what a planner needs; the user's are not.
    res = run_claude(PLANNER_PROMPT.replace("{budget}", f"${budget:g}" if budget else "unlimited") + "\n## Goal\n" + goal, cwd, run_dir, "planner", model=model, env=env,
                     config_dir=config_dir, timeout_s=pcfg.get("timeout_s", 1800), setting_sources="project",
                     tools=PLANNER_TOOLS, settings_file=sfile, max_budget=budget,
                     bin_name=pcfg.get("bin", "claude"), effort=pcfg.get("effort"))
    tokens = norm_usage(res.get("usage"))
    cost = attempt_cost(pcfg, model, res)
    ledger_append({"ts": iso(now()), "run_id": run_id, "role": "planner", "provider": name, "model": model,
                   "billing": pcfg.get("billing", "paid"), "ok": res["ok"], **tokens, "cost_usd": cost,
                   "route": route["route"], "trial": args.trial})
    if not res["ok"] or not TASK_RE.search(res.get("text") or ""):
        reason = res.get("reason") or "no `## Task` sections in its answer"
        hint = ""
        if res.get("subtype") == "error_max_budget_usd":
            hint = (f"\nThe planner ran out of budget while exploring and wrote no plan. Next: re-run with a higher "
                    f"--max-budget (now {budget:g}), or split the goal and plan the first slice only.")
        partial = (res.get("text") or "").strip()
        if partial:
            pf = Path(args.out).resolve().with_suffix(".partial.md")
            pf.write_text(partial + "\n", encoding="utf-8")
            hint += f"\nPartial answer saved to {pf}"
        raise ConfigError(f"planner failed: {reason}{hint}\nrun dir: {run_dir}")
    out = Path(args.out).resolve()
    out.write_text(res["text"].strip() + "\n", encoding="utf-8")
    _, tasks = parse_tasks(res["text"])
    print(f"{out} · {len(tasks)} tasks · {name}/{model}" + (f" · ${cost:.3f}" if cost else ""))
    return EXIT_OK


def cmd_quota(args: argparse.Namespace) -> int:
    base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    projects = Path(args.projects_dir).expanduser() if args.projects_dir else base / "projects"
    text, data = quota_summary(args.days, projects, Path(args.statusline).expanduser() if args.statusline else None)
    if args.snapshot:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(STATE_DIR / "quota.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": iso(now()), "trial": args.trial, **data}, ensure_ascii=False) + "\n")
    print(json.dumps(data, indent=1) if args.json else text)
    return EXIT_OK


def cmd_usage(args: argparse.Namespace) -> int:
    text, agg = usage_summary(args.days)
    print(json.dumps(agg, indent=1) if args.json else text)
    return EXIT_OK


def cmd_cooldown(args: argparse.Namespace) -> int:
    state = load_state()
    if args.clear:
        state["cooldowns"].pop(args.provider, None)
        save_state(state)
        print(f"cooldown {args.provider} cleared")
    else:
        set_cooldown(args.provider, args.minutes * 60, "manual")
        print(f"cooldown {args.provider} {args.minutes} min")
    return EXIT_OK


# --- init: the routes each user picks --------------------------------------

# Built-in presets `init` can offer (EXAMPLE_CONFIG providers): vendor family and a one-line description.
# The family keeps the default verifier out of the executor's own family.
ROUTE_INFO: dict[str, tuple[str, str]] = {
    "codex": ("openai", "Codex CLI on your ChatGPT login"),
    "copilot": ("github", "GitHub Copilot CLI on your Copilot plan"),
    "opencode": ("opencode", "opencode CLI (free models by default, or any provider it has)"),
    "cursor": ("cursor", "Cursor CLI (cursor-agent) on your Cursor plan"),
    "agy": ("google", "Google Antigravity CLI on your Google plan"),
    "openrouter": ("openrouter", "Claude Code on OpenRouter (DeepSeek, GLM...), API key"),
    "deepseek": ("deepseek", "Claude Code on the DeepSeek API, API key"),
    "zai": ("zai", "Claude Code on the Z.ai GLM API, API key"),
    "anthropic": ("anthropic", "Claude Code on an Anthropic API key"),
    "claude-login": ("anthropic", "your own Claude Code login (subscription)"),
    "ollama": ("local", "Claude Code on a local model server"),
}
# Offered, never picked by default.
OPT_IN: dict[str, str] = {
    "agy": "opt-in: Google's Antigravity terms restrict use with third-party tools; read them before you script it",
    "opencode": "opt-in: its default models are opencode's free ones; check their data terms or set your own models",
    "cursor": "opt-in: preset not yet run end to end by the author; flags from Cursor's CLI docs",
    "ollama": "opt-in: needs a server at http://localhost:11434 (Ollama, LM Studio, vLLM, llama.cpp, LiteLLM)",
}
VERIFIER_PREFERENCE = ("claude-login", "codex", "anthropic")
DETECT_SCHEMA = 1


def provider_binary(p: dict) -> str:
    if p.get("bin"):
        return p["bin"]
    if p.get("kind") == "cli" and p.get("cmd"):
        return p["cmd"][0]
    return p.get("kind") or "?"


def key_source(name: str | None, secrets: dict) -> str | None:
    """Where a key is set: 'env', '.env' or None. Never the value."""
    if not name:
        return None
    if os.environ.get(name):
        return "env"
    return ".env" if secrets.get(name) else None


def route_check(p: dict, secrets: dict) -> dict:
    binary = provider_binary(p)
    missing = [] if shutil.which(binary) else [f"no `{binary}` CLI"]
    if p.get("key_env") and not key_source(p["key_env"], secrets):
        missing.append(f"no {p['key_env']}")
    return {"cli": binary, "key_env": p.get("key_env"), "ready": not missing, "missing": missing}


def suggest_verifier(chain: list[str], candidates: list[str]) -> str | None:
    """First verifier-capable candidate outside the chain's families; else the first one; else None."""
    providers = EXAMPLE_CONFIG["providers"]
    ok = [n for n in candidates if providers.get(n, {}).get("kind") in VERIFIER_KINDS and n not in OPT_IN]
    ok.sort(key=lambda n: VERIFIER_PREFERENCE.index(n) if n in VERIFIER_PREFERENCE else len(VERIFIER_PREFERENCE))
    families = {ROUTE_INFO.get(n, (n,))[0] for n in chain}
    return next((n for n in ok if ROUTE_INFO.get(n, (n,))[0] not in families), ok[0] if ok else None)


def detect(secrets: dict) -> dict:
    """What `init` can offer on this machine. Stable JSON (`init --detect --json`); key names, never values."""
    routes = []
    for name, p in EXAMPLE_CONFIG["providers"].items():
        family, about = ROUTE_INFO.get(name, (name, ""))
        routes.append({"name": name, "kind": p["kind"], "family": family, "billing": p.get("billing"),
                       "about": about, "can_verify": p["kind"] in VERIFIER_KINDS, "opt_in": name in OPT_IN,
                       "note": OPT_IN.get(name), **route_check(p, secrets)})
    ready = [r["name"] for r in routes if r["ready"]]
    chain = [n for n in ready if n not in OPT_IN and n != "claude-login"] or [n for n in ready if n == "claude-login"]
    clis = sorted({r["cli"] for r in routes})
    keys = sorted({r["key_env"] for r in routes if r["key_env"]})
    return {
        "schema": DETECT_SCHEMA,
        "config_path": str(CONFIG_PATH),
        "config_exists": CONFIG_PATH.exists(),
        "env_path": str(ENV_PATH),
        "clis": {c: bool(shutil.which(c)) for c in clis},
        "keys": {k: key_source(k, secrets) for k in keys},
        "routes": routes,
        "suggested": {"chain": chain, "verify": suggest_verifier(chain, ready)},
        "warnings": [f"{n}: {note}" for n, note in OPT_IN.items()],
    }


def detect_table(found: dict) -> str:
    lines = ["  #  route         status                          what it is"]
    for i, r in enumerate(found["routes"], 1):
        status = "ready" if r["ready"] else ", ".join(r["missing"])
        if r["opt_in"]:
            status += " · opt-in"
        lines.append(f"  {i:<2} {r['name']:<13} {status:<31} {r['about']}")
    lines += [f"  note {w}" for w in found["warnings"]]
    lines.append("  more (Gemini CLI, opencode on coding plans): presets in the repo's examples/providers/")
    return "\n".join(lines)


def parse_routes(answer: str, names: list[str]) -> list[str]:
    """'1,codex' -> ['copilot'...]: names or 1-based numbers from the detection table."""
    out = []
    for tok in (t.strip() for t in answer.split(",")):
        if not tok:
            continue
        if tok.isdigit() and 1 <= int(tok) <= len(names):
            tok = names[int(tok) - 1]
        if tok not in names:
            raise ConfigError(f"unknown route '{tok}' (choose from: {', '.join(names)})")
        if tok not in out:
            out.append(tok)
    return out


def ask(prompt: str, default: str, parse):
    while True:
        try:
            answer = input(f"{prompt} [{default or 'none'}]: ").strip()
        except EOFError as e:
            raise ConfigError("init cancelled: no answer on stdin (or pass --yes / --chain)") from e
        try:
            return parse(answer or default)
        except ConfigError as e:
            print(f"  {e}")


def ask_routes(found: dict) -> tuple[list[str], str | None]:
    """Interactive init: the detection table, then the chain and the verifier, with defaults."""
    names = [r["name"] for r in found["routes"]]
    ready = [r["name"] for r in found["routes"] if r["ready"]]
    print("execute-cheaper init: pick the routes your plans run on.\n")
    print(detect_table(found) + "\n")

    def pick_chain(answer: str) -> list[str]:
        chain = parse_routes(answer, names)
        errs = check_choice(chain, None, found)[0]
        if errs:
            raise ConfigError("; ".join(errs))
        return chain

    chain = ask("Executors, in order (names or numbers, comma-separated)", ",".join(found["suggested"]["chain"]),
                pick_chain)

    def pick_verifier(answer: str) -> str | None:
        if answer == "none":
            return None
        verify = (parse_routes(answer, names) or [None])[0]
        errs = check_choice(chain, verify, found)[0]
        if errs:
            raise ConfigError("; ".join(errs))
        return verify

    return chain, ask("Verifier (a claude or codex route, or none)", suggest_verifier(chain, ready) or "none",
                      pick_verifier)


def check_choice(chain: list[str], verify: str | None, found: dict) -> tuple[list[str], list[str]]:
    """(errors, warnings) for a chosen chain + verifier."""
    routes = {r["name"]: r for r in found["routes"]}
    errs, warns = [], []
    if not chain:
        errs.append("no executor chosen")
    for n in chain + ([verify] if verify else []):
        r = routes.get(n)
        if r is None:
            errs.append(f"unknown route '{n}' (choose from: {', '.join(routes)})")
        elif any(m.endswith(" CLI") for m in r["missing"]):
            errs.append(f"{n}: {', '.join(r['missing'])}: install it or leave it out")
        elif r["missing"]:
            warns.append(f"{n}: {', '.join(r['missing'])} yet: put it in {ENV_PATH} or the environment")
    if verify and verify in routes and not routes[verify]["can_verify"]:
        errs.append(f"verifier '{verify}' must be a claude or codex route (the verdict needs a JSON schema)")
    if verify and verify in routes and routes[verify]["family"] in {routes[n]["family"] for n in chain if n in routes}:
        warns.append(f"verifier '{verify}' is in the same family as an executor: it may go easy on its own work")
    return errs, warns


def build_config(chain: list[str], verify: str | None) -> dict:
    cfg = json.loads(json.dumps(EXAMPLE_CONFIG))
    keep = set(chain) | ({verify} if verify else set())
    cfg["chain"] = chain
    cfg["verify"]["provider"] = verify
    cfg["providers"] = {n: p for n, p in cfg["providers"].items() if n in keep}
    return cfg


def write_env_template(cfg: dict, secrets: dict) -> list[str]:
    """Add an empty KEY= line for each key the chosen routes need and nobody has set. Returns those names."""
    needed = sorted({p["key_env"] for p in cfg["providers"].values()
                     if p.get("key_env") and not key_source(p["key_env"], secrets)})
    text = ENV_PATH.read_text(encoding="utf-8") if ENV_PATH.exists() else \
        "# API keys for execute-cheaper providers (KEY=value, no export).\n"
    listed = {ln.split("=", 1)[0].strip() for ln in text.splitlines() if "=" in ln and not ln.lstrip().startswith("#")}
    add = [k for k in needed if k not in listed]
    if add or not ENV_PATH.exists():
        ENV_PATH.write_text(text + ("" if text.endswith("\n") else "\n") + "".join(f"{k}=\n" for k in add),
                            encoding="utf-8")
    ENV_PATH.chmod(0o600)
    return needed


def write_profile(force: bool) -> None:
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    settings = PROFILE_DIR / "settings.json"
    if not settings.exists() or force:
        settings.write_text(json.dumps(executor_profile_settings(), indent=2) + "\n", encoding="utf-8")
    onboarding = PROFILE_DIR / ".claude.json"
    if not onboarding.exists():
        # Skip Claude Code's interactive first-run screens in -p mode.
        onboarding.write_text('{"hasCompletedOnboarding": true}\n', encoding="utf-8")
    (PROFILE_DIR / "CLAUDE.md").write_text(EXECUTOR_PROFILE_CLAUDE_MD, encoding="utf-8")


def init_result(args: argparse.Namespace, code: int, **data) -> int:
    if args.json:
        print(json.dumps({"ok": code == EXIT_OK, "config_path": str(CONFIG_PATH), "env_path": str(ENV_PATH), **data},
                         indent=1))
    else:
        for w in data.get("warnings") or []:
            print(f"warning: {w}")
        for e in data.get("errors") or []:
            print(f"execute-cheaper init: {e}", file=sys.stderr)
    return code


def cmd_init(args: argparse.Namespace) -> int:
    """Detect the CLIs and keys on this machine, let the user pick the chain and the verifier, write only
    those providers, the .env lines they need and the isolated Claude Code profile. Idempotent."""
    secrets = load_env()
    found = detect(secrets)
    if args.detect:
        print(json.dumps(found, indent=1) if args.json else detect_table(found))
        return EXIT_OK
    names = [r["name"] for r in found["routes"]]
    ready = [r["name"] for r in found["routes"] if r["ready"]]
    sug = found["suggested"]
    explicit = args.chain is not None or args.verify is not None
    if explicit:
        try:
            chain = parse_routes(args.chain, names) if args.chain is not None else sug["chain"]
            verify = None if args.verify == "none" else \
                parse_routes(args.verify, names)[0] if args.verify else suggest_verifier(chain, ready)
        except (ConfigError, IndexError) as e:
            return init_result(args, EXIT_CONFIG, written=False, errors=[str(e) or "empty --verify"])
    if CONFIG_PATH.exists() and not args.force:
        current = load_config()
        cur_verify = (current.get("verify") or {}).get("provider")
        if explicit and (current.get("chain") != chain or cur_verify != verify):
            return init_result(args, EXIT_CONFIG, written=False, errors=[
                f"{CONFIG_PATH} exists with chain {current.get('chain')} and verifier {cur_verify}: "
                "pass --force to replace it"])
        write_profile(False)
        if not args.json:
            print(f"kept {CONFIG_PATH} (use --force to overwrite)")
        return init_result(args, EXIT_OK, written=False, chain=current.get("chain"), verify=cur_verify)
    if not explicit:
        if not sug["chain"]:
            return init_result(args, EXIT_CONFIG, written=False, errors=[
                "nothing usable found: install codex, copilot or claude (Claude Code), or set one of "
                f"{', '.join(found['keys'])} in the environment or {ENV_PATH}, then run init again"])
        if not args.yes and not args.json and sys.stdin.isatty():
            chain, verify = ask_routes(found)
        else:
            chain, verify = sug["chain"], sug["verify"]
            if not args.yes and not args.json:
                print("no terminal: using the detected routes (choose with --chain/--verify; --yes silences this)")
    errs, warns = check_choice(chain, verify, found)
    if errs:
        return init_result(args, EXIT_CONFIG, written=False, errors=errs, warnings=warns)
    if verify is None:
        warns.append("no verifier: `run` needs --verify none until you add a claude or codex route")
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    cfg = build_config(chain, verify)
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    keys = write_env_template(cfg, secrets)
    write_profile(args.force)
    if not args.json:
        print(f"wrote {CONFIG_PATH}: chain {' → '.join(chain)} · verifier {verify or 'none'}")
        for k in keys:
            print(f"fill {k} in {ENV_PATH} (or export it), then check with `execute-cheaper status`")
        print(f"executor profile: {PROFILE_DIR}")
    return init_result(args, EXIT_OK, written=True, chain=chain, verify=verify, keys_to_fill=keys, warnings=warns)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="execute-cheaper", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"execute-cheaper {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init", help="detect your CLIs and keys, pick the chain and verifier, write the config")
    i.add_argument("--detect", action="store_true", help="only print what was found (writes nothing)")
    i.add_argument("--chain", default=None, help="comma-separated executor routes, in order (skips the questions)")
    i.add_argument("--verify", default=None, help="verifier route, or 'none' (default: one from another family)")
    i.add_argument("--yes", action="store_true", help="accept the detected chain and verifier without asking")
    i.add_argument("--json", action="store_true", help="machine-readable output (for agents)")
    i.add_argument("--force", action="store_true", help="overwrite an existing config.json")
    i.set_defaults(func=cmd_init)
    r = sub.add_parser("run", help="execute a plan along the provider chain, then verify")
    r.add_argument("--plan", required=True, help="Markdown file with the plan (the contract)")
    r.add_argument("--cwd", default=None, help="target git repo (default: current directory)")
    r.add_argument("--tier", choices=TIERS, default="flash", help="which model of each provider to use")
    r.add_argument("--chain", default=None, help="comma-separated provider order, or `auto` (see `route`)")
    r.add_argument("--verify", default=None, help="verifier provider name, or 'none'")
    r.add_argument("--max-rounds", type=int, default=None, help="execution+verification rounds (default 2)")
    r.add_argument("--on-event", default=None, help="shell command that receives each event as JSON on stdin")
    r.add_argument("--goldfish", action="store_true",
                   help="one fresh, lean executor per `## Task` section; each task's `check:` runs before the review")
    r.add_argument("--elephant", default=None, help="provider that reviews the combined diff (alias of --verify)")
    r.add_argument("--check-timeout", type=int, default=600, help="seconds per task check (goldfish)")
    r.add_argument("--trial", default=None, help="label stored with the run, to compare workflows over weeks")
    r.set_defaults(func=cmd_run)
    v = sub.add_parser("verify", help="re-run only the verification of a previous run")
    v.add_argument("--run", required=True, help="run id (see `status`)")
    v.add_argument("--cwd", default=None)
    v.set_defaults(func=cmd_verify)
    s = sub.add_parser("status", help="providers, keys, cooldowns and recent runs")
    s.add_argument("--json", action="store_true", help="machine-readable output (key names, never values)")
    s.set_defaults(func=cmd_status)
    u = sub.add_parser("usage", help="tokens and cost per provider from the ledger")
    u.add_argument("--days", type=int, default=7)
    u.add_argument("--json", action="store_true")
    u.set_defaults(func=cmd_usage)
    cp = sub.add_parser("compare", help="executors side by side: verified runs, rounds, time and cost")
    cp.add_argument("--days", type=int, default=7)
    cp.add_argument("--by", choices=("provider", "mode", "trial"), default="provider")
    cp.add_argument("--json", action="store_true")
    cp.set_defaults(func=cmd_compare)

    pl = sub.add_parser("plan", help="the elephant (e.g. Fable) writes a goldfish plan, read-only, billed by route")
    pl.add_argument("goal", help="the goal, or @file with it")
    pl.add_argument("-o", "--out", required=True, help="where to write the plan")
    pl.add_argument("--cwd", default=None)
    pl.add_argument("--planner", default=None, help="provider (default: config planner.<route>)")
    pl.add_argument("--tier", choices=TIERS, default="pro")
    pl.add_argument("--max-budget", type=float, default=None, metavar="USD",
                    help="planner spend cap (default: the planner provider's max_budget_usd)")
    pl.add_argument("--trial", default=None)
    pl.set_defaults(func=cmd_plan)

    ro = sub.add_parser("route", help="where `--chain auto` would send work right now, and why")
    ro.add_argument("--json", action="store_true")
    ro.set_defaults(func=cmd_route)

    rt = sub.add_parser("rate", help="your 1-5 score for a run's result (shows up in `compare`)")
    rt.add_argument("run")
    rt.add_argument("score", type=int)
    rt.add_argument("--note", default=None)
    rt.set_defaults(func=cmd_rate)

    q = sub.add_parser("quota", help="interactive Claude Code spend at list prices, from session transcripts")
    q.add_argument("--days", type=int, default=7)
    q.add_argument("--projects-dir", default=None, help="default: $CLAUDE_CONFIG_DIR/projects")
    q.add_argument("--statusline", default=None, help="statusline JSON with a weekly window (used_percent)")
    q.add_argument("--snapshot", action="store_true", help="append the totals to the state dir's quota.jsonl")
    q.add_argument("--trial", default=None, help="label for the snapshot")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=cmd_quota)
    c = sub.add_parser("cooldown", help="set or clear a provider cooldown by hand")
    c.add_argument("provider")
    c.add_argument("--minutes", type=int, default=60)
    c.add_argument("--clear", action="store_true")
    c.set_defaults(func=cmd_cooldown)
    return p


def main() -> None:
    args = build_parser().parse_args()
    try:
        sys.exit(args.func(args))
    except ConfigError as e:
        print(f"execute-cheaper: {e}", file=sys.stderr)
        sys.exit(EXIT_CONFIG)


if __name__ == "__main__":
    main()
