import json
from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import shutil
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time
import unittest
from unittest.mock import Mock, call, patch

from selenium.webdriver.support.ui import Select
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.webdriver import WebDriver

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from recording.artifacts import create_recording
from recording.browser import BrowserCaptureError, BrowserRecorder
from recording.privacy import safe_flow_name, safe_identifier, safe_text, safe_url
from recording.validation import ValidationError, verify_recording
import record_flow
from record_flow import RecorderService


TEST_PASSWORD = "fixture-password-do-not-record-7f03"
TEST_TEXT = "private typed text do not record d14b"


class PrivacyTests(unittest.TestCase):
    def test_recording_audio_metadata_requires_consistent_concrete_selection(self):
        import tempfile

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "recordings"
            with self.assertRaises(ValueError):
                create_recording(
                    "Missing device",
                    root,
                    audio_mode="microphone",
                    audio_selection="system-default",
                )
            directory, manifest = create_recording(
                "Video only",
                root,
                audio_mode="none",
                audio_selection="none",
            )
            self.assertEqual(manifest["audioMode"], "none")
            self.assertIsNone(manifest["audioDevice"])
            self.assertTrue((directory / "segments").is_dir())

    def test_url_query_fragment_and_opaque_path_are_removed(self):
        value = safe_url(
            "https://example.test/account/" + "A" * 45 + "?token=private#section"
        )
        self.assertEqual(value, "https://example.test/account/[redacted]")
        self.assertNotIn("token", value)
        encoded = safe_url("https://example.test/account/me%40example.test")
        self.assertEqual(encoded, "https://example.test/account/[redacted]")
        self.assertEqual(
            safe_url("http://[::1]:18765/?token=private"),
            "http://[::1]:18765/",
        )

    def test_display_text_rejects_secrets_and_personal_data(self):
        for value in (TEST_PASSWORD, "code 123456", "me@example.test"):
            self.assertIsNone(safe_text(value))
        self.assertEqual(safe_text("Upgrade Squad"), "Upgrade Squad")
        self.assertIsNone(safe_identifier("secret-token"))

    def test_flow_names_are_safe_and_bounded(self):
        self.assertEqual(safe_flow_name("  Daily Bronze Upgrade  "), ("Daily Bronze Upgrade", "daily-bronze-upgrade"))
        with self.assertRaises(ValueError):
            safe_flow_name("../")
        with self.assertRaises(ValueError):
            safe_flow_name("x" * 81)
        with self.assertRaises(ValueError):
            safe_flow_name("password=do-not-save")
        with self.assertRaises(ValueError):
            safe_flow_name("https://example.test/path?token=hidden")

    def test_recording_directory_is_private_and_does_not_overwrite(self):
        import tempfile

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "recordings"
            first, _ = create_recording("Test flow", root)
            second, _ = create_recording("Test flow", root)
            self.assertNotEqual(first, second)
            self.assertEqual(root.stat().st_mode & 0o777, 0o700)
            self.assertEqual(first.stat().st_mode & 0o777, 0o700)
            self.assertEqual((first / "manifest.json").stat().st_mode & 0o777, 0o600)

    def test_validator_rejects_incomplete_directory(self):
        import tempfile

        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(ValidationError):
                verify_recording(Path(temporary))


