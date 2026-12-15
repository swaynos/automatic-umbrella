"""Disposable local recorder service used only by the macOS UI test."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import socketserver
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.webdriver import WebDriver

from recording.browser import BrowserRecorder


PAGE = b"""<!doctype html>
<meta charset="utf-8">
<title>Disposable Record Flow Fixture</title>
<style>
  body { font: 20px -apple-system, BlinkMacSystemFont, sans-serif; margin: 36px; }
  button { font: inherit; margin: 12px 12px 12px 0; padding: 10px 16px; }
</style>
<h1 id="state">Ready</h1>
<button id="next" onclick="document.querySelector('#state').textContent='Second local state'">
  Change fixture state
</button>
<button id="secret" onclick="window.fixtureProof.privateClicks += 1">
  Private action during pause
</button>
<script>window.fixtureProof = { privateClicks: 0 };</script>
"""


class PageHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(PAGE)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(PAGE)

    def log_message(self, *_args) -> None:
        pass


class Service:
    def __init__(self, driver: WebDriver, root: Path, origin: str):
        self.driver = driver
        self.webdriver_session_id = driver.session_id
        self.browser_window_handle = driver.current_window_handle
        self.browser_alive = True
        self.recorder = BrowserRecorder(
            driver,
            root,
            approved_origins=(origin,),
        )
        self.lock = threading.RLock()
        self.shutdown_event = threading.Event()
        self.last_heartbeat = time.monotonic()
        self.microphone_active = False
        self.microphone_level = 0.0
        self.controller_connected = False
        self.queued_flow: str | None = None
        self.audio_mode = "none"
        self.prepare_count = 0
        self.activate_count = 0
        self.pause_count = 0
        self.resume_count = 0
        self.stop_count = 0
        self.recover_count = 0
        self.cancel_prepare_count = 0
        self.test_simulate_audio_input_loss = False
        self.http_server: ThreadingHTTPServer | None = None
        self.control_server: UnixServer | None = None

    def _query_browser_identity(self) -> dict | None:
        try:
            with self.recorder._driver_lock:
                session_id = self.driver.session_id
                if not session_id:
                    return None
                window_handle = self.driver.current_window_handle
            if session_id != self.webdriver_session_id:
                return None
            return {
                "sessionId": session_id,
                "windowHandle": window_handle,
            }
        except Exception:
            return None

    def live_browser_identity(self) -> dict | None:
        if not self.browser_alive:
            return None
        return self._query_browser_identity()

    def status(self) -> dict:
        result = self.recorder.status()
        state = result.get("state")
        audio_source = result.get("audioSource")
        live_identity = self.live_browser_identity()
        if self.microphone_active:
            audio_status = "capturing"
        elif result.get("audioMode") == "none" and state in {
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
        result.update({
            "service": "ready",
            "queuedFlow": self.queued_flow,
            "prepareCount": self.prepare_count,
            "activateCount": self.activate_count,
            "pauseCount": self.pause_count,
            "resumeCount": self.resume_count,
            "stopCount": self.stop_count,
            "recoverCount": self.recover_count,
            "cancelPrepareCount": self.cancel_prepare_count,
            "appUrl": "disposable local fixture",
            "audio": audio_status,
            "microphoneActive": self.microphone_active,
            "microphoneLevel": self.microphone_level if self.microphone_active else 0,
            "controllerConnected": self.controller_connected,
            "webdriverSessionId": self.webdriver_session_id,
            "browserWindowHandle": self.browser_window_handle,
            "liveWebdriverSessionId": (
                live_identity["sessionId"] if live_identity else None
            ),
            "liveBrowserWindowHandle": (
                live_identity["windowHandle"] if live_identity else None
            ),
            "browserAlive": live_identity is not None,
            "testSimulateAudioInputLoss": self.test_simulate_audio_input_loss,
        })
        return result

    def handle(self, request: dict) -> dict:
        command = request.get("command")
        with self.lock:
            if command == "status":
                return self.status()
            if command == "heartbeat":
                self.last_heartbeat = time.monotonic()
                self.controller_connected = True
                if isinstance(request.get("microphoneActive"), bool):
                    self.microphone_active = request["microphoneActive"]
                level = request.get("microphoneLevel", 0)
                if isinstance(level, (int, float)) and not isinstance(level, bool):
                    self.microphone_level = min(1.0, max(0.0, float(level)))
                if not self.microphone_active:
                    self.microphone_level = 0.0
                return self.status()
            if command == "set-flow":
                self.queued_flow = request.get("flow")
                return self.status()
            if command == "clear-flow":
                self.queued_flow = None
                return self.status()
            if command == "prepare":
                flow = request.get("flow") or self.queued_flow
                if not isinstance(flow, str) or not flow:
                    raise ValueError("A recording name is required.")
                self.prepare_count += 1
                self.test_simulate_audio_input_loss = False
                audio_mode = request.get("audioMode", "none")
                audio_selection = request.get("audioSelection", "none")
                device_uid = request.get("audioDeviceUID")
                device_name = request.get("audioDeviceName")
                audio_device = None
                if device_uid is not None or device_name is not None:
                    audio_device = {"uid": device_uid, "name": device_name}
                result = self.recorder.prepare(
                    flow,
                    audio_mode=audio_mode,
                    audio_selection=audio_selection,
                    audio_device=audio_device,
                )
                self.audio_mode = audio_mode
                self.queued_flow = None
                return result
            if command == "activate":
                self.activate_count += 1
                return self.recorder.activate()
            if command == "pause":
                self.pause_count += 1
                self.microphone_active = False
                self.microphone_level = 0.0
                return self.recorder.pause()
            if command == "resume":
                self.resume_count += 1
                self.microphone_active = self.recorder.status().get("audioMode") == "microphone"
                return self.recorder.resume()
            if command == "cancel-prepare":
                self.cancel_prepare_count += 1
                return self.recorder.cancel_prepared()
            if command == "stop":
                self.stop_count += 1
                self.microphone_active = False
                self.microphone_level = 0.0
                return self.recorder.stop(request.get("audioSegments", []))
            if command == "audio-failed":
                self.stop_count += 1
                self.microphone_active = False
                self.microphone_level = 0.0
                return self.recorder.stop(
                    request.get("audioSegments", []),
                    audio_failure="selected audio input stopped producing samples",
                )
            if command == "test-simulate-audio-input-loss":
                if self.recorder.status().get("state") != "recording":
                    raise ValueError("Audio loss can only be simulated during active capture.")
                self.test_simulate_audio_input_loss = True
                return self.status()
            if command == "recover":
                self.recover_count += 1
                self.microphone_active = False
                self.microphone_level = 0.0
                return self.recorder.recover(request.get("audioSegments", []))
            if command == "controller-lost":
                self.microphone_active = False
                self.microphone_level = 0.0
                self.recorder.controller_lost()
                return self.status()
            if command == "test-browser-loss":
                if not self.browser_alive:
                    raise ValueError("The disposable browser is already closed.")
                with self.recorder._driver_lock:
                    self.driver.quit()
                if self._query_browser_identity() is not None:
                    raise ValueError("The disposable WebDriver session still responds.")
                self.browser_alive = False
                return {
                    "browserClosed": True,
                    "webdriverSessionId": self.webdriver_session_id,
                }
            if command == "test-click":
                element_id = request.get("id")
                if element_id not in {"next", "secret"}:
                    raise ValueError("The fixture action is not allowlisted.")
                self.driver.find_element(By.ID, element_id).click()
                proof = self.driver.execute_script(
                    "return {privateClicks: window.fixtureProof.privateClicks, "
                    "state: document.querySelector('#state').textContent}"
                )
                return {"clicked": element_id, **proof}
            if command == "close":
                self.microphone_active = False
                self.microphone_level = 0.0
                self.shutdown_event.set()
                server = self.http_server
                if server is not None:
                    threading.Thread(target=server.shutdown, daemon=True).start()
                control_server = self.control_server
                if control_server is not None:
                    threading.Thread(
                        target=control_server.shutdown,
                        daemon=True,
                    ).start()
                return {"state": "closing"}
        raise ValueError("Unsupported fixture command.")

    def watch_controller(self) -> None:
        while not self.shutdown_event.wait(0.5):
            with self.lock:
                state = self.recorder.status()["state"]
                if (
                    state in {"recording", "paused"}
                    and time.monotonic() - self.last_heartbeat > 6
                ):
                    self.microphone_active = False
                    self.microphone_level = 0.0
                    self.recorder.controller_lost()


class RequestHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        try:
            request = json.loads(self.rfile.readline(64 * 1024))
            if not isinstance(request, dict):
                raise ValueError("Invalid request.")
            result = self.server.service.handle(request)
            response = {"ok": True, "result": result}
        except Exception as error:
            response = {"ok": False, "error": str(error)}
        self.wfile.write(json.dumps(response, separators=(",", ":")).encode() + b"\n")


class UnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", required=True)
    parser.add_argument("--root", required=True)
    parser.add_argument("--metadata", required=True)
    args = parser.parse_args()

    socket_path = Path(args.socket)
    root = Path(args.root)
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    os.chmod(root, 0o700)
    recordings = root / "recordings"
    recordings.mkdir(mode=0o700)

    http = ThreadingHTTPServer(("127.0.0.1", 0), PageHandler)
    origin = f"http://127.0.0.1:{http.server_port}"
    threading.Thread(target=http.serve_forever, daemon=True).start()

    options = Options()
    options.add_argument("--window-size=1160,820")
    options.add_argument("--disable-background-timer-throttling")
    options.add_argument(f"--user-data-dir={root / 'chrome-profile'}")
    driver: WebDriver | None = None
    webdriver_pid: int | None = None
    service: Service | None = None
    server: UnixServer | None = None
    try:
        driver = WebDriver(options=options)
        webdriver_pid = driver.service.process.pid
        driver.set_window_rect(x=80, y=60, width=1160, height=820)
        driver.get(origin)
        service = Service(driver, recordings, origin)
        server = UnixServer(str(socket_path), RequestHandler)
        server.service = service
        service.control_server = server
        os.chmod(socket_path, 0o600)
        service.http_server = http
        metadata = {
            "fixturePid": os.getpid(),
            "socket": str(socket_path),
            "recordings": str(recordings),
            "webdriverServicePid": webdriver_pid,
            "webdriverSessionId": driver.session_id,
            "browserWindowHandle": driver.current_window_handle,
            "origin": origin,
        }
        metadata_path = Path(args.metadata)
        metadata_path.write_text(json.dumps(metadata, sort_keys=True))
        os.chmod(metadata_path, 0o600)
        threading.Thread(target=service.watch_controller, daemon=True).start()
        server.serve_forever(poll_interval=0.2)
    finally:
        if service is not None:
            service.shutdown_event.set()
            service.recorder.close()
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
        terminate_fixture_processes(root / "chrome-profile", webdriver_pid)
        if server is not None:
            server.server_close()
        http.shutdown()
        http.server_close()
        if socket_path.exists() and socket_path.is_socket():
            socket_path.unlink()
        Path(args.metadata).unlink(missing_ok=True)
    return 0


def fixture_processes(profile: Path, webdriver_pid: int | None) -> list[tuple[int, str]]:
    result = subprocess.run(
        ["/bin/ps", "-axo", "pid=,command="],
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    )
    if result.returncode:
        return []
    marker = f"--user-data-dir={profile}"
    matches = []
    for line in result.stdout.splitlines():
        fields = line.strip().split(None, 1)
        if len(fields) != 2:
            continue
        pid = int(fields[0])
        command = fields[1]
        if marker in command or (
            pid == webdriver_pid and "chromedriver" in command.lower()
        ):
            matches.append((pid, command))
    return matches


def terminate_fixture_processes(profile: Path, webdriver_pid: int | None) -> None:
    matches = fixture_processes(profile, webdriver_pid)
    for pid, _command in matches:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if not fixture_processes(profile, webdriver_pid):
            return
        time.sleep(0.1)
    for pid, _command in fixture_processes(profile, webdriver_pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
