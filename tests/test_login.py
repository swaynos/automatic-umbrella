import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import config
import login


def cookie(**overrides):
    return {
        "name": "test-session", "value": "test-value", "domain": ".ea.com",
        "path": "/", "secure": True, "httpOnly": True, **overrides,
    }


class CookieTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "state" / "cookies.json"
        self.driver = Mock()
        self.driver.current_url = config.APP_URL
        self.driver.find_elements.return_value = [Mock()]
        self.driver.find_elements.side_effect = (
            lambda by, selector: self.driver.find_elements.return_value
            if selector == login.LOGGED_IN_SELECTOR else []
        )
        self.driver.execute_cdp_cmd.return_value = {"cookies": [cookie()]}

    def write(self, state):
        self.path.parent.mkdir(exist_ok=True)
        self.path.write_text(json.dumps(state), encoding="utf-8")

    def test_save_is_scoped_atomic_and_private(self):
        self.driver.execute_cdp_cmd.return_value = {
            "cookies": [cookie(), cookie(domain="unrelated.example")]
        }
        login.save_cookies(self.driver, self.path)
        state = json.loads(self.path.read_text())
        self.assertEqual(state["origin"], config.APP_ORIGIN)
        self.assertEqual(state["cookies"], [cookie()])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(list(self.path.parent.glob(".cookies-*")), [])
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)

    def test_unverified_login_does_not_overwrite_good_state(self):
        self.write([cookie()])
        before = self.path.read_bytes()
        self.driver.find_elements.return_value = []
        with self.assertRaises(login.LoginError):
            login.save_cookies(self.driver, self.path)
        self.assertEqual(self.path.read_bytes(), before)

    def test_wrong_page_is_not_authenticated(self):
        self.driver.current_url = "https://accounts.ea.com/"
        self.assertFalse(login.is_logged_in(self.driver))

    def test_hidden_navigation_is_not_authenticated(self):
        self.driver.find_elements.return_value[0].is_displayed.return_value = False
        self.assertFalse(login.is_logged_in(self.driver))

    def test_app_navigation_beneath_login_challenge_is_not_authenticated(self):
        for challenge in (login.EMAIL_SELECTOR, login.PASSWORD_SELECTOR, login.MANUAL_SELECTOR):
            with self.subTest(challenge=challenge):
                self.driver.find_elements.side_effect = (
                    lambda by, selector: [Mock()]
                    if selector in (login.LOGGED_IN_SELECTOR, challenge) else []
                )
                self.assertFalse(login.is_logged_in(self.driver))

    def test_repository_cookie_storage_is_rejected(self):
        with self.assertRaises(login.LoginError):
            login.save_cookies(self.driver, config.PROJECT_ROOT / "cookies.json")

    def test_round_trip(self):
        login.save_cookies(self.driver, self.path)
        self.driver.execute_cdp_cmd.return_value = {"success": True}
        self.assertEqual(login.load_cookies(self.driver, self.path), 1)
        self.driver.execute_cdp_cmd.assert_called_with("Network.setCookie", cookie())

    def test_missing_file_is_fresh_login(self):
        self.assertEqual(login.load_cookies(self.driver, self.path), 0)

    def test_bad_json_is_fresh_login(self):
        self.path.parent.mkdir()
        self.path.write_text("{not json")
        self.assertEqual(login.load_cookies(self.driver, self.path), 0)

    def test_wrong_origin_is_not_restored(self):
        self.write({"version": 1, "origin": "https://other.example", "cookies": [cookie()]})
        self.assertEqual(login.load_cookies(self.driver, self.path), 0)
        self.driver.execute_cdp_cmd.assert_not_called()

    def test_unknown_version_is_not_restored(self):
        self.write({"version": 2, "origin": config.APP_ORIGIN, "cookies": [cookie()]})
        self.assertEqual(login.load_cookies(self.driver, self.path), 0)

    def test_legacy_cookies_keep_their_domains(self):
        original = cookie(domain="accounts.ea.com", expiry=time.time() + 3600)
        self.write([original])
        self.driver.execute_cdp_cmd.return_value = {"success": True}
        self.assertEqual(login.load_cookies(self.driver, self.path), 1)
        restored = self.driver.execute_cdp_cmd.call_args.args[1]
        self.assertEqual(restored["domain"], "accounts.ea.com")
        self.assertEqual(restored["expires"], original["expiry"])
        self.assertNotIn("expiry", restored)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_invalid_expired_and_unapproved_cookies_are_skipped(self):
        self.write([
            None, "invalid", {}, cookie(domain="evil.example"),
            cookie(domain=".com"), cookie(domain="evilea.com"),
            cookie(expires=time.time() - 1), cookie(expires="invalid"),
            cookie(expires=float("nan")), cookie(path=False), cookie(secure="true"),
            cookie(name=None), cookie(value=None),
        ])
        self.assertEqual(login.load_cookies(self.driver, self.path), 0)
        self.driver.execute_cdp_cmd.assert_not_called()

    def test_session_cookie_expiry_is_omitted(self):
        normalized = login._normalize_cookie(cookie(expires=-1))
        self.assertNotIn("expires", normalized)

    def test_partitioned_cookie_scope_is_never_removed(self):
        self.assertIsNone(
            login._normalize_cookie(cookie(partitionKey={"topLevelSite": "https://ea.com"}))
        )

    def test_rejected_cookie_is_not_counted(self):
        self.write([cookie()])
        self.driver.execute_cdp_cmd.return_value = {"success": False}
        self.assertEqual(login.load_cookies(self.driver, self.path), 0)

    def test_invalid_argument_does_not_abort_restore(self):
        self.write([cookie(), cookie(name="second")])
        self.driver.execute_cdp_cmd.side_effect = [
            login.InvalidArgumentException("test"), {"success": True}
        ]
        self.assertEqual(login.load_cookies(self.driver, self.path), 1)

    def test_failed_atomic_write_keeps_previous_state(self):
        self.write([cookie()])
        before = self.path.read_bytes()
        with patch("login.os.replace", side_effect=OSError("test")):
            with self.assertRaises(OSError):
                login.save_cookies(self.driver, self.path)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.glob(".cookies-*")), [])


