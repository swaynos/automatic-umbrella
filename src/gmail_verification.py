"""Minimal opt-in delegation to the local Gmail verification helper."""

import json
import re
import subprocess
import time

import config


def get_code(since):
    if not (
        config.GMAIL_EA_VERIFICATION and config.GMAIL_EA_SENDER
        and config.GMAIL_EA_RECIPIENT and since is not None
    ):
        return None
    request = json.dumps({
        "sender": config.GMAIL_EA_SENDER,
        "recipient": config.GMAIL_EA_RECIPIENT,
        "since": since,
    })
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            result = subprocess.run(
                ["bash", config.GMAIL_EA_HELPER], input=request, text=True,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=min(20, max(1, deadline - time.monotonic())),
                check=False,
            )
            if result.returncode == 0:
                code = json.loads(result.stdout).get("code")
                return code if isinstance(code, str) and re.fullmatch(r"[0-9]{6}", code) else None
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(5, remaining))
    return None