class RecorderServiceTests(unittest.TestCase):
    def test_prepare_persists_resolved_audio_device_metadata(self):
        import tempfile

        with tempfile.TemporaryDirectory() as temporary:
            service = RecorderService(
                Mock(),
                Path(temporary) / "recordings",
                Path(temporary) / "status.json",
            )
            service.set_startup("ready")
            prepared = service.handle({
                "command": "prepare",
                "flow": "Named microphone",
                "audioMode": "microphone",
                "audioSelection": "device",
                "audioDeviceUID": "fixture-uid",
                "audioDeviceName": "Fixture Input",
            })
            self.assertEqual(prepared["audioMode"], "microphone")
            self.assertEqual(prepared["audioSelection"], "device")
            directory = Path(prepared["outputDirectory"])
            manifest = json.loads((directory / "manifest.json").read_text())
            self.assertEqual(
                manifest["audioDevice"],
                {"uid": "fixture-uid", "name": "Fixture Input"},
            )
            service.handle({"command": "cancel-prepare"})

    def test_video_only_resume_does_not_report_microphone_activity(self):
        import tempfile

        with tempfile.TemporaryDirectory() as temporary:
            service = RecorderService(
                Mock(),
                Path(temporary) / "recordings",
                Path(temporary) / "status.json",
            )
            service.set_startup("ready")
            service.handle({
                "command": "prepare",
                "flow": "Video only",
                "audioMode": "none",
                "audioSelection": "none",
            })
            service.recorder.resume = Mock(
                return_value={"state": "recording", "audioMode": "none"}
            )
            response = service.handle({"command": "resume"})
            self.assertFalse(service._microphone_active)
            self.assertEqual(response["audioMode"], "none")
            service.recorder._state = "prepared"
            service.handle({"command": "cancel-prepare"})

    def test_ready_status_does_not_substitute_for_live_ea_access(self):
        import tempfile

        with tempfile.TemporaryDirectory() as temporary:
            driver = Mock()
            service = RecorderService(
                driver, Path(temporary) / "recordings", Path(temporary) / "status.json"
            )
            service.set_startup("ready")
            driver.window_handles = []
            with self.assertRaisesRegex(record_flow.RecorderServiceError, "window is closed"):
                service.handle({"command": "check-session"})
            driver.window_handles = ["ea"]
            with patch("record_flow.login.is_logged_in", return_value=False):
                with self.assertRaisesRegex(record_flow.RecorderServiceError, "not verified"):
                    service.handle({"command": "check-session"})
            with patch("record_flow.login.is_logged_in", return_value=True):
                self.assertEqual(service.handle({"command": "check-session"})["service"], "ready")
            with patch(
                "record_flow.login.is_logged_in",
                side_effect=record_flow.WebDriverException("private driver details"),
            ):
                with self.assertRaisesRegex(record_flow.RecorderServiceError, "unavailable"):
                    service.handle({"command": "check-session"})

    def test_manual_sign_in_requires_explicit_verified_handback(self):
        import tempfile

        with tempfile.TemporaryDirectory() as temporary:
            service = RecorderService(
                Mock(), Path(temporary) / "recordings", Path(temporary) / "status.json"
            )
            service.set_startup("authentication-required")
            with patch("record_flow.login.is_logged_in", return_value=False) as check:
                service.handle({"command": "status"})
                check.assert_not_called()
                with self.assertRaises(record_flow.RecorderServiceError):
                    service.handle({"command": "prepare", "flow": "Must not capture"})
                check.assert_not_called()
                with self.assertRaisesRegex(record_flow.RecorderServiceError, "not verified"):
                    service.handle({"command": "confirm-login"})
                self.assertFalse(service._login_confirmed.is_set())
                check.return_value = True
                service.handle({"command": "confirm-login"})
                self.assertTrue(service._login_confirmed.is_set())
            self.assertFalse((Path(temporary) / "recordings").exists())

    def test_flow_commands_create_private_separate_output_without_login(self):
        import tempfile

        with tempfile.TemporaryDirectory() as temporary:
            service = RecorderService(
                Mock(),
                Path(temporary) / "recordings",
                Path(temporary) / "status.json",
            )
            service.set_startup("ready")
            before_heartbeat = service._last_controller_heartbeat
            active = service.handle({
                "command": "heartbeat",
                "microphoneActive": True,
                "microphoneLevel": 0.27,
            })
            self.assertGreaterEqual(service._last_controller_heartbeat, before_heartbeat)
            self.assertEqual(active["audio"], "capturing")
            self.assertEqual(active["microphoneLevel"], 0.27)
            off = service.handle({
                "command": "heartbeat",
                "microphoneActive": False,
                "microphoneLevel": 0.27,
            })
            self.assertEqual(off["audio"], "not-started")
            self.assertEqual(off["microphoneLevel"], 0)
            queued = service.handle({"command": "set-flow", "flow": "First flow"})
            self.assertEqual(queued["queuedFlow"], "First flow")
            cleared = service.handle({"command": "clear-flow"})
            self.assertIsNone(cleared["queuedFlow"])
            queued = service.handle({"command": "set-flow", "flow": "First flow"})
            self.assertEqual(queued["queuedFlow"], "First flow")
            prepared = service.handle({"command": "prepare"})
            first_dir = Path(prepared["outputDirectory"])
            self.assertEqual(prepared["state"], "prepared")
            self.assertTrue(first_dir.is_dir())
            cancelled = service.handle({"command": "cancel-prepare"})
            self.assertEqual(cancelled["state"], "ready")
            first_manifest = json.loads((first_dir / "manifest.json").read_text())
            self.assertEqual(first_manifest["status"], "cancelled-before-capture")

            service.handle({"command": "set-flow", "flow": "Second flow"})
            second = service.handle({"command": "prepare"})
            self.assertNotEqual(first_dir, Path(second["outputDirectory"]))
            service.handle({"command": "cancel-prepare"})

    def test_controller_loss_command_stops_microphone_and_marks_capture_partial(self):
        import tempfile

        with tempfile.TemporaryDirectory() as temporary:
            service = RecorderService(
                Mock(),
                Path(temporary) / "recordings",
                Path(temporary) / "status.json",
            )
            state = {"value": "recording"}
            recorder = Mock()
            recorder.status.side_effect = lambda: {
                "state": state["value"],
                "audioSource": "not-started",
                "outputDirectory": str(Path(temporary) / "partial"),
            }

            def controller_lost():
                state["value"] = "failed"

            recorder.controller_lost.side_effect = controller_lost
            service.recorder = recorder
            service._microphone_active = True
            service._microphone_level = 0.5
            result = service.handle({"command": "controller-lost"})
            recorder.controller_lost.assert_called_once_with()
            self.assertFalse(service._microphone_active)
            self.assertEqual(service._microphone_level, 0)
            self.assertEqual(result["state"], "failed")