class LoginTests(unittest.TestCase):
    def test_unknown_interactive_page_hands_off_without_silent_sso_or_submission(self):
        driver = Mock()
        driver.window_handles = ["app"]
        driver.find_elements.return_value = [Mock()]
        human = Mock()
        with patch("login.load_cookies", return_value=1), patch(
            "login.WebDriverWait"
        ), patch("login.is_logged_in", side_effect=[False, False, False, True]), patch(
            "login._resume_saved_sso"
        ) as sso, patch("login.save_cookies") as save, patch(
            "login._fill"
        ) as fill, patch("login._submit") as submit, patch(
            "login._visible",
            side_effect=lambda browser, selector: Mock() if selector == login.LAUNCH_SELECTOR else None,
        ):
            self.assertEqual(login.login(driver, manual_login_handler=human), "manual")
        human.assert_called_once_with()
        sso.assert_not_called()
        driver.get.assert_called_once_with(config.APP_URL)
        fill.assert_not_called()
        submit.assert_not_called()
        save.assert_called_once_with(driver)

    def test_failed_manual_handoff_does_not_save_session(self):
        driver = Mock()
        driver.window_handles = ["app"]
        driver.find_elements.return_value = [Mock()]
        with patch("login.load_cookies", return_value=1), patch(
            "login.WebDriverWait"
        ), patch("login.is_logged_in", return_value=False), patch(
            "login._visible",
            side_effect=lambda browser, selector: Mock() if selector == login.LAUNCH_SELECTOR else None,
        ), patch("login.save_cookies") as save, patch("login._submit") as submit:
            with self.assertRaisesRegex(login.LoginError, "Manual sign-in was not verified"):
                login.login(driver, manual_login_handler=Mock())
        save.assert_not_called()
        submit.assert_not_called()

    def test_verify_mode_never_enters_credentials(self):
        driver = Mock()
        driver.window_handles = ["app"]
        driver.find_elements.return_value = [Mock()]
        with patch("login.load_cookies", return_value=0), patch(
            "login._fill"
        ) as fill, patch("login.is_logged_in", return_value=False), patch(
            "login.WebDriverWait"
        ):
            with self.assertRaises(login.LoginError):
                login.login(driver, allow_credentials=False)
        fill.assert_not_called()

    def test_credentials_are_never_submitted_to_another_origin(self):
        driver = Mock(current_url="https://evil.example/")
        with self.assertRaises(login.LoginError):
            login._submit(driver)
        driver.find_elements.assert_not_called()

    def test_fill_checks_the_entered_value(self):
        element = Mock()
        element.get_attribute.return_value = "wrong"
        with self.assertRaises(login.LoginError):
            login._fill(element, "test-value")

    def test_manual_handoff_precedes_verification_and_save(self):
        events = []
        driver = Mock()
        waiter = Mock()
        waiter.until.side_effect = lambda condition: events.append("wait") or "manual"
        with patch("login.WebDriverWait", return_value=waiter), patch(
            "login.save_cookies", side_effect=lambda browser: events.append("save")
        ):
            login._finish_login(driver, lambda: events.append("human"))
        self.assertEqual(events, ["wait", "human", "wait", "save"])

    def test_failed_login_does_not_save(self):
        waiter = Mock()
        waiter.until.side_effect = login.TimeoutException()
        with patch("login.WebDriverWait", return_value=waiter), patch(
            "login.save_cookies"
        ) as save:
            with self.assertRaises(login.LoginError):
                login._finish_login(Mock(), Mock())
        save.assert_not_called()

    def test_restored_login_does_not_submit_credentials(self):
        driver = Mock()
        with patch("login.load_cookies", return_value=1), patch(
            "login.WebDriverWait"
        ), patch("login.is_logged_in", return_value=True), patch(
            "login.save_cookies"
        ) as save, patch("login._submit") as submit:
            self.assertEqual(login.login(driver), "cookies")
        driver.refresh.assert_called_once()
        save.assert_called_once_with(driver)
        submit.assert_not_called()


