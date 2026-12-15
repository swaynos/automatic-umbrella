#!/usr/bin/env python3
"""Start or control the local, human-operated record-flow browser session."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import platform
import socket
import socketserver
import subprocess
import sys
import threading
import time
from typing import Any

from selenium.common.exceptions import WebDriverException

import config
import login
from recording.artifacts import write_json
from recording.browser import BrowserCaptureError, BrowserRecorder
from recording.codegen_session import CodegenSessionError, capture_codegen_flow
from recording.privacy import safe_flow_name
from recording.validation import (
    ValidationError,
    verify_codegen_flow,
    verify_recording,
)


STATE_DIRECTORY = config.STATE_DIRECTORY / "record-flow"
SOCKET_PATH = STATE_DIRECTORY / "control.sock"
STATUS_PATH = STATE_DIRECTORY / "status.json"
LOCK_PATH = STATE_DIRECTORY / "daemon.lock"
LOG_PATH = STATE_DIRECTORY / "daemon.log"
PROJECT_ROOT = Path(__file__).resolve().parents[1]
RECORDING_ROOT = PROJECT_ROOT / "recordings"
NATIVE_APP = PROJECT_ROOT / ".build" / "RecordFlow.app"


class RecorderServiceError(RuntimeError):
    """A safe-to-display recorder service failure."""


class RecorderService:
    """Own one dedicated, authenticated Chrome session and many flow records."""

    def __init__(
        self,
        driver,
        recording_root: Path = RECORDING_ROOT,
        status_path: Path = STATUS_PATH,
    ):
        self.status_path = Path(status_path)
        self.driver = driver
        self.recorder = BrowserRecorder(
            driver,
            recording_root,
            approved_origins=tuple(config.AUTH_ORIGINS),
            authenticated_check=login.is_logged_in,
        )
        self._lock = threading.RLock()
        self._shutdown = threading.Event()
        self._queued_flow: str | None = None
        self._server: _ControlServer | None = None
        self._native: subprocess.Popen | None = None
        self._startup_state = "starting"
        self._startup_error: str | None = None
        self._last_controller_heartbeat = time.monotonic()
        self._watchdog_stop = threading.Event()
        self._microphone_active = False
        self._microphone_level = 0.0
        self._login_confirmed = threading.Event()

    def public_status(self) -> dict:
        with self._lock:
            result = self.recorder.status()
            state = result["state"]
            audio_source = result.get("audioSource")
            audio_mode = result.get("audioMode")
            if self._microphone_active:
                audio_status = "capturing"
            elif audio_mode == "none" and state in {
                "prepared", "recording", "pausing", "paused", "stopping", "complete"
            }:
                audio_status = "video-only"
            elif audio_source == "microphone":
                audio_status = "saved" if state == "complete" else "partial"
            elif audio_source in {"microphone-partial", "missing"}:
                audio_status = "partial"
            elif state in {"recording", "pausing", "paused", "stopping"}:
                audio_status = "off"
            elif state == "complete":
                audio_status = "video-only"
            else:
                audio_status = "not-started"
            result.update(
                {
                    "service": self._startup_state,
                    "queuedFlow": self._queued_flow,
                    "appUrl": config.APP_ORIGIN,
                    "audio": audio_status,
                    "microphoneLevel": self._microphone_level,
                }
            )
            if self._startup_error:
                result["error"] = self._startup_error
            return result

    def handle(self, request: dict) -> dict:
        command = request.get("command")
        with self._lock:
            if command == "status":
                return self.public_status()
            if command == "check-session":
                if self._startup_state != "ready":
                    raise RecorderServiceError("Complete EA sign-in before starting capture.")
                try:
                    if not self.driver.window_handles:
                        raise RecorderServiceError(
                            "The dedicated EA Chrome window is closed. Restart the browser session."
                        )
                    authenticated = login.is_logged_in(self.driver)
                except WebDriverException as error:
                    raise RecorderServiceError(
                        "The dedicated EA Chrome session is unavailable. Restart the browser session."
                    ) from error
                if not authenticated:
                    raise RecorderServiceError(
                        "EA access is not verified. Complete sign-in in the dedicated Chrome window, "
                        "then run the record command again. Capture is off."
                    )
                return self.public_status()
            if command == "confirm-login":
                if self._startup_state != "authentication-required":
                    raise RecorderServiceError("Manual sign-in is not pending.")
                if not login.is_logged_in(self.driver):
                    raise RecorderServiceError(
                        "EA sign-in is not verified yet. Complete it in the open Chrome window."
                    )
                self._login_confirmed.set()
                return self.public_status()
            if command == "prepare" and self._startup_state != "ready":
                raise RecorderServiceError("Complete EA sign-in before starting capture.")
            if command == "heartbeat":
                self._last_controller_heartbeat = time.monotonic()
                if isinstance(request.get("microphoneActive"), bool):
                    self._microphone_active = request["microphoneActive"]
                level = request.get("microphoneLevel")
                if isinstance(level, (int, float)) and not isinstance(level, bool):
                    self._microphone_level = min(1.0, max(0.0, float(level)))
                if not self._microphone_active:
                    self._microphone_level = 0.0
                return self.public_status()
            if command == "controller-lost":
                self._microphone_active = False
                self._microphone_level = 0.0
                self.recorder.controller_lost()
                self._write_status()
                return self.public_status()
            if command == "set-flow":
                if self.recorder.status()["state"] not in {"ready", "complete", "recovered"}:
                    raise RecorderServiceError("Stop the active flow before choosing another name.")
                display, _slug = safe_flow_name(request.get("flow", ""))
                self._queued_flow = display
                self._write_status()
                return self.public_status()
            if command == "clear-flow":
                if self.recorder.status()["state"] not in {"ready", "complete", "recovered"}:
                    raise RecorderServiceError("Stop the active flow before choosing another name.")
                self._queued_flow = None
                self._write_status()
                return self.public_status()
            if command == "prepare":
                flow = request.get("flow") or self._queued_flow
                if not isinstance(flow, str) or not flow:
                    raise RecorderServiceError("Enter a name for this recording.")
                audio_mode = request.get("audioMode", "none")
                audio_selection = request.get("audioSelection", "none")
                audio_uid = request.get("audioDeviceUID")
                audio_name = request.get("audioDeviceName")
                audio_device = None
                if audio_uid is not None or audio_name is not None:
                    if not isinstance(audio_uid, str) or not isinstance(audio_name, str):
                        raise RecorderServiceError("Resolved audio input metadata is invalid.")
                    audio_device = {"uid": audio_uid, "name": audio_name}
                try:
                    result = self.recorder.prepare(
                        flow,
                        audio_mode=audio_mode,
                        audio_selection=audio_selection,
                        audio_device=audio_device,
                    )
                except (ValueError, BrowserCaptureError) as error:
                    raise RecorderServiceError(str(error)) from error
                self._queued_flow = None
                self._write_status()
                return result
            if command == "activate":
                result = self.recorder.activate()
                self._write_status()
                return result
            if command == "cancel-prepare":
                result = self.recorder.cancel_prepared()
                self._write_status()
                return result
            if command == "pause":
                self._microphone_active = False
                self._microphone_level = 0.0
                result = self.recorder.pause()
                self._write_status()
                return result
            if command == "resume":
                self._microphone_active = (
                    self.recorder.status().get("audioMode") == "microphone"
                )
                result = self.recorder.resume()
                self._write_status()
                return result
            if command == "stop":
                self._microphone_active = False
                self._microphone_level = 0.0
                audio_segments = request.get("audioSegments", [])
                if not isinstance(audio_segments, list):
                    raise RecorderServiceError("Audio segment report is invalid.")
                result = self.recorder.stop(audio_segments)
                self._write_status()
                return result
            if command == "audio-failed":
                self._microphone_active = False
                self._microphone_level = 0.0
                audio_segments = request.get("audioSegments", [])
                if not isinstance(audio_segments, list):
                    raise RecorderServiceError("Audio segment report is invalid.")
                result = self.recorder.stop(
                    audio_segments,
                    audio_failure="selected audio input stopped producing samples",
                )
                self._write_status()
                return result
            if command == "recover":
                self._microphone_active = False
                self._microphone_level = 0.0
                audio_segments = request.get("audioSegments", [])
                if not isinstance(audio_segments, list):
                    raise RecorderServiceError("Audio segment report is invalid.")
                result = self.recorder.recover(audio_segments)
                self._write_status()
                return result
            if command == "close":
                state = self.recorder.status()["state"]
                if state in {"prepared", "recording", "pausing", "paused", "stopping"}:
                    raise RecorderServiceError(
                        "Stop or cancel the active flow in the recording panel before closing."
                    )
                self._microphone_active = False
                self._microphone_level = 0.0
                self._shutdown.set()
                self._login_confirmed.set()
                if self._server is not None:
                    threading.Thread(target=self._server.shutdown, daemon=True).start()
                return {"state": "closing"}
            raise RecorderServiceError("Unknown recorder command.")

    def set_startup(self, state: str, error: str | None = None) -> None:
        with self._lock:
            self._startup_state = state
            self._startup_error = error
            self._write_status()

    def _write_status(self) -> None:
        write_json(self.status_path, self.public_status())

    def serve(self) -> None:
        STATE_DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(STATE_DIRECTORY, 0o700)
        if len(str(SOCKET_PATH).encode()) >= 104:
            raise RecorderServiceError("The private recorder socket path is too long.")
        if SOCKET_PATH.exists():
            if SOCKET_PATH.is_socket():
                SOCKET_PATH.unlink()
            else:
                raise RecorderServiceError("The recorder socket path is not a socket.")
        server = _ControlServer(str(SOCKET_PATH), self)
        os.chmod(SOCKET_PATH, 0o600)
        self._server = server
        self.set_startup("ready")
        watchdog = threading.Thread(
            target=self._watch_controller,
            name="record-flow-controller-watchdog",
            daemon=True,
        )
        watchdog.start()
        try:
            server.serve_forever(poll_interval=0.2)
        finally:
            self._watchdog_stop.set()
            watchdog.join(timeout=2)
            self.set_startup("closing")
            self.recorder.close()
            try:
                self.driver.quit()
            except Exception:
                pass
            server.server_close()
            if SOCKET_PATH.exists() and SOCKET_PATH.is_socket():
                SOCKET_PATH.unlink()
            self.set_startup("closed")

    def _watch_controller(self) -> None:
        while not self._watchdog_stop.wait(0.5):
            with self._lock:
                state = self.recorder.status()["state"]
                if (
                    state in {"recording", "paused"}
                    and time.monotonic() - self._last_controller_heartbeat > 5
                ):
                    self._microphone_active = False
                    self._microphone_level = 0.0
                    self.recorder.controller_lost()
                    self._write_status()


class _RequestHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        try:
            raw = self.rfile.readline(64 * 1024)
            request = json.loads(raw)
            if not isinstance(request, dict):
                raise RecorderServiceError("Invalid recorder request.")
            result = self.server.service.handle(request)
            response = {"ok": True, "result": result}
        except (ValueError, json.JSONDecodeError):
            response = {"ok": False, "error": "Invalid recorder request."}
        except (RecorderServiceError, BrowserCaptureError) as error:
            response = {"ok": False, "error": str(error)}
        except Exception:
            response = {"ok": False, "error": "Recorder operation failed safely."}
        self.wfile.write(json.dumps(response, separators=(",", ":")).encode() + b"\n")


class _ControlServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, path: str, service: RecorderService):
        self.service = service
        super().__init__(path, _RequestHandler)


def _request(command: str, **values: Any) -> dict:
    message = json.dumps({"command": command, **values}).encode() + b"\n"
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.settimeout(15)
    try:
        connection.connect(str(SOCKET_PATH))
        connection.sendall(message)
        response = b""
        while b"\n" not in response:
            part = connection.recv(64 * 1024)
            if not part:
                break
            response += part
    finally:
        connection.close()
    try:
        data = json.loads(response.split(b"\n", 1)[0])
    except (ValueError, json.JSONDecodeError) as error:
        raise RecorderServiceError("The recorder returned an invalid response.") from error
    if not data.get("ok"):
        raise RecorderServiceError(data.get("error", "Recorder command failed."))
    return data["result"]


def _read_status() -> dict | None:
    try:
        return json.loads(STATUS_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError, json.JSONDecodeError):
        return None


def _ensure_service() -> None:
    STATE_DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(STATE_DIRECTORY, 0o700)
    handed_back = False
    try:
        state = _request("status")
    except (OSError, RecorderServiceError):
        state = None
    if state is not None:
        if state.get("service") == "authentication-required":
            # A new record invocation is the human's explicit handback.
            _request("confirm-login")
            handed_back = True
        else:
            return
    else:
        _start_service()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            state = _request("status")
        except (OSError, RecorderServiceError):
            state = _read_status()
        if state and state.get("service") == "ready":
            return
        if state and state.get("service") == "authentication-required" and not handed_back:
            raise RecorderServiceError(
                "Sign-in needs you. Complete the visible browser verification, then run "
                "the record command again. Chrome will remain open; capture is off."
            )
        if state and state.get("service") == "error":
            raise RecorderServiceError(state.get("error", "Recorder startup failed."))
        time.sleep(0.25)
    raise RecorderServiceError("Recorder startup timed out.")


def _start_service() -> None:
    write_json(STATUS_PATH, {"service": "starting"})
    with LOG_PATH.open("a", encoding="utf-8") as log:
        os.chmod(LOG_PATH, 0o600)
        subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "_serve",
            ],
            cwd=PROJECT_ROOT,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
            close_fds=True,
        )


def _ensure_native_app() -> None:
    executable = NATIVE_APP / "Contents" / "MacOS" / "RecordFlow"
    info_path = NATIVE_APP / "Contents" / "Info.plist"
    needs_build = not executable.is_file() or not info_path.is_file()
    if not needs_build:
        try:
            import plistlib

            bundle_info = plistlib.loads(info_path.read_bytes())
            sources = (
                PROJECT_ROOT / "native" / "RecordFlow" / "main.swift",
                PROJECT_ROOT / "scripts" / "build-record-flow.sh",
                PROJECT_ROOT / "native" / "RecordFlow" / "Resources" / "Glossy Ruby Record Glass Icon.png",
                PROJECT_ROOT / "native" / "RecordFlow" / "Resources" / "RecordFlowStopTemplateMaster.png",
                PROJECT_ROOT / "native" / "RecordFlow" / "Resources" / "RecordFlowStopTemplate.png",
                PROJECT_ROOT / "native" / "RecordFlow" / "Resources" / "RecordFlowStopTemplate@2x.png",
            )
            bundled_resources = NATIVE_APP / "Contents" / "Resources"
            required_resources = (
                "RecordFlow.icns",
                "RecordFlowArtwork.png",
                "RecordFlowStopTemplateMaster.png",
                "RecordFlowStopTemplate.png",
                "RecordFlowStopTemplate@2x.png",
            )
            needs_build = (
                bundle_info.get("RecordFlowSocketPath") != str(SOCKET_PATH)
                or any(not (bundled_resources / name).is_file() for name in required_resources)
                or any(source.stat().st_mtime > executable.stat().st_mtime for source in sources)
            )
        except (OSError, ValueError):
            needs_build = True
    if needs_build:
        build = PROJECT_ROOT / "scripts" / "build-record-flow.sh"
        subprocess.run([str(build)], cwd=PROJECT_ROOT, check=True, timeout=120)
    process = subprocess.run(
        ["open", "-a", str(NATIVE_APP), "--args", "--socket", str(SOCKET_PATH)],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    if process.returncode:
        raise RecorderServiceError("macOS could not open Record Flow.")


def _manual_login(driver, service: RecorderService) -> None:
    # Serve only control/status requests while the human owns Chrome. No browser
    # polling, navigation, credentials, or capture occurs during this handoff.
    service._login_confirmed.clear()
    if SOCKET_PATH.exists() and SOCKET_PATH.is_socket():
        SOCKET_PATH.unlink()
    server = _ControlServer(str(SOCKET_PATH), service)
    os.chmod(SOCKET_PATH, 0o600)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    service.set_startup("authentication-required")
    try:
        if not service._login_confirmed.wait(timeout=1800):
            raise RecorderServiceError(
                "Manual EA verification was not completed. No recording was started."
            )
        if service._shutdown.is_set():
            raise RecorderServiceError("Browser session closed. No recording was started.")
        service.set_startup("authenticating")
    finally:
        server.shutdown()
        worker.join(timeout=5)
        server.server_close()
        if SOCKET_PATH.is_socket():
            SOCKET_PATH.unlink()


def _serve() -> int:
    os.umask(0o077)
    STATE_DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        os.fchmod(lock_fd, 0o600)
        service = None
        driver = None
        try:
            driver = login.create_driver()
            driver.set_window_size(1280, 900)
            service = RecorderService(driver)
            service.set_startup("authenticating")
            login.login(
                driver,
                manual_login_handler=lambda: _manual_login(driver, service),
            )
            service.set_startup("ready")
            service.serve()
            return 0
        except Exception as error:
            safe_error = (
                str(error)
                if isinstance(error, (login.LoginError, RecorderServiceError))
                else f"Recorder startup failed ({type(error).__name__})."
            )
            if service is not None:
                service.set_startup("error", safe_error)
            else:
                write_json(STATUS_PATH, {"service": "error", "error": safe_error})
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    pass
            return 1
    finally:
        os.close(lock_fd)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    record = subparsers.add_parser("record", help="Open or reuse the dedicated browser session.")
    record.add_argument(
        "--flow",
        help="Optional recording name to queue; Dock recordings are otherwise named automatically.",
    )
    codegen = subparsers.add_parser(
        "codegen",
        help="Capture a local, sanitized Codegen flow prototype.",
    )
    codegen.add_argument("--flow", required=True, help="Name of the flow to record.")
    codegen.add_argument("--url", required=True, help="Initial page URL.")
    codegen.add_argument(
        "--allow-origin",
        action="append",
        required=True,
        help="Explicitly approve an origin such as http://127.0.0.1:18765.",
    )
    for command in ("status", "pause", "resume", "stop", "close"):
        subparsers.add_parser(command)
    verify = subparsers.add_parser("verify", help="Validate a saved recording directory.")
    verify.add_argument("directory", type=Path)
    verify_codegen = subparsers.add_parser(
        "verify-codegen",
        help="Validate a saved sanitized Codegen flow directory.",
    )
    verify_codegen.add_argument("directory", type=Path)
    subparsers.add_parser("doctor", help="Check local recorder prerequisites.")
    subparsers.add_parser("_desktop-info", help=argparse.SUPPRESS)
    subparsers.add_parser("_serve", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.command == "_serve":
        return _serve()
    if args.command == "_desktop-info":
        print(json.dumps(
            {
                "projectRoot": str(PROJECT_ROOT),
                "stateDirectory": str(STATE_DIRECTORY),
                "socketPath": str(SOCKET_PATH),
                "statusPath": str(STATUS_PATH),
                "logPath": str(LOG_PATH),
            },
            indent=2,
        ))
        return 0
    if args.command == "doctor":
        return _doctor()
    if args.command == "verify":
        try:
            report = verify_recording(args.directory)
        except (ValidationError, OSError, ValueError) as error:
            print(f"Recording validation failed: {error}", file=sys.stderr)
            return 1
        print(json.dumps(report, indent=2))
        return 0
    if args.command == "verify-codegen":
        try:
            report = verify_codegen_flow(args.directory)
        except (ValidationError, OSError, ValueError) as error:
            print(f"Codegen flow validation failed: {error}", file=sys.stderr)
            return 1
        print(json.dumps(report, indent=2))
        return 0
    try:
        if args.command == "record":
            _ensure_service()
            _request("check-session")
            result = _request(
                "set-flow" if args.flow else "clear-flow",
                **({"flow": args.flow} if args.flow else {}),
            )
            _ensure_native_app()
            print(json.dumps(
                {
                    "state": "ready",
                    "flowName": result.get("queuedFlow") or "automatic",
                    "recordingStarted": False,
                    "nextAction": "Right-click Record Flow in the Dock and choose New Recording.",
                },
                indent=2,
            ))
            return 0
        if args.command == "codegen":
            result = capture_codegen_flow(
                args.flow,
                args.url,
                output_root=RECORDING_ROOT,
                state_root=config.STATE_DIRECTORY / "record-flow-codegen",
                approved_origins=tuple(args.allow_origin),
            )
            print(json.dumps(result, indent=2))
            return 0 if result["status"] == "captured" else 1
        result = _request(args.command)
        print(json.dumps(result, indent=2))
        return 0
    except (OSError, RecorderServiceError, CodegenSessionError, ValueError) as error:
        print(f"Record Flow: {error}", file=sys.stderr)
        return 1


def _doctor() -> int:
    checks = {
        "platform": platform.system(),
        "macOS": platform.system() == "Darwin",
        "chrome": Path("/Applications/Google Chrome.app").is_dir(),
        "ffmpeg": shutil_which("ffmpeg"),
        "ffprobe": shutil_which("ffprobe"),
        "nativeAppBuilt": NATIVE_APP.is_dir(),
        "recordingDirectoryIgnored": _git_ignored("recordings/"),
        "microphone": "requested only when you press Start",
        "screenCapturePermission": "not required; capture is limited to the authenticated Chrome viewport",
    }
    ok = bool(checks["macOS"] and checks["chrome"] and checks["ffmpeg"] and checks["ffprobe"])
    print(json.dumps({"ready": ok, "checks": checks}, indent=2))
    return 0 if ok else 1


def shutil_which(command: str) -> str | None:
    from shutil import which

    return which(command)


def _git_ignored(path: str) -> bool:
    result = subprocess.run(
        ["git", "check-ignore", "-q", path],
        cwd=PROJECT_ROOT,
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


if __name__ == "__main__":
    raise SystemExit(main())
