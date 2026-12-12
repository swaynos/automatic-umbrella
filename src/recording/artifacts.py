"""Private, non-overwriting output directories and manifests."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import time

from .privacy import safe_flow_name


DEFAULT_RECORDING_ROOT = Path(__file__).resolve().parents[2] / "recordings"


def create_recording(flow_name: str, root: Path = DEFAULT_RECORDING_ROOT) -> tuple[Path, dict]:
    display, slug = safe_flow_name(flow_name)
    root = Path(root).expanduser().resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    directory = root / f"{stamp}-{slug}"
    suffix = 1
    while directory.exists():
        directory = root / f"{stamp}-{slug}-{suffix:02d}"
        suffix += 1
    directory.mkdir(mode=0o700)
    (directory / "snapshots").mkdir(mode=0o700)
    (directory / "segments").mkdir(mode=0o700)
    manifest = {
        "formatVersion": 1,
        "recordingId": directory.name,
        "flowName": display,
        "status": "ready",
        "captureScope": "selected Chrome window viewport only",
        "audioSource": "not-started",
        "createdWallTimeNs": time.time_ns(),
        "createdMonotonicNs": time.monotonic_ns(),
        "segments": [],
        "pauses": [],
        "captureGaps": [],
        "artifacts": {},
    }
    write_json(directory / "manifest.json", manifest)
    return directory, manifest


def write_json(path: Path, value: object) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, ensure_ascii=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    os.chmod(path, 0o600)


def append_jsonl(path: Path, value: object) -> None:
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n"
    fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    try:
        os.write(fd, data.encode("utf-8"))
    finally:
        os.close(fd)


def finalize_hashes(directory: Path, manifest: dict) -> dict:
    output = {}
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or path.name == "manifest.json":
            continue
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
                size += len(block)
        output[str(path.relative_to(directory))] = {"bytes": size, "sha256": digest.hexdigest()}
    manifest["artifacts"] = output
    write_json(directory / "manifest.json", manifest)
    return output
