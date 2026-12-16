"""Test the external launcher without touching real browsers or recorder state."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "scripts" / "record-flow.sh"


class RecordFlowIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="record-flow-integration-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.home = self.base / "home with spaces"
        self.destination = self.home / "Git" / "record-flow"
        self.python = self.destination / ".venv" / "bin" / "python"
        self.cli = self.destination / "src" / "record_flow.py"
        self.python.parent.mkdir(parents=True)
        self.python.symlink_to(sys.executable)
        self.cli.parent.mkdir()
        self.cli.write_text(
            "import json, os, sys\n"
            "print(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd(),\n"
            "                  'executable': sys.executable, 'script': __file__}))\n"
            "if os.environ.get('FAKE_STDERR'):\n"
            "    print(os.environ['FAKE_STDERR'], file=sys.stderr)\n"
            "raise SystemExit(int(os.environ.get('FAKE_EXIT_CODE', '0')))\n",
            encoding="utf-8",
        )
        self.caller = self.base / "unrelated caller"
        self.caller.mkdir()
        self.env = {**os.environ, "HOME": str(self.home)}
        for name in ("FAKE_STDERR", "FAKE_EXIT_CODE", "PYTHONHOME", "PYTHONPATH"):
            self.env.pop(name, None)

    def launch(self, *arguments):
        return subprocess.run(
            [str(LAUNCHER), *arguments],
            cwd=self.caller,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )

    def assert_setup_failure(self, result, message):
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("Record Flow:", result.stderr)
        self.assertIn(message, result.stderr)

    def test_uses_destination_interpreter_script_and_working_directory(self):
        result = self.launch("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        output = json.loads(result.stdout)
        self.assertEqual(Path(output["cwd"]), self.destination.resolve())
        self.assertEqual(Path(output["executable"]), self.python)
        self.assertEqual(Path(output["script"]), self.cli)
        self.assertEqual(output["argv"], ["--help"])

    def test_forwards_arguments_without_splitting_or_shell_evaluation(self):
        arguments = [
            "record", "--flow", "Daily Bronze Upgrade",
            "quotes ' \" and $(touch SHOULD_NOT_EXIST); *", "",
        ]
        result = self.launch(*arguments)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["argv"], arguments)
        self.assertFalse((self.destination / "SHOULD_NOT_EXIST").exists())
        self.assertFalse((self.caller / "SHOULD_NOT_EXIST").exists())

    def test_forwards_absolute_recording_path_with_spaces(self):
        arguments = ["verify", "/local recordings/example flow"]
        result = self.launch(*arguments)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["argv"], arguments)

    def test_preserves_stdout_stderr_and_nonzero_exit_status(self):
        self.env.update(FAKE_EXIT_CODE="37", FAKE_STDERR="fixture failure")
        result = self.launch("status")
        self.assertEqual(result.returncode, 37)
        self.assertEqual(result.stderr, "fixture failure\n")
        self.assertEqual(json.loads(result.stdout)["argv"], ["status"])
        self.assertEqual(len(result.stdout.splitlines()), 1)

    def test_no_arguments_are_forwarded_without_starting_a_default_command(self):
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["argv"], [])

    def test_missing_checkout_fails_without_creating_it(self):
        self.home = self.base / "missing home"
        self.env["HOME"] = str(self.home)
        result = self.launch("record")
        self.assert_setup_failure(result, "Set up ~/Git/record-flow first")
        self.assertFalse(self.home.exists())

    def test_missing_interpreter_gives_install_guidance_without_creating_it(self):
        self.python.unlink()
        result = self.launch("record")
        self.assert_setup_failure(result, "create its virtual environment")
        self.assertFalse(self.python.exists())

    def test_nonexecutable_interpreter_fails_before_running_cli(self):
        self.python.unlink()
        self.python.write_text("not an executable\n", encoding="utf-8")
        self.python.chmod(0o600)
        result = self.launch("record")
        self.assert_setup_failure(result, "executable interpreter missing")

    def test_missing_cli_fails_without_fallback(self):
        self.cli.unlink()
        result = self.launch("record")
        self.assert_setup_failure(result, "no local fallback")
        self.assertFalse(self.cli.exists())

    def test_unset_home_fails_without_using_callers_checkout(self):
        self.env.pop("HOME")
        result = self.launch("record")
        self.assert_setup_failure(result, "HOME must be set")


if __name__ == "__main__":
    unittest.main()