class FlowTests(unittest.TestCase):
    """Exercise real waits and form transitions without a network or credentials."""

    def setUp(self):
        self.stage = "launch"
        self.actions = []
        self.driver = Mock()
        self.driver.window_handles = ["app"]
        self.driver.current_url = config.APP_URL
        self.driver.find_elements.side_effect = self.elements
        self.save = self.enter_patch(patch("login.save_cookies"))
        self.enter_patch(patch("login.load_cookies", return_value=0))
        self.enter_patch(patch.object(config, "EMAIL", "test@example.invalid"))
        self.enter_patch(patch.object(config, "PASSWORD", "test-only"))
        self.enter_patch(patch.object(config, "LONGER_WAIT_DURATION", 0.01))
        self.email = self.field()
        self.password = self.field()
        self.same_page = False
        self.sso = False
        self.manual = False
        self.fail = False
        self.password_only = False

    def enter_patch(self, context):
        result = context.start()
        self.addCleanup(context.stop)
        return result

    def field(self):
        element = Mock()
        value = [""]
        element.clear.side_effect = lambda: value.__setitem__(0, "")
        element.send_keys.side_effect = lambda text: value.__setitem__(0, text)
        element.get_attribute.side_effect = lambda name: value[0]
        return element

    def button(self, action):
        element = Mock()
        element.click.side_effect = action
        return element

    def launch(self):
        self.actions.append("launch")
        self.stage = "app" if self.sso else "password" if self.password_only else "email"
        if not self.sso:
            self.driver.current_url = "https://accounts.ea.com/login"

    def submit(self):
        self.actions.append("submit")
        if self.stage == "email" and not self.same_page:
            self.stage = "password"
        elif self.fail:
            self.stage = "failed"
        elif self.manual:
            self.stage = "manual"
        else:
            self.stage = "app"
            self.driver.current_url = config.APP_URL

    def elements(self, by, selector):
        if selector == login.LAUNCH_SELECTOR and self.stage == "launch":
            return [self.button(self.launch)]
        if selector == login.LOGGED_IN_SELECTOR and self.stage == "app":
            return [Mock()]
        if selector == login.EMAIL_SELECTOR and self.stage == "email":
            return [self.email]
        if selector == login.PASSWORD_SELECTOR and (
            self.stage == "password" or self.stage == "email" and self.same_page
        ):
            return [self.password]
        if selector == login.SUBMIT_SELECTOR and self.stage in ("email", "password"):
            return [self.button(self.submit)]
        if selector == login.MANUAL_SELECTOR and self.stage == "manual":
            return [Mock()]
        return []

    def test_two_page_sign_in(self):
        self.assertEqual(login.login(self.driver), "credentials")
        self.assertEqual(self.actions, ["launch", "submit", "submit"])
        self.save.assert_called_once_with(self.driver)

    def test_saved_cookies_with_fresh_login_use_existing_credential_flow(self):
        with patch("login.load_cookies", return_value=1), patch(
            "login._resume_saved_sso"
        ) as silent:
            self.assertEqual(login.login(self.driver), "credentials")
        self.assertEqual(self.actions, ["launch", "submit", "submit"])
        silent.assert_not_called()
        self.save.assert_called_once_with(self.driver)

    def test_failed_manual_verification_is_not_handed_off_twice(self):
        self.manual = True
        human = Mock()
        with self.assertRaises(login.LoginError):
            login.login(self.driver, manual_login_handler=human)
        human.assert_called_once_with()
        self.assertEqual(self.actions, ["launch", "submit", "submit"])
        self.save.assert_not_called()

    def test_single_page_sign_in(self):
        self.same_page = True
        self.assertEqual(login.login(self.driver), "credentials")
        self.assertEqual(self.actions, ["launch", "submit"])
        self.save.assert_called_once()

    def test_remembered_account_can_start_on_password_page(self):
        self.password_only = True
        self.assertEqual(login.login(self.driver), "credentials")
        self.assertEqual(self.actions, ["launch", "submit"])
        self.email.send_keys.assert_not_called()
        self.password.send_keys.assert_called_once_with("test-only")

    def test_cookie_sso_may_need_launch_but_never_credentials(self):
        self.sso = True
        self.assertEqual(login.login(self.driver, allow_credentials=False), "cookies")
        self.assertEqual(self.actions, ["launch"])
        self.email.send_keys.assert_not_called()
        self.password.send_keys.assert_not_called()

    def test_verification_failure_does_not_submit(self):
        with self.assertRaises(login.LoginError):
            login.login(self.driver, allow_credentials=False)
        self.assertEqual(self.actions, ["launch"])
        self.email.send_keys.assert_not_called()
        self.password.send_keys.assert_not_called()
        self.save.assert_not_called()

    def test_manual_step_returns_to_verified_app(self):
        self.manual = True

        def complete():
            self.assertEqual(self.stage, "manual")
            self.stage = "app"
            self.driver.current_url = config.APP_URL

        self.assertEqual(
            login.login(self.driver, manual_login_handler=complete), "credentials"
        )
        self.save.assert_called_once()

    def test_rejected_credentials_are_not_retried_or_saved(self):
        self.fail = True
        with self.assertRaises(login.LoginError):
            login.login(self.driver)
        self.assertEqual(self.actions, ["launch", "submit", "submit"])
        self.save.assert_not_called()


