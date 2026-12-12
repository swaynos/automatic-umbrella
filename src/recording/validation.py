"""Check a recording directory without printing page or audio contents."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import re
import subprocess


_QUERY = re.compile(r"https?://[^\s\"']+[?#][^\s\"']*", re.I)
_SECRET = re.compile(
    r"(?i)(password|passcode|verification code|security code)\s*[:=]\s*[^,\s\"']+"
)
_EMAIL = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)


class ValidationError(RuntimeError):
    """A recording did not meet its output contract."""


def verify_recording(directory: Path, *, expected_secrets: tuple[str, ...] = ()) -> dict:
    directory = Path(directory).resolve()
    if not directory.is_dir():
        raise ValidationError("Recording directory does not exist.")
    if directory.stat().st_mode & 0o077:
        raise ValidationError("Recording directory permissions are too broad.")
    manifest_path = directory / "manifest.json"
    action_path = directory / "actions.jsonl"
    video_path = directory / "browser.mp4"
    for path in (manifest_path, action_path, video_path):
        if not path.is_file() or path.stat().st_size == 0:
            raise ValidationError(f"Required recording file is missing or empty: {path.name}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("formatVersion") != 1 or manifest.get("status") not in {"video-only", "complete"}:
        raise ValidationError("Recording manifest has an unsupported or incomplete status.")
    if manifest.get("audioSource") not in {"not-implemented", "microphone", "synthetic"}:
        raise ValidationError("Recording manifest has an invalid audio source.")
    if manifest.get("status") == "complete" and manifest.get("audioSource") != "microphone":
        raise ValidationError("A complete recording must contain microphone narration.")
    if manifest.get("status") == "complete":
        synchronization = manifest.get("synchronization", {})
        offset = synchronization.get("maxAbsoluteOffsetMs")
        if (
            synchronization.get("withinTarget") is not True
            or not isinstance(offset, (int, float))
            or not math.isfinite(offset)
            or offset > 100
            or len(synchronization.get("segmentStartOffsetNs", []))
            != len(manifest.get("segments", []))
        ):
            raise ValidationError("Audio/video segment alignment exceeds 100 milliseconds.")
    if manifest.get("captureScope") != "selected Chrome window viewport only":
        raise ValidationError("Recording scope is not restricted to the browser viewport.")
    events = []
    for line_number, line in enumerate(action_path.read_text(encoding="utf-8").splitlines(), 1):
        try:
            item = json.loads(line)
        except json.JSONDecodeError as error:
            raise ValidationError(f"Invalid action record at line {line_number}.") from error
        if not isinstance(item, dict):
            raise ValidationError(f"Action record at line {line_number} is not an object.")
        events.append(item)
    previous = -1
    for item in events:
        timestamp = item.get("observedMonotonicNs")
        if not isinstance(timestamp, int) or timestamp < previous:
            raise ValidationError("Action timestamps are missing or out of order.")
        previous = timestamp
    pause_ranges = [
        (pause.get("startMonotonicNs"), pause.get("endMonotonicNs"))
        for pause in manifest.get("pauses", [])
        if isinstance(pause, dict)
    ]
    for start, end in pause_ranges:
        if not isinstance(start, int) or not isinstance(end, int) or end < start:
            raise ValidationError("A pause interval is incomplete or invalid.")
        if any(
            start <= event["observedMonotonicNs"] <= end
            and event.get("type") not in {"capture-paused", "capture-resumed"}
            for event in events
        ):
            raise ValidationError("An ordinary browser action was recorded during a pause.")
    video_probe = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name,width,height",
            "-show_entries", "format=duration", "-of", "json", str(video_path),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    if video_probe.returncode:
        raise ValidationError("FFprobe could not read the browser video.")
    try:
        media = json.loads(video_probe.stdout)
        stream = media["streams"][0]
        duration = float(media["format"]["duration"])
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise ValidationError("Browser video metadata is incomplete.") from error
    if stream.get("codec_name") != "h264" or duration <= 0:
        raise ValidationError("Browser video is not valid H.264 media.")
    decode = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(video_path), "-f", "null", "-"],
        capture_output=True,
        check=False,
        timeout=60,
    )
    if decode.returncode:
        raise ValidationError("Browser video failed a full decode check.")
    if manifest.get("status") == "complete":
        audio_path = directory / "commentary.wav"
        if not audio_path.is_file() or audio_path.stat().st_size == 0:
            raise ValidationError("A complete recording is missing its narration file.")
        audio_probe = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "a:0",
                "-show_entries", "stream=codec_name,sample_rate,channels",
                "-show_entries", "format=duration", "-of", "json", str(audio_path),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        if audio_probe.returncode:
            raise ValidationError("FFprobe could not read the narration audio.")
        try:
            audio_info = json.loads(audio_probe.stdout)
            audio_stream = audio_info["streams"][0]
            audio_duration = float(audio_info["format"]["duration"])
        except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise ValidationError("Narration metadata is incomplete.") from error
        if audio_stream.get("codec_name") != "pcm_s16le" or audio_duration <= 0:
            raise ValidationError("Narration is not valid PCM WAV audio.")
    structured_files = [
        manifest_path,
        action_path,
        *sorted((directory / "snapshots").glob("*.json")),
        *([directory / "summary.md"] if (directory / "summary.md").is_file() else []),
    ]
    text = "\n".join(path.read_text(encoding="utf-8") for path in structured_files)
    if _QUERY.search(text) or _SECRET.search(text) or _EMAIL.search(text):
        raise ValidationError("Structured recording output contains a sensitive pattern.")
    if any(secret and secret in text for secret in expected_secrets):
        raise ValidationError("Structured recording output contains a supplied test secret.")
    counts = manifest.get("counts", {})
    snapshot_count = len(list((directory / "snapshots").glob("*.json")))
    if (
        not isinstance(counts, dict)
        or counts.get("actions") != len(events)
        or counts.get("snapshots") != snapshot_count
        or not isinstance(counts.get("videoFrames"), int)
        or counts["videoFrames"] <= 0
    ):
        raise ValidationError("Manifest recording counts do not match the saved output.")
    for path in directory.rglob("*"):
        if path.is_file() and (path.stat().st_mode & 0o077):
            raise ValidationError(f"Recording file permissions are too broad: {path.name}")
        if path.is_dir() and (path.stat().st_mode & 0o077):
            raise ValidationError(f"Recording directory permissions are too broad: {path.name}")
    declared = manifest.get("artifacts", {})
    if not isinstance(declared, dict):
        raise ValidationError("Manifest artifact inventory is invalid.")
    actual_files = {
        str(path.relative_to(directory))
        for path in directory.rglob("*")
        if path.is_file() and path.name != "manifest.json"
    }
    if set(declared) != actual_files:
        raise ValidationError("Manifest artifact inventory does not match the recording files.")
    for name, record in declared.items():
        path = (directory / name).resolve()
        if not path.is_relative_to(directory):
            raise ValidationError("Manifest contains an unsafe artifact path.")
        if not path.is_file() or path.stat().st_size != record.get("bytes"):
            raise ValidationError(f"Artifact size does not match the manifest: {name}")
        hasher = hashlib.sha256()
        with path.open("rb") as file_stream:
            for block in iter(lambda: file_stream.read(1024 * 1024), b""):
                hasher.update(block)
        digest = hasher.hexdigest()
        if digest != record.get("sha256"):
            raise ValidationError(f"Artifact hash does not match the manifest: {name}")
    return {
        "valid": True,
        "recordingId": manifest.get("recordingId"),
        "flowName": manifest.get("flowName"),
        "videoCodec": stream["codec_name"],
        "videoWidth": stream["width"],
        "videoHeight": stream["height"],
        "videoDurationSeconds": duration,
        "actions": len(events),
        "snapshots": len(list((directory / "snapshots").glob("*.json"))),
        "audioSource": manifest["audioSource"],
        "videoFrames": manifest.get("counts", {}).get("videoFrames", 0),
        "pauseCount": len(manifest.get("pauses", [])),
        "captureGaps": len(manifest.get("captureGaps", [])),
        "files": len(declared),
    }
