"""Human-operated browser capture with no browser control during a flow."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Any

from .artifacts import append_jsonl, create_recording, finalize_hashes, write_json
from .privacy import safe_identifier, safe_text, safe_url
from .video import VideoSegment


_SCRIPT = (Path(__file__).with_name("event_collector.js")).read_text(encoding="utf-8")
_EVENT_TYPES = {
    "click",
    "control-change",
    "form-submit",
    "scroll",
    "route-change",
    "document-ready",
    "dialog-visible",
    "collector-overflow",
}
_STRUCTURE_TAGS = {
    "a", "button", "input", "select", "textarea", "dialog", "div", "form",
    "label", "li", "nav", "option", "section", "span",
}


class BrowserCaptureError(RuntimeError):
    """A browser capture failure with no page data in its message."""


class BrowserRecorder:
    """Capture the browser viewport and sanitized page events in one thread."""

    def __init__(
        self,
        driver,
        recording_root: Path,
        *,
        approved_origins: tuple[str, ...] = (),
        authenticated_check=None,
    ):
        self.driver = driver
        self.recording_root = Path(recording_root)
        self.approved_origins = set(approved_origins)
        self.authenticated_check = authenticated_check
        self._lock = threading.RLock()
        self._driver_lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._state = "ready"
        self._error: str | None = None
        self._thread: threading.Thread | None = None
        self._shutdown = False
        self._segment: VideoSegment | None = None
        self._segment_number = 0
        self._current_directory: Path | None = None
        self._manifest: dict | None = None
        self._events_file: Path | None = None
        self._snapshots = 0
        self._events = 0
        self._frames = 0
        self._last_url: str | None = None
        self._last_tick_ns: int | None = None
        self._capture_gaps: list[dict] = []
        self._pause_started_ns: int | None = None
        self._stop_from_paused = False
        self._segment_boundary = threading.Event()
        self._segment_boundary.set()
        self._segment_started_event = threading.Event()
        self._started_event = threading.Event()
        self._frame_gap_recorded = False
        self._last_auth_check_ns = 0

    def status(self) -> dict:
        with self._lock:
            result = {
                "state": self._state,
                "recordingId": self._manifest.get("recordingId") if self._manifest else None,
                "flowName": self._manifest.get("flowName") if self._manifest else None,
                "outputDirectory": str(self._current_directory) if self._current_directory else None,
                "events": self._events,
                "snapshots": self._snapshots,
                "videoFrames": self._frames,
                "audio": "not-started",
                "audioSource": (
                    self._manifest.get("audioSource", "not-started")
                    if self._manifest else "not-started"
                ),
                "audioMode": (
                    self._manifest.get("audioMode", "none")
                    if self._manifest else "none"
                ),
                "audioSelection": (
                    self._manifest.get("audioSelection", "none")
                    if self._manifest else "none"
                ),
                "audioDevice": self._manifest.get("audioDevice") if self._manifest else None,
                "nextSegmentIndex": self._segment_number,
            }
            if self._error:
                result["error"] = self._error
            return result

    def prepare(
        self,
        flow_name: str,
        *,
        audio_mode: str = "none",
        audio_selection: str = "none",
        audio_device: dict | None = None,
    ) -> dict:
        with self._lock:
            if self._state == "recording":
                raise BrowserCaptureError("A flow is already recording.")
            if self._state == "paused":
                raise BrowserCaptureError("Resume or stop the paused flow before starting another.")
            if self._state not in {"ready", "complete", "recovered"}:
                raise BrowserCaptureError("The recorder is not ready.")
            try:
                self._current_directory, self._manifest = create_recording(
                    flow_name,
                    self.recording_root,
                    audio_mode=audio_mode,
                    audio_selection=audio_selection,
                    audio_device=audio_device,
                )
            except ValueError as error:
                raise BrowserCaptureError(str(error)) from error
            self._events_file = self._current_directory / "actions.jsonl"
            self._segment_number = 0
            self._snapshots = self._events = self._frames = 0
            self._error = None
            self._last_url = None
            self._last_tick_ns = None
            self._capture_gaps = []
            self._pause_started_ns = None
            self._stop_from_paused = False
            self._frame_gap_recorded = False
            self._last_auth_check_ns = 0
            self._segment_started_event.clear()
            self._started_event.clear()
            self._state = "prepared"
            return self.status()

    def activate(self) -> dict:
        with self._lock:
            if self._state != "prepared":
                raise BrowserCaptureError("Prepare a named flow before capture starts.")
            self._state = "recording"
            self._segment_boundary.clear()
            self._thread = threading.Thread(
                target=self._capture_loop,
                name="record-flow-browser-capture",
                daemon=True,
            )
            self._thread.start()
        if not self._started_event.wait(timeout=10):
            self._fail("The browser did not produce a video frame.")
            raise BrowserCaptureError(self._error)
        with self._lock:
            if self._state == "failed":
                raise BrowserCaptureError(self._error or "Browser capture failed.")
            result = self.status()
            result["segmentIndex"] = 0
            return result

    def start(
        self,
        flow_name: str,
        *,
        audio_mode: str = "none",
        audio_selection: str = "none",
        audio_device: dict | None = None,
    ) -> dict:
        self.prepare(
            flow_name,
            audio_mode=audio_mode,
            audio_selection=audio_selection,
            audio_device=audio_device,
        )
        return self.activate()

    def cancel_prepared(self) -> dict:
        with self._lock:
            if self._state != "prepared" or not self._manifest:
                raise BrowserCaptureError("There is no prepared recording to cancel.")
            self._manifest["status"] = "cancelled-before-capture"
            self._manifest["stoppedWallTimeNs"] = time.time_ns()
            self._manifest["stoppedMonotonicNs"] = time.monotonic_ns()
            write_json(self._current_directory / "manifest.json", self._manifest)
            self._state = "ready"
            return self.status()

    def pause(self) -> dict:
        with self._condition:
            if self._state != "recording":
                raise BrowserCaptureError("Only an active recording can be paused.")
            self._state = "pausing"
            self._condition.notify_all()
        if not self._segment_boundary.wait(timeout=15):
            self._fail("The video segment did not stop when capture was paused.")
        with self._lock:
            if self._state == "failed":
                raise BrowserCaptureError(self._error or "Capture failed while pausing.")
            self._pause_started_ns = time.monotonic_ns()
            self._state = "paused"
            if self._manifest is not None and self._pause_started_ns is not None:
                self._manifest["pauses"].append(
                    {"startMonotonicNs": self._pause_started_ns}
                )
                write_json(self._current_directory / "manifest.json", self._manifest)
            self._write_event(
                {"type": "capture-paused", "observedMonotonicNs": time.monotonic_ns()}
            )
            return self.status()

    def resume(self) -> dict:
        with self._condition:
            if self._state != "paused":
                raise BrowserCaptureError("Only a paused recording can be resumed.")
            # Discard every queued page event produced while capture was paused.
            try:
                with self._driver_lock:
                    self._install_collector()
                    self.driver.execute_script(
                        "window.__recordFlowPaused=true;"
                        "document.activeElement?.blur()"
                    )
                    self.driver.execute_script(
                        "return window.__recordFlowDrain?.() || null"
                    )
                    self.driver.execute_script(
                        "window.__recordFlowPaused=false;"
                        "sessionStorage.removeItem('__recordFlowCapturePausedV1');"
                        "window.__recordFlowSnapshot=true"
                    )
                    self._last_url = safe_url(self.driver.current_url)
            except Exception as error:  # Selenium errors may contain sensitive URLs.
                self._fail("The browser could not safely resume capture.")
                raise BrowserCaptureError(self._error) from error
            resumed_ns = time.monotonic_ns()
            if self._manifest and self._manifest["pauses"]:
                pause = self._manifest["pauses"][-1]
                pause["endMonotonicNs"] = resumed_ns
                pause["durationNs"] = resumed_ns - pause["startMonotonicNs"]
                write_json(self._current_directory / "manifest.json", self._manifest)
            self._write_event(
                {"type": "capture-resumed", "observedMonotonicNs": resumed_ns}
            )
            self._pause_started_ns = None
            self._segment_started_event.clear()
            self._state = "recording"
            self._segment_boundary.clear()
            self._condition.notify_all()
        if not self._segment_started_event.wait(timeout=10):
            self._fail("The browser did not resume its video segment.")
            raise BrowserCaptureError(self._error or "The browser did not resume capture.")
        with self._lock:
            if self._state == "failed":
                raise BrowserCaptureError(self._error or "Capture failed while resuming.")
            result = self.status()
            result["segmentIndex"] = self._segment_number - 1
            return result

    def stop(
        self,
        audio_segments: list[dict] | None = None,
        *,
        audio_failure: str | None = None,
    ) -> dict:
        with self._condition:
            if self._state not in {"recording", "paused"}:
                raise BrowserCaptureError("There is no active recording to stop.")
            self._stop_from_paused = self._state == "paused"
            if self._stop_from_paused and self._manifest and self._manifest["pauses"]:
                pause = self._manifest["pauses"][-1]
                if "endMonotonicNs" not in pause:
                    pause["endMonotonicNs"] = time.monotonic_ns()
                    pause["durationNs"] = pause["endMonotonicNs"] - pause["startMonotonicNs"]
                    write_json(self._current_directory / "manifest.json", self._manifest)
            self._state = "stopping"
            self._condition.notify_all()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=40)
            if thread.is_alive():
                self._fail("The browser capture worker did not stop.")
                raise BrowserCaptureError(self._error)
        with self._lock:
            if self._state == "failed":
                raise BrowserCaptureError(self._error or "Capture failed.")
        try:
            self._finalize(audio_segments or [], audio_failure=audio_failure)
        except BrowserCaptureError as error:
            self._fail(str(error))
            raise
        except Exception as error:
            self._fail(f"Recording could not be finalized ({type(error).__name__}).")
            raise BrowserCaptureError(self._error or "Recording could not be finalized.") from error
        with self._lock:
            self._state = (
                "complete"
                if self._manifest and self._manifest.get("status") in {"complete", "video-only"}
                else "recovered"
            )
            return self.status()

    def close(self) -> None:
        with self._lock:
            state = self._state
        if state in {"recording", "paused", "pausing"}:
            try:
                self.stop()
            except BrowserCaptureError:
                pass
        self._shutdown = True
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=10)
        elif self._state == "prepared":
            self.cancel_prepared()

    def recover(self, audio_segments: list[dict]) -> dict:
        """Index closed audio files after a browser-side capture failure."""
        with self._lock:
            if (
                self._state not in {"failed", "prepared"}
                or self._manifest is None
                or self._current_directory is None
            ):
                raise BrowserCaptureError("There is no partial recording to recover.")
            directory = self._current_directory.resolve()
            clean_segments = []
            segments_directory = (directory / "segments").resolve()
            for item in audio_segments:
                if not isinstance(item, dict):
                    raise BrowserCaptureError("Audio segment metadata is invalid.")
                name = item.get("file")
                if (
                    not isinstance(name, str)
                    or Path(name).name != name
                    or not re.fullmatch(r"audio-\d{3,}\.wav", name)
                ):
                    raise BrowserCaptureError("Audio segment metadata is invalid.")
                path = (segments_directory / name).resolve()
                if (
                    not path.is_relative_to(segments_directory)
                    or not path.is_file()
                    or path.stat().st_size == 0
                ):
                    raise BrowserCaptureError("A recoverable microphone segment is missing.")
                clean_segments.append(
                    {
                        "file": name,
                        "firstSampleMonotonicNs": _safe_timestamp(
                            item.get("firstSampleMonotonicNs")
                        ),
                        "stoppedMonotonicNs": _safe_timestamp(
                            item.get("stoppedMonotonicNs")
                        ),
                        "sampleRate": _safe_number(item.get("sampleRate")),
                        "channels": _safe_int(item.get("channels")),
                        "frames": _safe_int(item.get("frames")),
                    }
                )
            clean_video_segments = []
            raw_video_segments = self._manifest.get("segments")
            if not isinstance(raw_video_segments, list):
                raise BrowserCaptureError("The partial browser segment inventory is invalid.")
            for item in raw_video_segments:
                if not isinstance(item, dict):
                    raise BrowserCaptureError("The partial browser segment inventory is invalid.")
                raw_path = item.get("path")
                if isinstance(raw_path, str):
                    path = Path(raw_path)
                    if not path.is_absolute():
                        path = directory / path
                else:
                    name = item.get("file")
                    if not isinstance(name, str) or Path(name).is_absolute():
                        raise BrowserCaptureError("A partial browser segment path is invalid.")
                    path = directory / name
                if path.is_symlink():
                    raise BrowserCaptureError("A partial browser segment must not be a symbolic link.")
                path = path.resolve()
                if (
                    not path.is_relative_to(segments_directory)
                    or not re.fullmatch(r"browser-\d{3,}\.mp4", path.name)
                    or not path.is_file()
                    or path.stat().st_size == 0
                ):
                    raise BrowserCaptureError("A partial browser video segment is missing.")
                record = {
                    key: value for key, value in item.items()
                    if key not in {"path", "file"}
                }
                record["file"] = str(path.relative_to(directory))
                clean_video_segments.append(record)

            now_wall_ns = time.time_ns()
            now_monotonic_ns = time.monotonic_ns()
            if self._manifest.get("audioMode") == "none" and clean_segments:
                raise BrowserCaptureError(
                    "Audio segments cannot be recovered for a video-only recording."
                )
            self._manifest["segments"] = clean_video_segments
            self._manifest["audioSegments"] = clean_segments
            if self._manifest.get("audioMode") == "none":
                self._manifest["audioSource"] = "none"
            else:
                self._manifest["audioSource"] = (
                    "microphone-partial" if clean_segments else "missing"
                )
            self._manifest["counts"] = {
                "actions": self._events,
                "snapshots": self._snapshots,
                "videoFrames": self._frames,
            }
            self._manifest.setdefault("stoppedWallTimeNs", now_wall_ns)
            self._manifest.setdefault("stoppedMonotonicNs", now_monotonic_ns)
            self._manifest["clockCalibration"] = {
                "wallMinusMonotonicNs": now_wall_ns - now_monotonic_ns
            }
            self._manifest["recovery"] = {
                "status": "partial",
                "reason": (
                    "capture could not start"
                    if self._state == "prepared"
                    else "browser capture ended before Stop"
                ),
            }
            self._manifest["status"] = "incomplete"
            self._manifest["error"] = "Recording ended before a complete browser capture."
            self._manifest["captureGaps"] = self._capture_gaps
            finalize_hashes(directory, self._manifest)
            self._state = "recovered"
            return self.status()

    def controller_lost(self) -> None:
        """Stop capture and leave a partial manifest if the native controller vanishes."""
        self._fail("Recording controller was lost.")

    def _capture_loop(self) -> None:
        try:
            try:
                self._run_capture_loop()
            except BrowserCaptureError as error:
                self._fail(str(error))
            except Exception as error:  # Keep private browser details out of logs.
                self._fail(f"Browser capture failed ({type(error).__name__}).")
        finally:
            self._segment_boundary.set()

    def _run_capture_loop(self) -> None:
        while True:
            with self._condition:
                state = self._state
                while state == "paused":
                    self._condition.wait(timeout=0.25)
                    state = self._state
                if state == "stopping":
                    if self._stop_from_paused:
                        self._discard_paused_events()
                    else:
                        self._capture_boundary(mark_paused=False)
                    self._finish_segment()
                    return
                if state == "failed" or self._shutdown:
                    self._abort_segment()
                    return
                if state == "pausing":
                    self._capture_boundary(mark_paused=True)
                    self._finish_segment()
                    # Frame intervals must not span an intentional pause; the
                    # next segment starts a fresh gap-measurement interval.
                    self._last_tick_ns = None
                    self._segment_boundary.set()
                    while self._state == "pausing":
                        self._condition.wait(timeout=0.25)
                    continue
                if state != "recording":
                    self._abort_segment()
                    return

            started_ns = time.monotonic_ns()
            try:
                captured = self._capture_iteration()
                if captured is None:
                    continue
                with self._lock:
                    self._frames += 1
                    self._started_event.set()
                captured_ns = time.monotonic_ns()
                if self._last_tick_ns is not None:
                    gap = captured_ns - self._last_tick_ns
                    if gap > 1_000_000_000:
                        self._capture_gaps.append(
                            {
                                "startMonotonicNs": self._last_tick_ns,
                                "durationNs": gap,
                                "reason": "browser-frame-gap",
                            }
                        )
                self._last_tick_ns = captured_ns
            except BrowserCaptureError as error:
                self._fail(str(error))
                return
            except Exception as error:  # Do not leak URLs, page text, or driver logs.
                self._fail(f"Browser capture failed ({type(error).__name__}).")
                return
            elapsed = (time.monotonic_ns() - started_ns) / 1_000_000_000
            time.sleep(max(0.0, 1 / 15 - elapsed))

    def _capture_boundary(self, *, mark_paused: bool) -> None:
        """Drain the last active actions and frame before closing a video segment."""
        with self._driver_lock:
            self._install_collector()
            drained = self.driver.execute_script(
                "return window.__recordFlowDrain?.() || null"
            )
            current_url = self.driver.current_url
            safe_location = safe_url(current_url)
            origin = _origin(current_url)
            if self.approved_origins and origin not in self.approved_origins:
                raise BrowserCaptureError(
                    "The browser moved outside an approved sign-in origin; capture stopped."
                )
            now_ns = time.monotonic_ns()
            if (
                self.authenticated_check is not None
                and now_ns - self._last_auth_check_ns >= 1_000_000_000
            ):
                self.driver.switch_to.default_content()
                if not self.authenticated_check(self.driver):
                    raise BrowserCaptureError(
                        "EA authentication is no longer visible; capture stopped."
                    )
                self._last_auth_check_ns = now_ns
            frame = self.driver.execute_cdp_cmd(
                "Page.captureScreenshot",
                {"format": "jpeg", "quality": 76, "fromSurface": True},
            )
            self._write_drained_events(drained)
            if safe_location != self._last_url:
                self._write_event(
                    {
                        "type": "navigation",
                        "url": safe_location,
                        "observedMonotonicNs": time.monotonic_ns(),
                    }
                )
                self._last_url = safe_location
                self._write_snapshot()
            if isinstance(drained, dict) and drained.get("snapshot"):
                self._write_snapshot()
            if mark_paused:
                self.driver.execute_script(
                    "window.__recordFlowPaused=true;"
                    "sessionStorage.setItem('__recordFlowCapturePausedV1','1')"
                )
            else:
                self.driver.execute_script(
                    "window.__recordFlowPaused=false;"
                    "sessionStorage.removeItem('__recordFlowCapturePausedV1');"
                    "sessionStorage.removeItem('__recordFlowPendingEventsV1')"
                )
            if self._segment is not None:
                self._segment.write_jpeg(frame["data"])
                with self._lock:
                    self._frames += 1

    def _discard_paused_events(self) -> None:
        with self._driver_lock:
            self._install_collector()
            self.driver.execute_script(
                "window.__recordFlowQueue=[];"
                "window.__recordFlowPaused=false;"
                "sessionStorage.removeItem('__recordFlowPendingEventsV1');"
                "sessionStorage.removeItem('__recordFlowCapturePausedV1')"
            )

    def _capture_iteration(self) -> dict | None:
        with self._driver_lock:
            self._install_collector()
            drained = self.driver.execute_script(
                "return window.__recordFlowDrain?.() || null"
            )
            current_url = self.driver.current_url
            safe_location = safe_url(current_url)
            origin = _origin(current_url)
            if self.approved_origins and origin not in self.approved_origins:
                raise BrowserCaptureError(
                    "The browser moved outside an approved sign-in origin; capture stopped."
                )
            if self.authenticated_check is not None:
                self.driver.switch_to.default_content()
                if not self.authenticated_check(self.driver):
                    raise BrowserCaptureError(
                        "EA authentication is no longer visible; capture stopped."
                    )
            frame_count = self.driver.execute_script(
                "return document.querySelectorAll('iframe,frame').length"
            )
            frame = self.driver.execute_cdp_cmd(
                "Page.captureScreenshot",
                {"format": "jpeg", "quality": 76, "fromSurface": True},
            )
            # Do not commit an in-flight frame, event, or snapshot after Pause/Stop.
            with self._lock:
                if self._state != "recording":
                    return None
            self._write_drained_events(drained)
            if safe_location != self._last_url:
                self._write_event(
                    {
                        "type": "navigation",
                        "url": safe_location,
                        "observedMonotonicNs": time.monotonic_ns(),
                    }
                )
                self._last_url = safe_location
                self._write_snapshot()
            if isinstance(drained, dict) and drained.get("snapshot"):
                self._write_snapshot()
            if frame_count and not self._frame_gap_recorded:
                self._frame_gap_recorded = True
                gap = {
                    "startMonotonicNs": time.monotonic_ns(),
                    "reason": "frame-dom-not-inspected",
                }
                self._capture_gaps.append(gap)
                self._write_event(
                    {
                        "type": "frame-dom-not-inspected",
                        "frameCount": min(int(frame_count), 100),
                        "observedMonotonicNs": gap["startMonotonicNs"],
                    }
                )
            if self._segment is None:
                self._start_segment(frame)
            else:
                self._segment.write_jpeg(frame["data"])
            return frame

    def _install_collector(self) -> None:
        with self._driver_lock:
            installed = self.driver.execute_script("return window.__recordFlowVersion === 1")
            if not installed:
                self.driver.execute_script(_SCRIPT)
                self.driver.execute_script(
                    "window.__recordFlowSnapshot=true; return true"
                )

    def _start_segment(self, first_frame: dict[str, Any]) -> None:
        with self._driver_lock:
            width, height = self.driver.execute_script(
                "return [document.documentElement.clientWidth, document.documentElement.clientHeight]"
            )
        path = (
            self._current_directory
            / "segments"
            / f"browser-{self._segment_number:03d}.mp4"
        )
        self._segment_number += 1
        self._segment = VideoSegment(path, width=width, height=height)
        self._segment.write_jpeg(first_frame["data"])
        self._segment_started_event.set()
        self._write_event(
            {
                "type": "capture-segment-start",
                "segment": self._segment_number - 1,
                "observedMonotonicNs": time.monotonic_ns(),
            }
        )

    def _finish_segment(self) -> None:
        if self._segment is None:
            return
        segment = self._segment
        self._segment = None
        record = segment.finish()
        record["segment"] = self._segment_number - 1
        self._manifest["segments"].append(record)
        write_json(self._current_directory / "manifest.json", self._manifest)

    def _abort_segment(self) -> None:
        if self._segment is not None:
            self._segment.abort()
            self._segment = None

    def _write_drained_events(self, drained: object) -> None:
        if not isinstance(drained, dict) or not isinstance(drained.get("events"), list):
            return
        for item in drained["events"][:250]:
            if not isinstance(item, dict):
                continue
            event_type = item.get("type")
            if event_type not in _EVENT_TYPES:
                continue
            record = {
                "type": event_type,
                "observedMonotonicNs": time.monotonic_ns(),
                "pageTimeMs": _safe_number(item.get("pageTimeMs")),
                "tag": safe_identifier(item.get("tag"), 32),
                "role": safe_text(item.get("role"), 48),
                "id": safe_identifier(item.get("id")),
                "classes": [
                    value
                    for value in (
                        safe_identifier(entry, 64)
                        for entry in item.get("classes", [])[:4]
                    )
                    if value
                ],
                "label": safe_text(item.get("label")),
                "bounds": {
                    key: _safe_int(item.get(key))
                    for key in ("x", "y", "width", "height")
                },
            }
            detail = item.get("detail")
            if event_type == "control-change" and isinstance(detail, dict):
                record["checked"] = detail.get("checked") is True
                selected_index = _safe_int(detail.get("selectedIndex"))
                if selected_index is not None:
                    record["selectedIndex"] = selected_index
            elif event_type == "scroll" and isinstance(detail, dict):
                record["scroll"] = {
                    key: _safe_int(detail.get(key)) for key in ("x", "y")
                }
            self._write_event(record)

    def _write_event(self, record: dict) -> None:
        if self._events_file is None:
            return
        append_jsonl(self._events_file, record)
        with self._lock:
            self._events += 1

    def _write_snapshot(self) -> None:
        try:
            with self._driver_lock:
                structure = self.driver.execute_script(
                    "return window.__recordFlowStructure?.() || null"
                )
        except Exception as error:
            raise BrowserCaptureError("The browser page structure could not be read safely.") from error
        if not isinstance(structure, dict):
            return
        safe_elements = []
        for element in structure.get("elements", [])[:200]:
            if not isinstance(element, dict):
                continue
            tag = safe_identifier(element.get("tag"), 32)
            if tag not in _STRUCTURE_TAGS:
                continue
            input_type = safe_text(element.get("type"), 24)
            safe_elements.append(
                {
                    "tag": tag,
                    "role": safe_text(element.get("role"), 48),
                    "type": input_type,
                    "id": safe_identifier(element.get("id")),
                    "name": safe_identifier(element.get("name")),
                    "classes": [
                        value
                        for value in (
                            safe_identifier(entry, 64)
                            for entry in element.get("classes", [])[:4]
                        )
                        if value
                    ],
                    "label": safe_text(element.get("label")),
                    "editable": element.get("editable") is True,
                    "bounds": {
                        key: _safe_int(element.get(key))
                        for key in ("x", "y", "width", "height")
                    },
                }
            )
        viewport = structure.get("viewport")
        snapshot = {
            "capturedMonotonicNs": time.monotonic_ns(),
            "url": safe_url(structure.get("url")),
            "title": safe_text(structure.get("title")),
            "viewport": {
                key: _safe_int(viewport.get(key))
                for key in ("width", "height", "scrollX", "scrollY")
            } if isinstance(viewport, dict) else None,
            "elements": safe_elements,
            "truncated": structure.get("truncated") is True,
        }
        path = self._current_directory / "snapshots" / f"structure-{self._snapshots:04d}.json"
        write_json(path, snapshot)
        self._snapshots += 1

    def _finalize(
        self,
        audio_segments: list[dict],
        *,
        audio_failure: str | None = None,
    ) -> None:
        if self._current_directory is None or self._manifest is None:
            raise BrowserCaptureError("No recording directory is available.")
        manifest = self._manifest
        manifest["status"] = "video-only"
        manifest["audioSource"] = (
            "none" if manifest.get("audioMode") == "none" else "microphone-pending"
        )
        manifest["stoppedWallTimeNs"] = time.time_ns()
        manifest["stoppedMonotonicNs"] = time.monotonic_ns()
        manifest["counts"] = {
            "actions": self._events,
            "snapshots": self._snapshots,
            "videoFrames": self._frames,
        }
        manifest["captureGaps"] = self._capture_gaps
        manifest["clockCalibration"] = {
            "wallMinusMonotonicNs": time.time_ns() - time.monotonic_ns()
        }
        segments = manifest["segments"]
        if not segments:
            raise BrowserCaptureError("No valid browser video segment was captured.")
        final_video = self._current_directory / "browser.mp4"
        if len(segments) == 1:
            os.replace(segments[0]["path"], final_video)
        else:
            concat = self._current_directory / "segments" / "concat.txt"
            lines = []
            for segment in segments:
                escaped = str(Path(segment["path"]).resolve()).replace("'", "'\\''")
                lines.append(f"file '{escaped}'")
            concat.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.chmod(concat, 0o600)
            result = subprocess_run_ffmpeg(concat, final_video)
            manifest["videoAssembly"] = result
        os.chmod(final_video, 0o600)
        if audio_failure is not None:
            if manifest.get("audioMode") != "microphone":
                raise BrowserCaptureError(
                    "Audio failure cannot be recorded for a video-only flow."
                )
            partial_audio = []
            for item in audio_segments:
                if not isinstance(item, dict) or not isinstance(item.get("file"), str):
                    raise BrowserCaptureError("Audio segment metadata is invalid.")
                self._resolve_audio_segment(item["file"])
                partial_audio.append(
                    {
                        "file": item["file"],
                        "firstSampleMonotonicNs": _safe_timestamp(
                            item.get("firstSampleMonotonicNs")
                        ),
                        "stoppedMonotonicNs": _safe_timestamp(
                            item.get("stoppedMonotonicNs")
                        ),
                        "sampleRate": _safe_number(item.get("sampleRate")),
                        "channels": _safe_int(item.get("channels")),
                        "frames": _safe_int(item.get("frames")),
                    }
                )
            manifest["status"] = "incomplete"
            manifest["audioSource"] = "microphone-partial"
            manifest["audioFailure"] = audio_failure
            manifest["error"] = audio_failure
            manifest["audioSegments"] = partial_audio
        else:
            self._assemble_audio(audio_segments, manifest)
        manifest["segments"] = [
            {key: value for key, value in segment.items() if key != "path"}
            for segment in segments
        ]
        manifest["videoFile"] = "browser.mp4"
        summary_path = self._current_directory / "summary.md"
        summary_path.write_text(self._summary(manifest), encoding="utf-8")
        os.chmod(summary_path, 0o600)
        finalize_hashes(self._current_directory, manifest)

    def _assemble_audio(self, audio_segments: list[dict], manifest: dict) -> None:
        if manifest.get("audioMode") == "none":
            if audio_segments:
                raise BrowserCaptureError(
                    "Audio segments were supplied for a video-only recording."
                )
            manifest["status"] = "video-only"
            manifest["audioSource"] = "none"
            return
        if not audio_segments:
            raise BrowserCaptureError(
                "Microphone audio is missing from an audio-enabled recording."
            )
        lines = []
        for item in audio_segments:
            name = item.get("file")
            if not isinstance(name, str):
                raise BrowserCaptureError("Audio segment metadata is invalid.")
            path = self._resolve_audio_segment(name)
            escaped = str(path).replace("'", "'\\''")
            lines.append(f"file '{escaped}'")
        concat = self._current_directory / "segments" / "audio-concat.txt"
        concat.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.chmod(concat, 0o600)
        output = self._current_directory / "commentary.wav"
        import subprocess

        result = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "concat", "-safe", "0", "-i", str(concat),
                "-vn", "-c:a", "pcm_s16le", str(output),
            ],
            capture_output=True,
            check=False,
            timeout=60,
        )
        if result.returncode != 0 or not output.is_file() or output.stat().st_size == 0:
            raise BrowserCaptureError("FFmpeg could not assemble the narration audio.")
        os.chmod(output, 0o600)
        probe = subprocess_run_probe(output, "a:0")
        if not probe.get("durationSeconds", 0) > 0:
            raise BrowserCaptureError("The narration audio did not pass validation.")
        manifest["status"] = "complete"
        manifest["audioSource"] = "microphone"
        manifest["audioFile"] = "commentary.wav"
        manifest["audioSegments"] = audio_segments
        manifest["audioDurationSeconds"] = probe["durationSeconds"]
        manifest["synchronization"] = self._synchronization(audio_segments)
        if manifest["synchronization"]["withinTarget"] is not True:
            raise BrowserCaptureError(
                "Audio/video segment alignment exceeds 100 milliseconds."
            )

    def _resolve_audio_segment(self, name: str) -> Path:
        if Path(name).name != name or not re.fullmatch(r"audio-\d{3,}\.wav", name):
            raise BrowserCaptureError("Audio segment metadata is invalid.")
        segments_directory = (self._current_directory / "segments").resolve()
        path = (segments_directory / name).resolve()
        if not path.is_relative_to(segments_directory):
            raise BrowserCaptureError("Audio segment is outside the recording directory.")
        if not path.is_file() or path.stat().st_size == 0:
            raise BrowserCaptureError("A microphone audio segment is missing.")
        return path

    def _synchronization(self, audio_segments: list[dict]) -> dict:
        offsets = []
        for index, item in enumerate(audio_segments):
            if index >= len(self._manifest["segments"]):
                break
            video_start = self._manifest["segments"][index]["startedMonotonicNs"]
            audio_start = item.get("firstSampleMonotonicNs")
            if isinstance(audio_start, int):
                offsets.append(audio_start - video_start)
        maximum = max((abs(value) for value in offsets), default=0)
        matched = len(offsets) == len(audio_segments) == len(self._manifest["segments"])
        return {
            "segmentStartOffsetNs": offsets,
            "maxAbsoluteOffsetMs": maximum / 1_000_000,
            "acceptanceTargetMs": 100,
            "withinTarget": matched and maximum <= 100_000_000,
            "method": "same-host monotonic timestamps at each media segment start",
        }

    def _summary(self, manifest: dict) -> str:
        return (
            f"# Recording: {manifest['flowName']}\n\n"
            f"- Status: `{manifest['status']}`\n"
            f"- Capture scope: {manifest['captureScope']}\n"
            f"- Video: `browser.mp4` ({self._frames} frames)\n"
            f"- Actions: {self._events}\n"
            f"- Structure snapshots: {self._snapshots}\n"
            f"- Audio: `{manifest.get('audioSource', 'not-started')}`\n"
            f"- Audio/video alignment: "
            f"{manifest.get('synchronization', {}).get('maxAbsoluteOffsetMs', 'not available')} ms\n"
            f"- Capture gaps over 1 second: {len(self._capture_gaps)}\n"
        )

    def _fail(self, message: str) -> None:
        with self._driver_lock:
            with self._condition:
                if self._state in {"ready", "complete", "recovered", "failed"}:
                    return
                self._error = message
                if self._segment is not None:
                    try:
                        self._finish_segment()
                    except Exception:
                        self._abort_segment()
                self._state = "failed"
                self._started_event.set()
                self._abort_segment()
                if self._manifest is not None and self._current_directory is not None:
                    self._manifest["status"] = "incomplete"
                    self._manifest["error"] = message
                    if (
                        self._manifest.get("audioMode") == "microphone"
                        and self._manifest.get("audioSource") == "microphone-pending"
                    ):
                        self._manifest["audioSource"] = "missing"
                    self._manifest["captureGaps"] = self._capture_gaps
                    write_json(self._current_directory / "manifest.json", self._manifest)
                self._condition.notify_all()


def subprocess_run_ffmpeg(concat: Path, output: Path) -> dict:
    """Assemble pause-separated segments without exposing media to logs."""
    import subprocess

    result = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "concat", "-safe", "0", "-i", str(concat),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
            "-fps_mode", "vfr", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            str(output),
        ],
        capture_output=True,
        check=False,
        timeout=60,
    )
    if result.returncode != 0 or not output.is_file() or output.stat().st_size == 0:
        raise BrowserCaptureError("FFmpeg could not assemble the paused video segments.")
    os.chmod(output, 0o600)
    return {"codec": "h264", "segments": len(concat.read_text().splitlines())}


def subprocess_run_probe(path: Path, selector: str) -> dict:
    import subprocess

    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", selector,
            "-show_entries", "stream=codec_name,sample_rate,channels,width,height",
            "-show_entries", "format=duration", "-of", "json", str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    if result.returncode:
        return {}
    try:
        metadata = json.loads(result.stdout)
        stream = metadata["streams"][0]
        stream["durationSeconds"] = float(metadata["format"]["duration"])
        return stream
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError):
        return {}


def _safe_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _safe_int(value: object) -> int | None:
    number = _safe_number(value)
    return int(number) if number is not None and abs(number) < 100_000_000 else None


def _safe_timestamp(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value < 2**63 else None


def _origin(value: str) -> str | None:
    from urllib.parse import urlsplit

    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname:
            return None
        host = parsed.hostname.encode("idna").decode("ascii").lower()
        if parsed.port:
            host = f"{host}:{parsed.port}"
        return f"{parsed.scheme}://{host}"
    except (UnicodeError, ValueError):
        return None