class SSOTests(unittest.TestCase):
    def make_url(self, **overrides):
        params = {
            "client_id": "public-client",
            "response_type": "code",
            "redirect_uri": config.APP_ORIGIN + "/callback",
            "prompt": "login",
            **overrides,
        }
        auth = "https://accounts.ea.com:443/connect/auth?" + urlencode(params)
        return "https://signin.ea.com/p/juno/login?" + urlencode({"initref": auth})

    def test_silent_sso_preserves_ea_request_and_callback(self):
        original, silent = login._silent_sso_urls(self.make_url())
        before = parse_qs(urlsplit(original).query)
        after = parse_qs(urlsplit(silent).query)
        self.assertEqual(before.pop("prompt"), ["login"])
        self.assertEqual(after.pop("prompt"), ["none"])
        self.assertEqual(before, after)
        self.assertEqual(urlsplit(silent).hostname, "accounts.ea.com")

    def test_unapproved_callback_is_rejected(self):
        self.assertIsNone(
            login._silent_sso_urls(self.make_url(redirect_uri="https://evil.example/"))
        )

    def test_unapproved_auth_host_is_rejected(self):
        url = "https://signin.ea.com/?" + urlencode({
            "initref": "https://evil.example/connect/auth?prompt=login"
        })
        self.assertIsNone(login._silent_sso_urls(url))

    def test_unapproved_current_page_is_rejected(self):
        url = self.make_url().replace("https://signin.ea.com/", "https://evil.example/", 1)
        self.assertIsNone(login._silent_sso_urls(url))

    def test_non_forced_authorization_is_left_alone(self):
        self.assertIsNone(login._silent_sso_urls(self.make_url(prompt="consent")))

    def test_successful_sso_does_not_submit_credentials(self):
        driver = Mock(current_url=self.make_url())
        waiter = Mock()
        waiter.until.return_value = "authenticated"
        with patch("login.WebDriverWait", return_value=waiter), patch(
            "login._submit"
        ) as submit:
            self.assertTrue(login._resume_saved_sso(driver, allow_credentials=False))
        driver.get.assert_called_once()
        submit.assert_not_called()
        self.assertEqual(
            parse_qs(urlsplit(driver.get.call_args.args[0]).query)["prompt"], ["none"]
        )

    def test_rejected_sso_cannot_fall_back_in_cookie_only_mode(self):
        driver = Mock(current_url=self.make_url())
        waiter = Mock()
        waiter.until.return_value = "login_required"
        with patch("login.WebDriverWait", return_value=waiter):
            with self.assertRaises(login.LoginError):
                login._resume_saved_sso(driver, allow_credentials=False)
        driver.get.assert_called_once()

    def test_known_rejection_can_return_to_interactive_auth(self):
        driver = Mock(current_url=self.make_url())
        waiter = Mock()
        waiter.until.return_value = "login_required"
        with patch("login.WebDriverWait", return_value=waiter), patch(
            "login.is_logged_in", return_value=False
        ):
            self.assertFalse(login._resume_saved_sso(driver, allow_credentials=True))
        self.assertEqual(driver.get.call_count, 2)
        self.assertEqual(
            parse_qs(urlsplit(driver.get.call_args.args[0]).query)["prompt"], ["login"]
        )

    def test_unknown_sso_outcome_is_not_retried(self):
        driver = Mock(current_url=self.make_url())
        waiter = Mock()
        waiter.until.side_effect = login.TimeoutException()
        with patch("login.WebDriverWait", return_value=waiter):
            with self.assertRaises(login.LoginError):
                login._resume_saved_sso(driver, allow_credentials=True)
        driver.get.assert_called_once()


