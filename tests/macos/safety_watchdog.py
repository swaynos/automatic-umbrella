"""Independent hard-stop watchdog for disposable macOS recording tests."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import time


ACTIVE_STATES = {"prepared", "recording", "paused", "pausing", "stopping"}


def status(socket_path: str) -> dict | None:
    request = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    request.settimeout(1.5)
    try:
        request.connect(socket_path)
        request.sendall(b'{"command":"status"}\n')
        response = request.recv(64 * 1024).split(b"\n", 1)[0]
        payload = json.loads(response)
        return payload.get("result") if payload.get("ok") else None
    except (OSError, ValueError):
        return None
    finally:
        request.close()


def process_command(pid: int) -> str:
    result = subprocess.run(
        ["/bin/ps", "-p", str(pid), "-o", "command="],
        capture_output=True,
        text=True,
        timeout=2,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def hard_stop(pid: int, socket_path: str, evidence_path: Path) -> None:
    current = status(socket_path)
    command = process_command(pid)
    identity = f"--socket {socket_path}"
    if not command or identity not in command:
        outcome = {
            "action": "not-needed",
            "reason": "The expected test controller was not running.",
            "serviceState": current.get("state") if current else "unavailable",
        }
    elif current and current.get("state") not in ACTIVE_STATES:
        outcome = {
            "action": "not-needed",
            "reason": "The fixture had no active recording at the safety deadline.",
            "serviceState": current.get("state"),
        }
    else:
        try:
            os.kill(pid, signal.SIGTERM)
            outcome = {
                "action": "controller-terminated",
                "reason": "The independent test recording deadline expired.",
                "serviceState": current.get("state") if current else "unavailable",
            }
        except ProcessLookupError:
            outcome = {
                "action": "not-needed",
                "reason": "The expected test controller had already exited.",
                "serviceState": current.get("state") if current else "unavailable",
            }
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if not process_command(pid):
                break
            time.sleep(0.2)
        if process_command(pid):
            os.kill(pid, signal.SIGKILL)
            outcome["action"] = "controller-force-terminated"

    evidence_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = evidence_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(outcome, sort_keys=True) + "\n")
    os.chmod(temporary, 0o600)
    temporary.replace(evidence_path)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--socket", required=True)
    parser.add_argument("--evidence", required=True)
    parser.add_argument("--seconds", type=float, default=90)
    args = parser.parse_args()
    deadline = time.monotonic() + max(5, args.seconds)
    while time.monotonic() < deadline:
        if not process_command(args.pid) or not Path(args.socket).exists():
            return 0
        time.sleep(min(1, deadline - time.monotonic()))
    hard_stop(args.pid, args.socket, Path(args.evidence))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
