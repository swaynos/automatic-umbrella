"""Tests for safe normalization of Playwright Codegen output."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from recording.codegen import parse_codegen_python
from recording.codegen_session import CodegenSessionError, capture_codegen_flow, find_playwright_cli
from recording.validation import ValidationError, verify_codegen_flow


_SOURCE = """\
async def main(page):
    await page.goto("http://127.0.0.1:18765/?session=secret#private")
    await page.get_by_role("button", name="Review request", exact=True).click()
    await page.get_by_label("Status").select_option("Done")
    await page.get_by_role("checkbox", name="Notify owner").check()
    await page.get_by_label("Update note").fill("this typed value is private")
    await page.get_by_role("button", name="Save update").click()
    await expect(page.get_by_role("status")).to_have_text("Update saved")
"""


class CodegenNormalizationTests(unittest.TestCase):
    def test_cli_discovery_does_not_use_another_projects_browser_installation(self):
        with patch.dict("os.environ", {}, clear=True), patch(
            "recording.codegen_session.shutil.which", return_value=None
        ), patch("pathlib.Path.is_file", return_value=True) as exists:
            self.assertIsNone(find_playwright_cli())
        exists.assert_not_called()

    def test_preserves_ordered_actions_and_safe_playwright_locators(self):
        flow = parse_codegen_python(_SOURCE, "Quarterly handoff")

        self.assertEqual(flow["captureBackend"], "playwright-codegen")
        self.assertEqual(flow["counts"]["steps"], 7)
        self.assertEqual(
            [step["kind"] for step in flow["steps"]],
            [
                "navigation",
                "action",
                "action",
                "action",
                "action",
                "action",
                "assertion",
            ],
        )
        self.assertEqual(
            flow["steps"][0]["destination"],
            "http://127.0.0.1:18765/",
        )
        self.assertEqual(
            flow["steps"][1]["locator"]["segments"],
            [{
                "strategy": "role",
                "role": "button",
                "name": "Review request",
                "exact": True,
            }],
        )
        self.assertTrue(flow["steps"][2]["selectionOmitted"])
        self.assertEqual(flow["steps"][2]["locator"]["segments"][0]["strategy"], "label")
        self.assertEqual(flow["steps"][3]["action"], "check")
        self.assertTrue(flow["steps"][4]["valueOmitted"])
        self.assertEqual(flow["steps"][6]["assertion"], "to_have_text")
        self.assertTrue(flow["steps"][6]["expectedValueOmitted"])
        serialized = repr(flow)
        self.assertNotIn("secret", serialized)
        self.assertNotIn("private", serialized)
        self.assertNotIn("Done", serialized)
        self.assertEqual(flow["captureGaps"], [])

    def test_generated_assertion_references_its_locator(self):
        source = """\
from playwright.async_api import expect
async def main(page):
    await expect(page.get_by_role("status")).to_be_visible()
"""
        flow = parse_codegen_python(source, "Assertion")
        step = flow["steps"][0]

        self.assertEqual(step["kind"], "assertion")
        self.assertEqual(step["assertion"], "to_be_visible")
        self.assertEqual(step["locator"]["segments"][0]["strategy"], "role")
        self.assertEqual(step["locator"]["segments"][0]["role"], "status")

    def test_redacts_sensitive_locator_and_keeps_frame_context(self):
        source = """\
async def main(page):
    await page.frame_locator("#safe-frame").get_by_role(
        "button", name="person@example.com"
    ).click()
"""
        flow = parse_codegen_python(source, "Frame check")
        step = flow["steps"][0]

        self.assertEqual(step["framePath"], [{"selector": "#safe-frame"}])
        self.assertEqual(step["locatorStatus"], "redacted")
        self.assertTrue(step["locator"]["segments"][0]["nameOmitted"])
        self.assertNotIn("person@example.com", repr(flow))
        self.assertEqual(
            flow["captureGaps"][0]["reason"],
            "locator-content-redacted",
        )

    def test_keeps_safe_keys_but_drops_values_and_unsafe_css(self):
        source = """\
