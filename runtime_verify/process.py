"""Subprocess helpers: streamed line capture with timeouts and process-group cleanup."""

from __future__ import annotations

import os
import queue
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

IS_POSIX = os.name == "posix"
SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)


@dataclass
class ProcessResult:
    command: list[str] | str
    exit_code: int | None
    lines: list[str] = field(default_factory=list)
    duration_seconds: float = 0.0
    outcome: str = "exited"  # exited | timeout | ready | fatal | spawn_error
    ready_line: int | None = None
    fatal_line: int | None = None
    shutdown: str | None = None  # already_exited | natural_exit | stop_input | sigterm | sigkill
    error: str | None = None


def _popen_kwargs() -> dict:
    if IS_POSIX:
        return {"start_new_session": True}
    return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        if IS_POSIX:
            os.killpg(proc.pid, sig)
        elif sig == SIGKILL:
            proc.kill()
        else:
            proc.terminate()
    except (ProcessLookupError, PermissionError):
        pass


def terminate_tree(proc: subprocess.Popen, grace_seconds: float) -> str:
    """Terminate the process group with SIGTERM, escalating to SIGKILL after the grace period."""
    if proc.poll() is not None:
        return "natural_exit"
    _signal_group(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=grace_seconds)
        return "sigterm"
    except subprocess.TimeoutExpired:
        _signal_group(proc, SIGKILL)
        try:
            proc.wait(timeout=max(grace_seconds, 5.0))
        except subprocess.TimeoutExpired:
            pass
        return "sigkill"


def _kill_leftovers(proc: subprocess.Popen) -> None:
    """Kill children that outlived the direct child (e.g. grandchildren of a shell command)."""
    if not IS_POSIX:
        return
    try:
        os.killpg(proc.pid, 0)
    except (ProcessLookupError, PermissionError):
        return
    _signal_group(proc, SIGKILL)


def _reader(stream, q: "queue.Queue[str | None]") -> None:
    try:
        for raw in iter(stream.readline, ""):
            q.put(raw.rstrip("\r\n"))
    except (ValueError, OSError):
        pass
    finally:
        q.put(None)
        try:
            stream.close()
        except OSError:
            pass


def run_streamed(
    command: list[str] | str,
    *,
    cwd: str | os.PathLike[str] | None,
    env: dict[str, str],
    timeout_seconds: float,
    on_line: Callable[[int, str], str | None] | None = None,
    stdin_stop: str | None = None,
    stop_on_trigger: bool = False,
    grace_seconds: float = 10.0,
    post_trigger_seconds: float = 0.0,
) -> ProcessResult:
    """Run a command, capturing merged stdout/stderr line by line.

    ``on_line(index, line)`` may return `"ready"` or `"fatal"`. When
    ``stop_on_trigger`` is set, the process is shut down once a trigger is
    returned (after ``post_trigger_seconds``): a `"ready"` trigger first tries
    the controlled ``stdin_stop`` sequence; a `"fatal"` trigger terminates the
    process group.
    """
    started = time.monotonic()
    result = ProcessResult(command=command, exit_code=None)
    use_stdin = stdin_stop is not None
    try:
        proc = subprocess.Popen(
            command,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            shell=isinstance(command, str),
            stdin=subprocess.PIPE if use_stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            **_popen_kwargs(),
        )
    except (OSError, ValueError) as exc:
        result.outcome = "spawn_error"
        result.error = f"{type(exc).__name__}: {exc}"
        result.duration_seconds = round(time.monotonic() - started, 3)
        return result

    q: "queue.Queue[str | None]" = queue.Queue()
    thread = threading.Thread(target=_reader, args=(proc.stdout, q), daemon=True)
    thread.start()

    deadline = started + timeout_seconds
    eof = False
    trigger: str | None = None
    trigger_at: float | None = None

    def handle(line: str) -> None:
        nonlocal trigger, trigger_at
        idx = len(result.lines)
        result.lines.append(line)
        if on_line is None or trigger == "fatal":
            return
        verdict = on_line(idx, line)
        if verdict == "fatal" or (verdict == "ready" and trigger is None):
            trigger = verdict
            if verdict == "fatal":
                result.fatal_line = idx
            else:
                result.ready_line = idx
            trigger_at = time.monotonic() + (0 if verdict == "fatal" else post_trigger_seconds)

    timed_out = False
    while True:
        now = time.monotonic()
        stopping = trigger is not None and stop_on_trigger
        if stopping and now >= (trigger_at or now):
            break
        if now >= deadline:
            timed_out = not stopping
            break
        wait = deadline - now
        if stopping and trigger_at is not None:
            wait = min(wait, max(trigger_at - now, 0.0))
        if eof:
            if proc.poll() is not None:
                break
            time.sleep(min(0.02, max(wait, 0.0)) or 0.005)
            continue
        try:
            item = q.get(timeout=min(max(wait, 0.0), 0.25))
        except queue.Empty:
            continue
        if item is None:
            eof = True
            continue
        handle(item)

    if trigger is not None and stop_on_trigger:
        result.outcome = trigger
    elif timed_out:
        result.outcome = "timeout"
    else:
        result.outcome = trigger or "exited"

    if proc.poll() is not None:
        result.shutdown = "already_exited"
    elif use_stdin and result.outcome == "ready":
        try:
            assert proc.stdin is not None
            proc.stdin.write(stdin_stop or "")
            proc.stdin.flush()
            proc.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass
        try:
            proc.wait(timeout=grace_seconds)
            result.shutdown = "stop_input"
        except subprocess.TimeoutExpired:
            result.shutdown = terminate_tree(proc, grace_seconds)
    else:
        result.shutdown = terminate_tree(proc, grace_seconds)

    _kill_leftovers(proc)

    if proc.stdin is not None and not proc.stdin.closed:
        try:
            proc.stdin.close()
        except OSError:
            pass

    thread.join(timeout=5.0)
    while True:
        try:
            item = q.get_nowait()
        except queue.Empty:
            break
        if item is not None:
            handle(item)

    # Fatal output during shutdown still invalidates an observed ready marker.
    if result.fatal_line is not None:
        result.outcome = "fatal"

    result.exit_code = proc.poll()
    result.duration_seconds = round(time.monotonic() - started, 3)
    return result
