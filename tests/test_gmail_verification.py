import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import gmail_verification
import login


class GmailAdapterTests(unittest.TestCase):
    def setUp(self):
        self.settings = patch.multiple(
            gmail_verification.config, GMAIL_EA_VERIFICATION=True,
            GMAIL_EA_SENDER="security@ea.com",
            GMAIL_EA_RECIPIENT="test@example.com", GMAIL_EA_HELPER="/fake/helper",
        )
        self.settings.start()
        self.addCleanup(self.settings.stop)

    def test_subprocess_receives_only_request_and_returns_code(self):
        result = Mock(returncode=0, stdout='{"code":"123456"}')
        with patch("gmail_verification.subprocess.run", return_value=result) as run:
            self.assertEqual(gmail_verification.get_code(123), "123456")
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["bash", "/fake/helper"])
        self.assertEqual(json.loads(kwargs["input"])["since"], 123)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertNotIn("123456", str(args))

    def test_no_access_when_disabled_or_no_fresh_attempt(self):
        with patch.object(gmail_verification.config, "GMAIL_EA_VERIFICATION", False), patch(
            "gmail_verification.subprocess.run"
        ) as run:
            self.assertIsNone(gmail_verification.get_code(123))
            run.assert_not_called()
        with patch("gmail_verification.subprocess.run") as run:
            self.assertIsNone(gmail_verification.get_code(None))
            run.assert_not_called()

    def test_invalid_result_and_timeout_fall_back(self):
        with patch("gmail_verification.subprocess.run", return_value=Mock(
            returncode=0, stdout='{"code":"bad"}'
        )):
            self.assertIsNone(gmail_verification.get_code(123))
        with patch("gmail_verification.subprocess.run", side_effect=subprocess.TimeoutExpired("x", 1)):
            self.assertIsNone(gmail_verification.get_code(123))

    def test_unknown_manual_form_never_reads_mail(self):
        driver = Mock(current_url="https://accounts.ea.com/login")
        driver.find_elements.return_value = []
        waiter = Mock()
        waiter.until.side_effect = ["manual", True]
        with patch("login.WebDriverWait", return_value=waiter), patch(
            "login.gmail_verification.get_code"
        ) as get_code, patch("login.save_cookies"):
            handler = Mock()
            login._finish_login(driver, handler, 123)
        get_code.assert_not_called()
        handler.assert_called_once()

    def test_recognized_form_submits_once(self):
        driver = Mock(current_url="https://accounts.ea.com/login")
        otp = Mock()
        otp.get_attribute.return_value = "123456"
        button = Mock()
        driver.find_elements.side_effect = lambda by, selector: (
            [otp] if selector.startswith("#otcForm input")
            else [button] if selector == "#otcForm #btnSubmit"
            else []
        )
        waiter = Mock()
        waiter.until.side_effect = ["manual", True]
        with patch("login.WebDriverWait", return_value=waiter), patch(
            "login.gmail_verification.get_code", return_value="123456"
        ), patch("login.save_cookies") as save:
            handler = Mock()
            login._finish_login(driver, handler, 123)
        button.click.assert_called_once()
        save.assert_called_once()
        handler.assert_not_called()