async def main(page):
    await page.goto("http://127.0.0.1:18765/")
    await page.get_by_label("Search").press("Enter")
    await page.locator('input[value="Reviewed and ready."]').fill("private")
"""
        flow = parse_codegen_python(source, "Value privacy")

        self.assertEqual(flow["steps"][1]["key"], "Enter")
        self.assertTrue(flow["steps"][2]["valueOmitted"])
        self.assertEqual(flow["steps"][2]["locatorStatus"], "redacted")
        self.assertNotIn("Reviewed and ready.", repr(flow))
        self.assertNotIn("private", repr(flow))
        self.assertEqual(
            flow["captureGaps"][0]["reason"],
            "locator-content-redacted",
        )

    def test_unknown_page_actions_create_a_capture_gap(self):
        source = """\
async def main(page):
    await page.get_by_role("button", name="Source").drag_to(
        page.get_by_role("button", name="Destination")
    )
"""
        flow = parse_codegen_python(source, "Unknown action")

        self.assertEqual(flow["steps"], [])
        self.assertEqual(
            flow["captureGaps"],
            [{"line": 2, "reason": "unsupported-action"}],
        )

    def test_unsupported_locator_is_reported_as_a_gap(self):
        source = """\
async def main(page):
    await page.get_by_role("button", name="Save").and_(page.get_by_text("Save")).click()
