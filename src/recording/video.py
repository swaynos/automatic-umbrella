"""Timestamped, browser-viewport video capture through Chrome DevTools."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import time
from pathlib import Path


class VideoCaptureError(RuntimeError):
    """Browser video capture failed."""


class VideoSegment:
    """Feed Chrome viewport JPEGs to FFmpeg with host-clock timestamps."""

    def __init__(self, path: Path, *, width: int, height: int, fps: int = 15):
        self.path = Path(path)
        self.width = max(2, width - width % 2)
        self.height = max(2, height - height % 2)
        self.started_ns: int | None = None
        self.frame_count = 0
        self._process = subprocess.Popen(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "image2pipe",
                "-framerate",
                str(fps),
                "-use_wallclock_as_timestamps",
                "1",
                "-i",
                "pipe:0",
                "-an",
                "-vf",
                "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "24",
                "-fps_mode",
                "vfr",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(self.path),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

    def write_jpeg(self, data: str) -> int:
        if self._process.poll() is not None or self._process.stdin is None:
            detail = self._read_stderr()
            raise VideoCaptureError(detail or "FFmpeg stopped during browser capture.")
        frame = base64.b64decode(data, validate=True)
        try:
            self._process.stdin.write(frame)
            self._process.stdin.flush()
        except (BrokenPipeError, OSError) as error:
            detail = self._read_stderr()
            raise VideoCaptureError(detail or "Could not write a video frame.") from error
        if self.started_ns is None:
            self.started_ns = time.monotonic_ns()
        self.frame_count += 1
        return self.started_ns if self.frame_count == 1 else time.monotonic_ns()

    def finish(self) -> dict:
        if self._process.stdin and not self._process.stdin.closed:
            self._process.stdin.close()
        try:
            return_code = self._process.wait(timeout=30)
        except subprocess.TimeoutExpired as error:
            self._process.kill()
            self._process.wait()
            raise VideoCaptureError("FFmpeg did not finalize the video segment.") from error
        try:
            detail = self._read_stderr()
            if return_code != 0:
                raise VideoCaptureError(detail or f"FFmpeg failed with exit code {return_code}.")
            if self.frame_count < 2 or not self.path.is_file() or self.path.stat().st_size == 0:
                raise VideoCaptureError("The video segment has fewer than two valid frames.")
            probe = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=codec_name,width,height,avg_frame_rate",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "json",
                    str(self.path),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )
            if probe.returncode != 0:
                raise VideoCaptureError("FFprobe could not validate the video segment.")
            try:
                metadata = json.loads(probe.stdout)
                stream = metadata["streams"][0]
                duration = float(metadata["format"]["duration"])
            except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as error:
                raise VideoCaptureError("The video segment has incomplete media metadata.") from error
            if stream.get("codec_name") != "h264" or duration <= 0:
                raise VideoCaptureError("The video segment is not a valid H.264 video.")
            os.chmod(self.path, 0o600)
        finally:
            if self._process.stderr and not self._process.stderr.closed:
                self._process.stderr.close()
        return {
            "path": str(self.path),
            "frameCount": self.frame_count,
            "width": stream["width"],
            "height": stream["height"],
            "durationSeconds": duration,
            "codec": stream["codec_name"],
            "frameRate": stream["avg_frame_rate"],
            "startedMonotonicNs": self.started_ns,
            "endedMonotonicNs": time.monotonic_ns(),
        }

    def abort(self) -> None:
        if self._process.poll() is None:
            if self._process.stdin and not self._process.stdin.closed:
                self._process.stdin.close()
            try:
                self._process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()
        if self._process.stderr and not self._process.stderr.closed:
            self._process.stderr.close()

    def _read_stderr(self) -> str:
        if self._process.stderr is None or self._process.poll() is None:
            return ""
        try:
            return self._process.stderr.read().decode("utf-8", errors="replace")[:1000].strip()
        except OSError:
            return ""