class ConfigTests(unittest.TestCase):
    def test_dotenv_loads_from_outside_repo_and_respects_environment(self):
        program = """
import os, sys
sys.path.insert(0, sys.argv[1])
import config
assert config.EMAIL == "environment-wins"
assert config.PASSWORD
assert config.APP_URL
assert config.COOKIES_FILE.is_absolute()
assert not config.COOKIES_FILE.is_relative_to(config.PROJECT_ROOT)
"""
        env = {**os.environ, "EMAIL": "environment-wins", "COOKIES_FILE": "cookies.json"}
        # PASSWORD and APP_URL must load from the fixture .env, not cwd.
        env.pop("PASSWORD", None)
        env.pop("APP_URL", None)
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory) / "project"
            source = fixture / "src"
            source.mkdir(parents=True)
            (source / "config.py").write_text(
                (config.PROJECT_ROOT / "src" / "config.py").read_text()
            )
            (fixture / ".env").write_text(
                "APP_URL=https://www.ea.com/example/\nEMAIL=from-dotenv\n"
                "PASSWORD=test-only\n"
            )
            env["XDG_STATE_HOME"] = str(Path(directory) / "state")
            result = subprocess.run(
                [sys.executable, "-B", "-c", program, str(source)],
                cwd=directory, env=env, capture_output=True, text=True, check=False,
            )
        self.assertEqual(result.returncode, 0, "Configuration subprocess failed.")


if __name__ == "__main__":
    unittest.main()