"""
        flow = parse_codegen_python(source, "Unsupported")

        self.assertEqual(flow["steps"], [])
        self.assertEqual(
            flow["captureGaps"],
            [{"line": 2, "reason": "unsupported-locator"}],
        )

    def test_invalid_source_is_rejected_without_execution(self):
        with self.assertRaises(ValueError):
            parse_codegen_python("async def bad(:", "No execution")


class CodegenSessionTests(unittest.TestCase):
    def test_sanitizes_transient_codegen_export_and_validates_saved_flow(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cli = root / "playwright"
            cli.write_text("# fake test CLI\n", encoding="utf-8")
            state_root = root / "state"
            output_root = root / "recordings"
            captured_command = {}

            def fake_run(command, **_kwargs):
                captured_command["argv"] = command
                output = Path(command[command.index("--output") + 1])
                output.write_text(_SOURCE, encoding="utf-8")
                return subprocess.CompletedProcess(command, 0)

            result = capture_codegen_flow(
                "Local recall fixture",
                "http://127.0.0.1:18765/?initial=private",
                output_root=output_root,
                state_root=state_root,
                playwright_cli=cli,
                approved_origins=("http://127.0.0.1:18765",),
                run=fake_run,
            )
            directory = Path(result["outputDirectory"])

            self.assertEqual(result["status"], "captured")
            self.assertTrue(result["validation"]["valid"])
            self.assertEqual(result["validation"]["steps"], 7)
            self.assertEqual(
                captured_command["argv"][-1],
                "http://127.0.0.1:18765/",
            )
            self.assertNotIn(
                "initial=private",
                " ".join(captured_command["argv"]),
            )
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
            self.assertEqual(state_root.stat().st_mode & 0o777, 0o700)
            self.assertEqual(
                (state_root / "playwright-codegen-profile").stat().st_mode & 0o777,
                0o700,
            )
            self.assertEqual(
                verify_codegen_flow(
                    directory,
                    expected_secrets=(
                        "this typed value is private",
                        "Done",
                        "secret",
                    ),
                )["status"],
                "captured",
            )
            self.assertEqual(
                list((state_root / "raw-codegen").iterdir()),
                [],
            )
            self.assertEqual(
                {path.name for path in directory.iterdir()},
                {"manifest.json", "flow.json", "summary.md"},
            )

    def test_requires_an_explicit_matching_origin_before_launch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cli = root / "playwright"
            cli.write_text("# fake test CLI\n", encoding="utf-8")
            run = Mock()

            with self.assertRaises(CodegenSessionError):
                capture_codegen_flow(
                    "Local fixture",
                    "http://127.0.0.1:18765/",
                    output_root=root / "recordings",
                    state_root=root / "state",
                    playwright_cli=cli,
                    approved_origins=("http://localhost:18765",),
                    run=run,
                )

            run.assert_not_called()

    def test_rejects_nonlocal_origins_even_when_explicitly_approved(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cli = root / "playwright"
            cli.write_text("# fake test CLI\n", encoding="utf-8")
            run = Mock()

            with self.assertRaises(CodegenSessionError):
                capture_codegen_flow(
                    "External page",
                    "https://example.test/",
                    output_root=root / "recordings",
                    state_root=root / "state",
                    playwright_cli=cli,
                    approved_origins=("https://example.test",),
                    run=run,
                )

            run.assert_not_called()

    def test_rejects_repository_state_storage_before_launch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cli = root / "playwright"
            cli.write_text("# fake test CLI\n", encoding="utf-8")
            run = Mock()
            repository_state = Path(__file__).resolve().parents[1] / ".codegen-state"

            with self.assertRaises(CodegenSessionError):
                capture_codegen_flow(
                    "Local fixture",
                    "http://127.0.0.1:18765/",
                    output_root=root / "recordings",
                    state_root=repository_state,
                    playwright_cli=cli,
                    approved_origins=("http://127.0.0.1:18765",),
                    run=run,
                )

            run.assert_not_called()
            self.assertFalse(repository_state.exists())

    def test_interruption_preserves_a_private_incomplete_manifest(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cli = root / "playwright"
            cli.write_text("# fake test CLI\n", encoding="utf-8")

            def interrupt(_command, **_kwargs):
                raise KeyboardInterrupt

            with self.assertRaises(KeyboardInterrupt):
                capture_codegen_flow(
                    "Interrupted local flow",
                    "http://127.0.0.1:18765/",
                    output_root=root / "recordings",
                    state_root=root / "state",
                    playwright_cli=cli,
                    approved_origins=("http://127.0.0.1:18765",),
                    run=interrupt,
                )

            directories = list((root / "recordings").iterdir())
            self.assertEqual(len(directories), 1)
            manifest = json.loads(
                (directories[0] / "manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(manifest["status"], "incomplete")
            self.assertEqual(directories[0].stat().st_mode & 0o777, 0o700)
            self.assertEqual(list((root / "state" / "raw-codegen").iterdir()), [])

    def test_validator_rejects_tampered_and_unvalidated_flows(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cli = root / "playwright"
            cli.write_text("# fake test CLI\n", encoding="utf-8")

            def fake_run(command, **_kwargs):
                output = Path(command[command.index("--output") + 1])
                output.write_text(_SOURCE, encoding="utf-8")
                return subprocess.CompletedProcess(command, 0)

            result = capture_codegen_flow(
                "Local fixture",
                "http://127.0.0.1:18765/",
                output_root=root / "recordings",
                state_root=root / "state",
                playwright_cli=cli,
                approved_origins=("http://127.0.0.1:18765",),
                run=fake_run,
            )
            directory = Path(result["outputDirectory"])
            flow_path = directory / "flow.json"
            flow_path.write_text(
                flow_path.read_text(encoding="utf-8").replace(
                    '"valueOmitted": true',
                    '"value": "private typed value"',
                ),
                encoding="utf-8",
            )

            with self.assertRaises(ValidationError):
                verify_codegen_flow(directory)

    def test_navigation_without_a_user_action_is_not_complete(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cli = root / "playwright"
            cli.write_text("# fake test CLI\n", encoding="utf-8")

            def fake_run(command, **_kwargs):
                output = Path(command[command.index("--output") + 1])
                output.write_text(
                    'async def main(page):\n'
                    '    await page.goto("http://127.0.0.1:18765/")\n',
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(command, 0)

            result = capture_codegen_flow(
                "Navigation only",
                "http://127.0.0.1:18765/",
                output_root=root / "recordings",
                state_root=root / "state",
                playwright_cli=cli,
                approved_origins=("http://127.0.0.1:18765",),
                run=fake_run,
            )

            self.assertEqual(result["status"], "incomplete")
            self.assertEqual(result["validation"], None)
            self.assertEqual(result["steps"], 1)


if __name__ == "__main__":
    unittest.main()
