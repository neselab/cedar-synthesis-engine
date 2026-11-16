"""Run one agent turn in a folder: Codex for GPT models, Claude Code for Claude models, with the same settings as the
codex-agent and claude-agent baselines (cedar_examples_eval/runs/run_systems.py)."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from pathlib import Path

from autocedar.grounding import CVC5_PATH

CLAUDE_FLAGS = ["--output-format", "stream-json", "--verbose", "--permission-mode", "acceptEdits",
                "--allowedTools", "Read", "Write", "Edit", "Glob", "Grep", "Bash(cedar:*)", "Bash(python3:*)",
                "--disallowedTools", "WebFetch", "WebSearch", "Agent", "Task",
                "--disable-slash-commands", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                "--setting-sources", "", "--settings", '{"enabledPlugins":{},"hooks":{}}',
                "--no-session-persistence"]


STALL = int(os.environ.get("AGENT_STALL", "900"))   # seconds with no new transcript output: the turn is stuck
RETRIES = 1                                           # a stuck turn (e.g. a connection lost in sleep) runs again


def _attempt(cmd: list[str], folder: Path, log: Path, timeout: int):
    """Exit code, "timeout", or "stalled" when the transcript has not grown for STALL seconds."""
    with open(log, "w") as f:
        p = subprocess.Popen(cmd, cwd=folder, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
                             env={**os.environ, "CVC5": CVC5_PATH}, start_new_session=True)
        t0 = last = time.time()
        size = 0
        while True:
            try:
                return p.wait(timeout=min(30, STALL))
            except subprocess.TimeoutExpired:
                pass
            now = time.time()
            if log.stat().st_size != size:
                size, last = log.stat().st_size, now
            if now - t0 > timeout or now - last > STALL:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                p.wait()
                return "timeout" if now - t0 > timeout else "stalled"


def run_agent(model: str, effort: str, prompt: str, folder: Path, log: Path, timeout: int = 3600) -> dict:
    folder.mkdir(parents=True, exist_ok=True)
    if model.startswith("claude"):
        cmd = ["claude", "--print", prompt, "--model", model, "--effort", effort] + CLAUDE_FLAGS
    else:
        cmd = ["codex", "exec", "-m", model, "-c", f'model_reasoning_effort="{effort}"', "-s", "workspace-write",
               "--skip-git-repo-check", "--ephemeral", "--ignore-user-config", "-C", str(folder), "--json",
               "-o", str(log.with_suffix(".last.txt")), prompt]
    t0 = time.time()
    stalls = 0
    for k in range(1 + RETRIES):
        code = _attempt(cmd, folder, log, timeout)
        if code != "stalled":
            break
        stalls += 1
        if k < RETRIES:   # keep the stuck transcript beside the new one
            log.rename(log.with_suffix(f".stalled{stalls}.jsonl"))
    usage = {}
    for line in log.read_text(errors="replace").splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(e, dict):
            continue
        if e.get("type") == "turn.completed":
            usage = e.get("usage") or {}
        elif e.get("type") == "result":
            usage = {"cost_usd": e.get("total_cost_usd"), **(e.get("usage") or {})}
    return {"exit": code, "seconds": round(time.time() - t0), "usage": usage, "stalls": stalls}