class RecorderLauncherTests(unittest.TestCase):
    @patch("record_flow._ensure_native_app")
    @patch("record_flow._ensure_service")
    @patch("record_flow._request")
    def test_automatic_dock_launch_clears_stale_name_without_starting_capture(
        self, request, _ensure_service, ensure_native
    ):
        request.return_value = {"queuedFlow": None, "state": "ready"}
        output = StringIO()
        with patch("sys.argv", ["record_flow.py", "record"]), redirect_stdout(output):
            result = record_flow.main()
        self.assertEqual(result, 0)
        self.assertEqual(request.call_args_list, [call("check-session"), call("clear-flow")])
        ensure_native.assert_called_once_with()
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["state"], "ready")
        self.assertEqual(payload["flowName"], "automatic")
        self.assertFalse(payload["recordingStarted"])

    @patch("record_flow._ensure_native_app")
    @patch("record_flow._ensure_service")
    @patch("record_flow._request")
    def test_explicit_cli_name_is_queued_for_dock_start(
        self, request, _ensure_service, ensure_native
    ):
        request.return_value = {"queuedFlow": "Named flow", "state": "ready"}
        output = StringIO()
        with patch(
            "sys.argv",
            ["record_flow.py", "record", "--flow", "Named flow"],
        ), redirect_stdout(output):
            result = record_flow.main()
        self.assertEqual(result, 0)
        self.assertEqual(
            request.call_args_list,
            [call("check-session"), call("set-flow", flow="Named flow")],
        )
        ensure_native.assert_called_once_with()
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["flowName"], "Named flow")
        self.assertFalse(payload["recordingStarted"])


