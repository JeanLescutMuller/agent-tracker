#!/usr/bin/env python3
"""Collector: samples Codex CLI's rate-limit/usage state on a timer, same
rationale as claude_quota_api_poller.py: this side has no history either, a
missed reading is permanently lost. Hands one row per poll to
ingest_account_quota.py, which stores it in data/codex/account_quotas.db -
the full raw `account/rateLimits/read` and `account/usage/read` results,
unfiltered, or an `error` object saying which stage failed and why.

Unlike Claude Code, Codex has no plain HTTP usage endpoint. Its CLI
statusline gets rate-limit data from a JSON-RPC method on `codex
app-server` (confirmed by reading ~/.codex/statusline-command.sh and by
grepping ~/.codex/logs_2.sqlite for rpc.method="account/rateLimits/read"),
so this script speaks that protocol directly: spawn `codex app-server
--stdio`, send `initialize` then the two `account/*` requests over stdio,
read the matching JSON-RPC responses. No credential handling needed here -
the subprocess reads ~/.codex/auth.json itself, the same file `codex`
interactive sessions use.

Per-thread token/cost detail (account/usage/read with a threadId param)
is deliberately NOT fetched here - it needs an enumerable list of thread
ids and isn't part of "the current rate-limit snapshot", the same
"unrecoverable" bar claude_quota_api_poller.py applies. That's future work for a
Codex reader of ~/.codex/sessions, not this poller.

Its trigger ticks every 60s (com.jeanlescut.agent-tracker.codex-quota,
running the job-runner entrypoint codex-quota.sh). A skip exits 10 after
its "skip: ..." line, so job-runner records a Skip, not a success. Three
cadence tiers, checked in order, mirroring the Claude poller's
heartbeat-driven speedup (decided in its entrypoint, claude-quota.sh) but
adding a tier it has no equivalent of:

1. A local Codex session file was modified within SESSION_FRESH_SECONDS -
   an active session already writes its own rate_limits snapshot to
   ~/.codex/sessions/**/*.jsonl on every turn (the `token_count` event; see
   recompute_codex_events.py and AGENTS.md's 2026-08-30 correction), fresher
   than any poll here could be. Skip entirely. claude_quota_api_poller.py has no
   equivalent tier - Claude Code's in-memory rate-limit state is never
   written to disk on its own (see statusline_usage.py), so
   polling is Claude's *only* source of truth even mid-session.
2. Otherwise, a Codex session's last_seen.json (data/sessions/<uuid>/,
   written by `agent-tracker tick --agent codex`; agent_tracker.newest_seen_age;
   until 2026-11 the statusline's own per-agent heartbeat file; nothing writes it
   for Codex since 2026-12-06, when its status line was dropped, so this tier no
   longer fires) is fresh within
   HEARTBEAT_ACTIVE_WINDOW_SECONDS - a statusline is open and idle, so the
   local file above is stale, but someone is watching and other
   sessions/devices on the account can still move the meter. Poll at
   WATCHED_POLL_INTERVAL_SECONDS, which must equal the trigger's own
   tick exactly (60s) - a slower threshold degrades to half the intended
   cadence, since the skip window then spans more than one tick and never
   clears it on a single tick's elapsed time (proven during
   the 2026-08-31 merge into agent-statusline, see claude_quota_api_poller.py's history).
3. Neither - nothing local to lean on and nobody watching. Poll only if the
   last logged reading is IDLE_POLL_INTERVAL_SECONDS old, so a fully idle
   machine settles to the old flat 5-minute cadence instead of a 60s
   busy-loop for no reason. This tier is genuinely a backstop, same as
   claude_quota_api_poller.py's idle cadence - just here to keep the log from going
   dark for long unattended stretches, not to catch anything reliably.

Deliberately no dependency on claude_quota_api_poller.py for any of this - only on
agent-tracker's own last_seen.json files, read-only, which degrades gracefully to
tier 3 while no Codex statusline calls `agent-tracker tick`.

After every run, the account's newest reading is offered to
data/codex/quota_latest.json (same shape as Claude's, FOR_READERS.md §4).
"""
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import agent_tracker
import ingest_account_quota
import usage_db

SESSIONS_DIR = Path.home() / ".codex" / "sessions"

# See the module docstring for the three-tier gating these constants drive.
SESSION_FRESH_SECONDS = 300
HEARTBEAT_ACTIVE_WINDOW_SECONDS = 90
WATCHED_POLL_INTERVAL_SECONDS = 60  # must equal the trigger's StartInterval exactly
IDLE_POLL_INTERVAL_SECONDS = 300

# launchd runs jobs with a bare PATH (/usr/bin:/bin:/usr/sbin:/sbin) that
# doesn't include ~/.local/bin, where this user's `codex` symlink lives (see
# ~/dev/CLAUDE.md's "~/.local/bin/ - symlinks into ~/opt/<project>/"
# convention) - shutil.which() alone would silently fail under the
# LaunchAgent even though `codex` works fine from an interactive shell.
CODEX_BIN = shutil.which("codex") or str(Path.home() / ".local" / "bin" / "codex")
RPC_TIMEOUT_S = 10


class RpcError(Exception):
    """Wraps a typed (stage, type, detail?) error dict, so main() can catch
    one exception type regardless of which step of the handshake failed."""
    def __init__(self, d_error: dict):
        self.d_error = d_error