class AudioPathTests(unittest.TestCase):
    def test_native_audio_basename_resolves_inside_segments(self):
        import tempfile

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            segments = root / "segments"
            segments.mkdir()
            audio = segments / "audio-000.wav"
            audio.write_bytes(b"local fixture")
            recorder = BrowserRecorder(None, root)
            recorder._current_directory = root
            self.assertEqual(recorder._resolve_audio_segment(audio.name), audio.resolve())
            with self.assertRaises(BrowserCaptureError):
                recorder._resolve_audio_segment("../audio-000.wav")


_FIXTURE = f"""<!doctype html>
<meta charset="utf-8"><title>Record Flow Test Fixture</title>
<style>
body {{ font: 20px sans-serif; margin: 30px; }}
.spacer {{ height: 1600px; }}
dialog {{ padding: 24px; }}
</style>
<h1>Recording fixture</h1>
<button id="advance" onclick="location.href='/next?token={TEST_PASSWORD}#private-fragment'">Go to next page</button>
<button id="paused-only" onclick="location.href='/paused?private={TEST_TEXT}'">Paused-only action</button>
<button id="dialog-button" onclick="document.querySelector('dialog').showModal()">Open safe dialog</button>
<dialog aria-modal="true"><p>Safe dialog content</p><button id="dialog-close" aria-label="Close dialog" onclick="this.closest('dialog').close()">Close dialog</button></dialog>
<label><input id="toggle" type="checkbox"> Enable test option</label>
<label>Choose
<select id="choice"><option>First safe choice</option><option>Second safe choice</option></select>
</label>
<input id="note" type="text" aria-label="Private note">
<input id="password-test" type="password" aria-label="Password">
<div class="spacer"></div>
<span id="bottom">Bottom of fixture</span>
"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = _FIXTURE.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


class BrowserCaptureEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            raise unittest.SkipTest("FFmpeg and FFprobe are required.")
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/start?fixture=private#hidden"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.server_thread.join(timeout=2)

    def setUp(self):
        import tempfile

        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "recordings"
        options = Options()
        options.add_argument("--headless=new")
        options.add_argument("--window-size=1100,760")
        options.add_argument("--disable-background-timer-throttling")
        options.add_argument(f"--user-data-dir={Path(self.temporary.name) / 'chrome-profile'}")
        self.driver = WebDriver(options=options)
        self.driver.get(self.url)
        self.recorder = BrowserRecorder(
            self.driver,
            self.root,
            approved_origins=(f"http://127.0.0.1:{self.server.server_port}",),
        )

    def tearDown(self):
        self.recorder.close()
        if self.driver is not None:
            self.driver.quit()
        self.temporary.cleanup()

    def test_two_flows_with_pause_privacy_video_and_structure(self):
        first = self.recorder.start("Flow One: navigate and inspect")
        first_dir = Path(first["outputDirectory"])
        self._wait_for(lambda: self.recorder.status()["videoFrames"] >= 3)

        self._browser_action(lambda: self.driver.find_element("id", "dialog-button").click())
        self._wait_for(lambda: any(
            "dialog-visible" in line
            for line in (first_dir / "actions.jsonl").read_text().splitlines()
        ))
        self._browser_action(lambda: self.driver.find_element("css selector", "dialog button").click())
        self._wait_for(lambda: any(
            '"id":"dialog-close"' in line
            for line in (first_dir / "actions.jsonl").read_text().splitlines()
        ))

        self.recorder.pause()
        self._browser_action(lambda: self.driver.find_element("id", "paused-only").click())
        self._browser_action(lambda: self.driver.find_element("id", "note").send_keys(TEST_TEXT))
        # Cross the one-second gap threshold to prove an intentional pause is
        # excluded from capture-gap accounting.
        time.sleep(1.2)
        resumed = self.recorder.resume()
        self.assertEqual(resumed["segmentIndex"], 1)

        self._browser_action(lambda: self.driver.find_element("id", "toggle").click())
        self._browser_action(
            lambda: Select(self.driver.find_element("id", "choice")).select_by_index(1)
        )
        self._browser_action(
            lambda: self.driver.find_element("id", "password-test").send_keys(TEST_PASSWORD)
        )
        self._browser_action(lambda: self.driver.find_element("id", "advance").click())
        self._wait_for(lambda: self._browser_action(
            lambda: self.driver.current_url
        ).endswith("/next?token=" + TEST_PASSWORD + "#private-fragment"))
        time.sleep(0.8)
        first_result = self.recorder.stop()
        self.assertEqual(first_result["state"], "complete")
        first_report = verify_recording(
            first_dir, expected_secrets=(TEST_PASSWORD, TEST_TEXT)
        )

        second = self.recorder.start("Flow Two")
        second_dir = Path(second["outputDirectory"])
        self._wait_for(lambda: self.recorder.status()["videoFrames"] >= 3)
        self._browser_action(lambda: self.driver.find_element("id", "dialog-button").click())
        time.sleep(0.4)
        self.recorder.stop()
        second_report = verify_recording(second_dir)

        first_events = [
            json.loads(line) for line in (first_dir / "actions.jsonl").read_text().splitlines()
        ]
        first_types = [event["type"] for event in first_events]
        self.assertIn("click", first_types)
        self.assertIn("control-change", first_types)
        self.assertIn("dialog-visible", first_types)
        self.assertIn("navigation", first_types)
        self.assertNotIn("form-submit", first_types)
        self.assertNotIn("type", first_types)
        self.assertNotIn(TEST_PASSWORD, json.dumps(first_events))
        self.assertNotIn(TEST_TEXT, json.dumps(first_events))
        self.assertNotIn("token=", json.dumps(first_events))
        self.assertNotIn("private-fragment", json.dumps(first_events))
        self.assertNotIn("Paused-only action", [event.get("label") for event in first_events])
        self.assertNotIn("paused-only", [event.get("id") for event in first_events])
        self.assertNotIn("note", [event.get("id") for event in first_events])
        open_dialog_index = next(
            index for index, event in enumerate(first_events)
            if event["type"] == "click" and event.get("id") == "dialog-button"
        )
        dialog_index = first_types.index("dialog-visible")
        toggle_index = next(
            index for index, event in enumerate(first_events)
            if event["type"] == "control-change" and event.get("id") == "toggle"
        )
        toggle_click_index = next(
            index for index, event in enumerate(first_events)
            if event["type"] == "click" and event.get("id") == "toggle"
        )
        choice_matches = [
            index for index, event in enumerate(first_events)
            if event["type"] == "control-change" and event.get("id") == "choice"
        ]
        self.assertTrue(
            choice_matches,
            "Expected select change; observed controls: "
            + repr([
                event.get("id") for event in first_events
                if event["type"] == "control-change"
            ]),
        )
        choice_index = choice_matches[0]
        self.assertEqual(first_events[choice_index].get("selectedIndex"), 1)
        final_navigation_index = next(
            index for index, event in reversed(list(enumerate(first_events)))
            if event["type"] == "navigation" and event.get("url", "").endswith("/next")
        )
        close_matches = [
            index for index, event in enumerate(first_events)
            if event["type"] == "click" and event.get("id") == "dialog-close"
        ]
        self.assertTrue(
            close_matches,
            "Expected the dialog close click; observed: "
            + repr([
                (
                    event["type"], event.get("tag"), event.get("id"),
                    event.get("label"), event.get("pageTimeMs"), event.get("bounds")
                )
                for event in first_events
                if event["type"] in {"click", "control-change"}
            ]),
        )
        close_dialog_index = close_matches[0]
        advance_click_index = next(
            index for index, event in enumerate(first_events)
            if event["type"] == "click" and event.get("id") == "advance"
        )
        choice_click_index = next(
            index for index, event in enumerate(first_events)
            if event["type"] == "click" and event.get("id") == "choice"
        )
        ordered_actions = [
            open_dialog_index,
            dialog_index,
            close_dialog_index,
            toggle_click_index,
            toggle_index,
            advance_click_index,
            final_navigation_index,
        ]
        self.assertEqual(ordered_actions, sorted(ordered_actions))
        self.assertLess(toggle_index, min(choice_click_index, choice_index))
        self.assertLess(max(choice_click_index, choice_index), advance_click_index)
        for pause in json.loads((first_dir / "manifest.json").read_text())["pauses"]:
            start = pause["startMonotonicNs"]
            end = pause["endMonotonicNs"]
            self.assertFalse(any(
                start <= event["observedMonotonicNs"] <= end
                and event["type"] not in {"capture-paused", "capture-resumed"}
                for event in first_events
            ))
        structured = "\n".join(
            path.read_text()
            for path in [*first_dir.glob("snapshots/*.json"), first_dir / "actions.jsonl"]
        )
        self.assertNotIn(TEST_PASSWORD, structured)
        self.assertNotIn(TEST_TEXT, structured)
        self.assertEqual(first_report["videoWidth"], 1100)
        self.assertGreater(first_report["videoHeight"], 500)
        self.assertEqual(first_report["videoHeight"] % 2, 0)
        self.assertGreaterEqual(first_report["videoDurationSeconds"], 0.3)
        self.assertGreaterEqual(first_report["snapshots"], 2)
        self.assertEqual(first_report["pauseCount"], 1)
        self.assertEqual(first_report["captureGaps"], 0)
        self.assertGreater(first_report["videoFrames"], 10)
        self.assertNotEqual(first_report["recordingId"], second_report["recordingId"])
        self.assertNotEqual(first_dir, second_dir)
        self.assertTrue((first_dir / "browser.mp4").is_file())
        self.assertTrue((second_dir / "browser.mp4").is_file())
        self.assertEqual(first_report["audioSource"], "none")
        self.assertEqual(first_report["audioMode"], "none")
        self.assertEqual(first_report["audioSelection"], "none")
        self.assertFalse((first_dir / "commentary.wav").exists())
        self.assertEqual(json.loads((first_dir / "manifest.json").read_text())["audioDevice"], None)

        legacy_dir = self.root / "legacy-video-only"
        shutil.copytree(first_dir, legacy_dir)
        legacy_manifest_path = legacy_dir / "manifest.json"
        legacy_manifest = json.loads(legacy_manifest_path.read_text())
        legacy_manifest.pop("audioMode")
        legacy_manifest.pop("audioSelection")
        legacy_manifest.pop("audioDevice")
        legacy_manifest["audioSource"] = "not-implemented"
        legacy_manifest_path.write_text(json.dumps(legacy_manifest, indent=2) + "\n")
        os.chmod(legacy_manifest_path, 0o600)
        self.assertTrue(verify_recording(legacy_dir)["valid"])

        audio_required_dir = self.root / "audio-required"
        shutil.copytree(first_dir, audio_required_dir)
        audio_required_path = audio_required_dir / "manifest.json"
        audio_required = json.loads(audio_required_path.read_text())
        audio_required["audioMode"] = "microphone"
        audio_required["audioSelection"] = "system-default"
        audio_required["audioDevice"] = {"uid": "fixture-device", "name": "Fixture microphone"}
        audio_required["audioSource"] = "not-implemented"
        audio_required_path.write_text(json.dumps(audio_required, indent=2) + "\n")
        os.chmod(audio_required_path, 0o600)
        with self.assertRaisesRegex(
            ValidationError,
            "audio-enabled recording cannot pass without microphone audio",
        ):
            verify_recording(audio_required_dir)

    def test_audio_enabled_recording_without_audio_never_finalizes_video_only(self):
        started = self.recorder.start(
            "Missing microphone test",
            audio_mode="microphone",
            audio_selection="system-default",
            audio_device={"uid": "fixture-device", "name": "Fixture microphone"},
        )
        directory = Path(started["outputDirectory"])
        self._wait_for(lambda: self.recorder.status()["videoFrames"] >= 3)
        with self.assertRaisesRegex(
            BrowserCaptureError,
            "Microphone audio is missing from an audio-enabled recording",
        ):
            self.recorder.stop([])
        status = self.recorder.status()
        self.assertEqual(status["state"], "failed")
        manifest = json.loads((directory / "manifest.json").read_text())
        self.assertEqual(manifest["status"], "incomplete")
        self.assertEqual(manifest["audioMode"], "microphone")
        self.assertEqual(manifest["audioSource"], "missing")

    def test_audio_input_loss_preserves_video_as_partial_not_complete(self):
        started = self.recorder.start(
            "Audio input loss",
            audio_mode="microphone",
            audio_selection="device",
            audio_device={"uid": "fixture-device", "name": "Fixture microphone"},
        )
        directory = Path(started["outputDirectory"])
        self._wait_for(lambda: self.recorder.status()["videoFrames"] >= 3)
        partial = self.recorder.stop(
            [],
            audio_failure="selected audio input stopped producing samples",
        )
        manifest = json.loads((directory / "manifest.json").read_text())
        self.assertEqual(partial["state"], "recovered")
        self.assertEqual(manifest["status"], "incomplete")
        self.assertEqual(manifest["audioSource"], "microphone-partial")
        self.assertTrue((directory / "browser.mp4").is_file())
        self.assertFalse((directory / "commentary.wav").exists())

    def test_invalid_transition_does_not_create_or_overwrite_flow(self):
        with self.assertRaises(BrowserCaptureError):
            self.recorder.pause()
        result = self.recorder.start("Valid flow")
        with self.assertRaises(BrowserCaptureError):
            self.recorder.start("Duplicate flow")
        self._wait_for(lambda: self.recorder.status()["videoFrames"] >= 2)
        self.recorder.stop()
        self.assertTrue(Path(result["outputDirectory"], "browser.mp4").is_file())

    def test_authentication_loss_stops_and_preserves_partial_manifest(self):
        self.recorder.authenticated_check = lambda _driver: False
        with self.assertRaises(BrowserCaptureError):
            self.recorder.start("Auth loss")
        status = self.recorder.status()
        self.assertEqual(status["state"], "failed")
        manifest = json.loads((Path(status["outputDirectory"]) / "manifest.json").read_text())
        self.assertEqual(manifest["status"], "incomplete")
        self.assertIn("authentication is no longer visible", manifest["error"])

    def test_controller_loss_stops_and_preserves_partial_manifest(self):
        started = self.recorder.start("Controller loss")
        directory = Path(started["outputDirectory"])
        self._wait_for(lambda: self.recorder.status()["videoFrames"] >= 3)
        self.recorder.controller_lost()
        self.assertEqual(self.recorder.status()["state"], "failed")
        manifest = json.loads((directory / "manifest.json").read_text())
        self.assertEqual(manifest["status"], "incomplete")
        self.assertEqual(manifest["error"], "Recording controller was lost.")
        self.assertTrue((directory / "segments" / "browser-000.mp4").is_file())
        recovered = self.recorder.recover([])
        self.assertEqual(recovered["state"], "recovered")
        self.assertEqual(
            json.loads((directory / "manifest.json").read_text())["status"],
            "incomplete",
        )
        next_flow = self.recorder.start("After controller recovery")
        self.assertNotEqual(next_flow["outputDirectory"], started["outputDirectory"])
        self._wait_for(lambda: self.recorder.status()["videoFrames"] >= 3)
        saved = self.recorder.stop()
        self.assertEqual(saved["state"], "complete")
        self.assertEqual(saved["outputDirectory"], next_flow["outputDirectory"])

    def test_stop_while_paused_discards_events_across_next_flow(self):
        first = self.recorder.start("Paused flow")
        first_dir = Path(first["outputDirectory"])
        self._wait_for(lambda: self.recorder.status()["videoFrames"] >= 3)
        self.recorder.pause()
        self._browser_action(lambda: self.driver.find_element("id", "paused-only").click())
        self._wait_for(lambda: self._browser_action(
            lambda: self.driver.current_url
        ).split("?", 1)[0].endswith("/paused"))
        self.recorder.stop()

        second = self.recorder.start("After paused flow")
        second_dir = Path(second["outputDirectory"])
        self._wait_for(lambda: self.recorder.status()["videoFrames"] >= 3)
        self.recorder.stop()
        first_actions = (first_dir / "actions.jsonl").read_text()
        second_actions = (second_dir / "actions.jsonl").read_text()
        self.assertNotIn("Paused-only action", first_actions)
        self.assertNotIn("Paused-only action", second_actions)
        self.assertNotIn("paused-only", first_actions)
        self.assertNotIn("paused-only", second_actions)

    def test_browser_closure_keeps_recoverable_partial_files(self):
        started = self.recorder.start(
            "Browser closes",
            audio_mode="microphone",
            audio_selection="system-default",
            audio_device={"uid": "fixture-device", "name": "Fixture microphone"},
        )
        directory = Path(started["outputDirectory"])
        self._wait_for(lambda: self.recorder.status()["videoFrames"] >= 3)
        self.driver.quit()
        self.driver = None
        self._wait_for(lambda: self.recorder.status()["state"] == "failed")
        partial_video = directory / "segments" / "browser-000.mp4"
        self.assertTrue(partial_video.is_file())
        audio = directory / "segments" / "audio-000.wav"
        audio.write_bytes(b"recoverable test segment")
        recovered = self.recorder.recover(
            [{
                "file": audio.name,
                "firstSampleMonotonicNs": 513_287_315_842_791,
                "stoppedMonotonicNs": 513_296_105_117_208,
                "sampleRate": 48_000,
                "channels": 1,
                "frames": 48,
            }]
        )
        self.assertEqual(recovered["state"], "recovered")
        manifest = json.loads((directory / "manifest.json").read_text())
        self.assertEqual(manifest["status"], "incomplete")
        self.assertEqual(manifest["recovery"]["status"], "partial")
        self.assertEqual(
            manifest["audioSegments"][0]["firstSampleMonotonicNs"],
            513_287_315_842_791,
        )
        video_segment = manifest["segments"][0]
        self.assertEqual(video_segment["file"], "segments/browser-000.mp4")
        self.assertNotIn("path", video_segment)
        self.assertNotIn(str(directory), json.dumps(manifest))
        self.assertIn("segments/audio-000.wav", manifest["artifacts"])
        self.assertIn("segments/browser-000.mp4", manifest["artifacts"])

    def test_audio_video_start_alignment_target(self):
        self.recorder._manifest = {
            "segments": [
                {"startedMonotonicNs": 1_000_000_000},
                {"startedMonotonicNs": 2_000_000_000},
            ]
        }
        aligned = self.recorder._synchronization([
            {"firstSampleMonotonicNs": 1_080_000_000},
            {"firstSampleMonotonicNs": 1_920_000_000},
        ])
        outside = self.recorder._synchronization([
            {"firstSampleMonotonicNs": 1_101_000_000},
            {"firstSampleMonotonicNs": 2_000_000_000},
        ])
        self.assertTrue(aligned["withinTarget"])
        self.assertEqual(aligned["maxAbsoluteOffsetMs"], 80)
        self.assertFalse(outside["withinTarget"])

    def _wait_for(self, predicate, timeout=8):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail("Timed out waiting for the browser capture fixture.")

    def _browser_action(self, operation):
        # Serialize fixture WebDriver calls with the recorder's Selenium client.
        with self.recorder._driver_lock:
            return operation()


if __name__ == "__main__":
    unittest.main()