def _read_response(proc, request_id: int) -> dict:
    """Reads lines from the app-server's stdout until the one matching
    request_id, skipping unsolicited server notifications (e.g.
    remoteControl/status/changed) along the way. Raises RpcError on
    timeout, malformed JSON, process exit, or a JSON-RPC `error` object."""
    import select

    deadline = time.monotonic() + RPC_TIMEOUT_S
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RpcError({"stage": "timeout", "type": "ReadTimeout",
                            "detail": f"no response to request {request_id} within {RPC_TIMEOUT_S}s"})
        ready, _, _ = select.select([proc.stdout], [], [], remaining)
        if not ready:
            continue  # loop back, deadline check above will catch true timeout
        line = proc.stdout.readline()
        if not line:
            raise RpcError({"stage": "spawn", "type": "ProcessExited",
                            "detail": f"stdout closed before request {request_id} answered"})
        line = line.strip()
        if not line:
            continue
        try:
            d_msg = json.loads(line)
        except json.JSONDecodeError as exc:
            raise RpcError({"stage": "parse", "type": "JSONDecodeError", "detail": exc.msg})
        if d_msg.get("id") != request_id:
            continue  # a notification, or a response to an id we didn't send
        if "error" in d_msg:
            err = d_msg["error"]
            raise RpcError({"stage": "rpc", "type": "JSONRPCError",
                            "detail": f"{err.get('code')}: {err.get('message')}"})
        return d_msg.get("result", {})


def fetch_codex_state() -> tuple[dict | None, dict | None, dict | None]:
    """Returns (d_rate_limits, d_usage, d_error); d_error is None on success."""
    try:
        proc = subprocess.Popen(
            [CODEX_BIN, "app-server", "--stdio"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1,
        )
    except (FileNotFoundError, OSError) as exc:
        return None, None, {"stage": "spawn", "type": type(exc).__name__}

    def send(d_obj):
        proc.stdin.write(json.dumps(d_obj) + "\n")
        proc.stdin.flush()

    try:
        send({"id": 1, "method": "initialize",
              "params": {"clientInfo": {"name": "agent-quota-tracker", "version": "0.1"}}})
        _read_response(proc, 1)

        send({"id": 2, "method": "account/rateLimits/read", "params": {}})
        d_rate_limits = _read_response(proc, 2)

        send({"id": 3, "method": "account/usage/read", "params": {}})
        d_usage = _read_response(proc, 3)

        return d_rate_limits, d_usage, None
    except RpcError as exc:
        return None, None, exc.d_error
    except BrokenPipeError as exc:
        # stdin write failed - the subprocess died before/while we wrote to it.
        return None, None, {"stage": "spawn", "type": type(exc).__name__}
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()


def _last_codex_log_ts() -> int | None:
    """When this poller last tried, reading or failure."""
    d_row = ingest_account_quota.last_attempt(usage_db.open_account("codex", readonly=True), ("codex_app_server",))
    return d_row["ts"] if d_row else None


def _codex_session_recently_active(now: float) -> bool:
    """True if some Codex session rollout file was modified within the
    last SESSION_FRESH_SECONDS - meaning a live session already has a
    fresher rate_limits snapshot on disk than polling would get us (see
    module docstring). Only scans today's and yesterday's local-date
    directories (~/.codex/sessions/YYYY/MM/DD/, bucketed by *local* time -
    confirmed empirically, do NOT swap in time.gmtime() here or this reads
    the wrong folder near a UTC/local day-boundary mismatch), not the
    whole tree - that tree only grows forever and this runs every tick.
    Yesterday's directory still matters because a session that started
    just before local midnight keeps appending to its original file, which
    stays filed under yesterday's date even as its mtime ticks past
    midnight."""
    for days_back in (0, 1):
        lt = time.localtime(now - days_back * 86400)
        day_dir = SESSIONS_DIR / f"{lt.tm_year:04d}" / f"{lt.tm_mon:02d}" / f"{lt.tm_mday:02d}"
        if not day_dir.is_dir():
            continue
        for path in day_dir.glob("*.jsonl"):
            try:
                if now - path.stat().st_mtime < SESSION_FRESH_SECONDS:
                    return True
            except OSError:
                continue  # file removed/rotated mid-check - not "active"
    return False


def main() -> None:
    # A machine without Codex (the VM) is not a failure to record every tick.
    if not Path(CODEX_BIN).exists():
        print(f"skip: no codex binary ({CODEX_BIN})")
        sys.exit(10)

    now = time.time()
    if _codex_session_recently_active(now):
        print(f"skip: a Codex session file was modified under {SESSION_FRESH_SECONDS}s ago "
              f"- local rate_limits snapshot is already fresher than a poll would be")
        sys.exit(10)
    is_watched = agent_tracker.newest_seen_age("codex", now) < HEARTBEAT_ACTIVE_WINDOW_SECONDS
    threshold = WATCHED_POLL_INTERVAL_SECONDS if is_watched else IDLE_POLL_INTERVAL_SECONDS
    last_ts = _last_codex_log_ts()
    if last_ts is not None and (now - last_ts) < threshold:
        print(f"skip: last codex reading is under {threshold}s old "
              f"({'watched' if threshold == WATCHED_POLL_INTERVAL_SECONDS else 'idle'})")
        sys.exit(10)

    d_rate_limits, d_usage, d_error = fetch_codex_state()

    d_record = {
        "ts": int(time.time()),
        "iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": "codex_app_server",  # "codex" before 2026-10-04 (renamed in place by rename_sources.py)
        "codex_rate_limits": d_rate_limits,
        "codex_usage": d_usage,
        "error": d_error,  # None on success; why the reading is missing otherwise
    }
    ingest_account_quota.add_row(usage_db.open_account("codex"), "codex", d_record)


if __name__ == "__main__":
    try:
        main()
    finally:   # whatever the outcome; never fails the run
        try:
            agent_tracker.offer_quota_from_db("codex")
        except Exception as exc:
            print(f"quota_latest.json not updated ({type(exc).__name__}: {exc})", file=sys.stderr, flush=True)
