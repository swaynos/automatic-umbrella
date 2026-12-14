"""Sign in without running SBCs, and preserve only verified EA sessions."""

import argparse
import json
import logging
import math
import os
from pathlib import Path
import tempfile
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from selenium.webdriver.chrome.webdriver import WebDriver
from selenium.common.exceptions import (
    InvalidArgumentException,
    InvalidCookieDomainException,
    StaleElementReferenceException,
    TimeoutException,
    UnableToSetCookieException,
    WebDriverException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

import config
import gmail_verification


LOGGED_IN_SELECTOR = "nav.ut-tab-bar"
LAUNCH_SELECTOR = "button.btn-standard.call-to-action, button.btn-standard.primary"
EMAIL_SELECTOR = "#email, input[type='email']"
PASSWORD_SELECTOR = "#password, input[type='password']"
SUBMIT_SELECTOR = "#logInBtn, button[type='submit'], input[type='submit']"
MANUAL_SELECTOR = (
    "#otcForm, #twoFactorCode, #btnSendCode, #code, "
    "input[autocomplete='one-time-code'], "
    "iframe[title*='captcha' i], iframe[src*='captcha' i]"
)
COOKIE_KEYS = {"name", "value", "domain", "path", "secure", "httpOnly", "sameSite"}


class LoginError(RuntimeError):
    """An authentication failure whose message contains no session data."""


def validate_config():
    url = urlsplit(config.APP_URL)
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        raise LoginError("APP_URL must be an HTTPS URL without embedded credentials.")
    if urlsplit(config.APP_ORIGIN).hostname not in ("ea.com", "www.ea.com"):
        raise LoginError("This login adapter supports only the EA web app.")
    path = Path(config.COOKIES_FILE).resolve()
    if path.is_relative_to(config.PROJECT_ROOT):
        raise LoginError("COOKIES_FILE must point outside the repository.")


def create_driver():
    # Selenium creates a separate temporary profile, never the user's Chrome profile.
    return WebDriver()


def _visible(driver, selector):
    for element in driver.find_elements(By.CSS_SELECTOR, selector):
        try:
            if element.is_displayed() and element.is_enabled():
                return element
        except StaleElementReferenceException:
            continue
    return None


def _approved_page(driver):
    url = urlsplit(driver.current_url)
    return f"{url.scheme}://{url.netloc}" in config.AUTH_ORIGINS


def is_logged_in(driver):
    url = urlsplit(driver.current_url)
    return (
        f"{url.scheme}://{url.netloc}" == config.APP_ORIGIN
        and _visible(driver, LOGGED_IN_SELECTOR) is not None
        # EA can leave app navigation mounted beneath a fresh login challenge.
        # Navigation alone is not proof that the session is usable.
        and _visible(driver, EMAIL_SELECTOR) is None
        and _visible(driver, PASSWORD_SELECTOR) is None
        and _visible(driver, MANUAL_SELECTOR) is None
    )


def _cookie_allowed(cookie):
    domain = cookie.get("domain", "")
    if not isinstance(domain, str) or not domain:
        return False
    hosts = [urlsplit(origin).hostname for origin in config.AUTH_ORIGINS]
    if domain.startswith("."):
        domain = domain[1:]
        return domain in {*hosts, "ea.com"} and any(
            host == domain or host.endswith("." + domain) for host in hosts
        )
    return domain in hosts


def _normalize_cookie(cookie):
    if not isinstance(cookie, dict) or not _cookie_allowed(cookie):
        return None
    # Do not accidentally turn a partitioned cookie into an unpartitioned cookie.
    if cookie.get("partitionKey") or cookie.get("partitionKeyOpaque"):
        return None
    if not isinstance(cookie.get("name"), str) or not isinstance(cookie.get("value"), str):
        return None
    if not cookie["name"]:
        return None
    normalized = {key: cookie[key] for key in COOKIE_KEYS if key in cookie}
    normalized.setdefault("path", "/")
    if not isinstance(normalized["path"], str) or not normalized["path"].startswith("/"):
        return None
    for key in ("secure", "httpOnly"):
        if key in normalized and not isinstance(normalized[key], bool):
            return None
    if normalized.get("sameSite") not in (None, "Strict", "Lax", "None"):
        normalized.pop("sameSite", None)
    expiry = cookie.get("expires", cookie.get("expiry"))
    if expiry is not None:
        if isinstance(expiry, bool) or not isinstance(expiry, (float, int)):
            return None
        if not math.isfinite(expiry):
            return None
        # CDP uses -1 for session cookies.
        if expiry != -1:
            if expiry <= time.time():
                return None
            normalized["expires"] = expiry
    return normalized


def save_cookies(driver, cookies_file=None):
    """Atomically save cookies for approved origins, only after real app access."""
    if not is_logged_in(driver):
        raise LoginError("Login was not verified; no cookies were saved.")
    path = Path(cookies_file or config.COOKIES_FILE).expanduser().resolve()
    if path.is_relative_to(config.PROJECT_ROOT):
        raise LoginError("Cookie storage inside the repository is not permitted.")
    cookies = [
        normalized
        for cookie in driver.execute_cdp_cmd("Storage.getCookies", {})["cookies"]
        if (normalized := _normalize_cookie(cookie)) is not None
    ]
    if not cookies:
        raise LoginError("No approved cookies were available to preserve.")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".cookies-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(
                {"version": 1, "origin": config.APP_ORIGIN, "cookies": cookies},
                file,
            )
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    logging.info("Saved verified session cookies.")


def load_cookies(driver, cookies_file=None):
    """Restore scoped cookies without changing their original domains."""
    path = Path(cookies_file or config.COOKIES_FILE).expanduser()
    try:
        # Legacy files are read only for migration; never write new state there.
        path.chmod(0o600)
        with path.open(encoding="utf-8") as file:
            state = json.load(file)
        if isinstance(state, dict):
            if state.get("version") != 1 or state.get("origin") != config.APP_ORIGIN:
                logging.warning("Ignoring session state for a different origin or version.")
                return 0
            cookies = state.get("cookies")
        else:
            cookies = state  # Old Selenium cookie-list format.
        if not isinstance(cookies, list):
            raise ValueError
    except FileNotFoundError:
        return 0
    except (OSError, ValueError, TypeError):
        logging.warning("Saved cookies could not be read; a fresh login is required.")
        return 0

    restored = 0
    for cookie in cookies:
        normalized = _normalize_cookie(cookie)
        if normalized is None:
            continue
        try:
            # CDP supports both the app and EA's authentication hosts. Unlike
            # add_cookie(), it does not require navigating to each cookie domain.
            result = driver.execute_cdp_cmd("Network.setCookie", normalized)
            if result.get("success"):
                restored += 1
        except (InvalidArgumentException, InvalidCookieDomainException, UnableToSetCookieException):
            logging.warning("Skipped an invalid saved cookie.")
    return restored


def _fill(element, value):
    element.clear()
    element.send_keys(value)
    if element.get_attribute("value") != value:
        raise LoginError("A login field did not accept its configured value.")


def _submit(driver):
    if not _approved_page(driver):
        raise LoginError("Refusing to submit credentials on an unapproved origin.")
    button = _visible(driver, SUBMIT_SELECTOR)
    if button is None:
        raise LoginError("The EA sign-in button was not available.")
    # Deliberately no click retry: a timed-out submission has an unknown outcome.
    button.click()


def _auth_controls(driver):
    if not _approved_page(driver):
        return None
    return (
        _visible(driver, EMAIL_SELECTOR)
        or _visible(driver, PASSWORD_SELECTOR)
        or _visible(driver, MANUAL_SELECTOR)
    )


def _silent_sso_urls(current_url):
    """Use EA's existing OAuth request, never a constructed client/callback."""
    current = urlsplit(current_url)
    if current.scheme != "https" or current.hostname != "signin.ea.com":
        return None
    references = [
        value for key, value in parse_qsl(current.query) if key == "initref"
    ]
    if len(references) != 1:
        return None
    original = references[0]
    auth = urlsplit(original)
    try:
        valid_port = auth.port in (None, 443)
    except ValueError:
        return None
    if (
        auth.scheme != "https" or auth.hostname != "accounts.ea.com"
        or not valid_port or auth.username or auth.password or auth.fragment
        or auth.path != "/connect/auth"
    ):
        return None
    pairs = parse_qsl(auth.query, keep_blank_values=True)
    prompts = [value for key, value in pairs if key == "prompt"]
    callbacks = [value for key, value in pairs if key == "redirect_uri"]
    if prompts != ["login"] or len(callbacks) != 1:
        return None
    callback = urlsplit(callbacks[0])
    if (
        f"{callback.scheme}://{callback.netloc}" != config.APP_ORIGIN
        or callback.username or callback.password
    ):
        return None
    silent_pairs = [
        (key, "none" if key == "prompt" else value) for key, value in pairs
    ]
    return original, urlunsplit(auth._replace(query=urlencode(silent_pairs)))


def _resume_saved_sso(driver, allow_credentials):
    urls = _silent_sso_urls(driver.current_url)
    if urls is None:
        return False
    original, silent = urls
    logging.info("EA requested forced login; attempting cookie-only SSO once.")
    driver.get(silent)

    def outcome(browser):
        if is_logged_in(browser):
            return "authenticated"
        current = urlsplit(browser.current_url)
        errors = dict(parse_qsl(current.query)).get("error")
        if (
            f"{current.scheme}://{current.netloc}" == config.APP_ORIGIN
            and errors in ("login_required", "interaction_required", "consent_required")
        ) or _auth_controls(browser):
            return "login_required"
        return False

    try:
        result = WebDriverWait(driver, config.LONGER_WAIT_DURATION).until(outcome)
    except TimeoutException as error:
        # Do not automatically replay an authorization request with unknown outcome.
        raise LoginError(
            "Cookie-only SSO was not confirmed. No credentials were submitted."
        ) from error
    if result == "authenticated":
        return True
    if not allow_credentials:
        raise LoginError("EA requires fresh sign-in; saved cookies were not sufficient.")
    # An explicit rejection permits a fresh interactive flow, not a silent retry.
    driver.get(original)
    WebDriverWait(driver, config.LONGER_WAIT_DURATION).until(
        lambda browser: is_logged_in(browser) or _auth_controls(browser)
    )
    return is_logged_in(driver)


def _manual_login():
    try:
        input(
            "EA requires a manual step. Complete 2FA/CAPTCHA in the browser, "
            "then press Enter here to verify login: "
        )
    except EOFError as error:
        raise LoginError("Manual sign-in requires an interactive terminal.") from error


def _finish_login(driver, manual_login_handler, since=None):
    try:
        outcome = WebDriverWait(driver, config.LONGER_WAIT_DURATION).until(
            lambda browser: (
                "done" if is_logged_in(browser)
                else "manual" if _approved_page(browser) and _visible(browser, MANUAL_SELECTOR)
                else False
            )
        )
    except TimeoutException as error:
        raise LoginError(
            "Sign-in did not reach the authenticated app. No session was saved."
        ) from error
    if outcome == "manual":
        # Only a recognized EA OTP form is eligible. CAPTCHA, channel
        # selection, and all unfamiliar screens remain human-controlled.
        otp = button = None
        if config.GMAIL_EA_VERIFICATION and since is not None and _approved_page(driver):
            otp = _visible(driver, "#otcForm input[autocomplete='one-time-code'], #otcForm #oneTimeCode")
            button = _visible(driver, "#otcForm #btnSubmit")
        if otp is not None and button is not None:
            code = gmail_verification.get_code(since)
            if code:
                _fill(otp, code)
                logging.info("Submitting one EA verification code.")
                button.click()
                try:
                    WebDriverWait(driver, config.LONGER_WAIT_DURATION).until(is_logged_in)
                except TimeoutException as error:
                    raise LoginError(
                        "Verification outcome was not confirmed; inspect before retrying."
                    ) from error
                save_cookies(driver)
                return
        # No browser actions or login polling while the user has control.
        manual_login_handler()
        try:
            WebDriverWait(driver, config.LONGER_WAIT_DURATION).until(is_logged_in)
        except TimeoutException as error:
            raise LoginError("Manual sign-in was not verified. No session was saved.") from error
    save_cookies(driver)


def login(driver, *, allow_credentials=True, manual_login_handler=None):
    """Restore a saved session, or perform one credential-based sign-in attempt."""
    validate_config()
    explicit_manual_handler = manual_login_handler is not None
    human_handler = manual_login_handler or _manual_login
    handed_off = False

    def manual_login_handler():
        nonlocal handed_off
        handed_off = True
        human_handler()

    attempt_started = int(time.time())
    driver.get(config.APP_URL)
    path = Path(config.COOKIES_FILE)
    source = path if path.exists() else config.LEGACY_COOKIES_FILE
    restored = load_cookies(driver, source)
    if restored:
        driver.refresh()

    try:
        WebDriverWait(driver, config.LONGER_WAIT_DURATION).until(
            lambda browser: is_logged_in(browser) or _visible(browser, LAUNCH_SELECTOR)
        )
        if is_logged_in(driver):
            save_cookies(driver)
            return "cookies"
        handles = set(driver.window_handles)
        _visible(driver, LAUNCH_SELECTOR).click()
        WebDriverWait(driver, config.LONGER_WAIT_DURATION).until(
            lambda browser: len(browser.window_handles) > len(handles)
            or is_logged_in(browser)
            or _auth_controls(browser)
        )
        new_handles = set(driver.window_handles) - handles
        if new_handles:
            driver.switch_to.window(new_handles.pop())
        WebDriverWait(driver, config.LONGER_WAIT_DURATION).until(
            lambda browser: is_logged_in(browser) or _auth_controls(browser)
        )
        if restored and not is_logged_in(driver) and not allow_credentials:
            # Only the explicit cookie-only diagnostic probes silent SSO.
            # Normal startup honors EA's interactive request and uses this
            # project's existing credential/verification implementation.
            _resume_saved_sso(driver, allow_credentials=False)
        # EA may require clicking "Log In" to resume SSO even with valid cookies.
        if is_logged_in(driver):
            save_cookies(driver)
            return "cookies"
        if not allow_credentials:
            raise LoginError("Saved cookies did not restore login in a fresh browser.")
        if not config.EMAIL or not config.PASSWORD:
            raise LoginError("EMAIL and PASSWORD must be set in the environment or .env.")
        if _visible(driver, MANUAL_SELECTOR):
            _finish_login(driver, manual_login_handler, attempt_started)
            return "credentials"
        email = _visible(driver, EMAIL_SELECTOR)
        if email is not None:
            _fill(email, config.EMAIL)
        password = _visible(driver, PASSWORD_SELECTOR)
        if password is None:
            if email is None:
                raise LoginError("The expected EA credential fields were not available.")
            _submit(driver)
            password = WebDriverWait(driver, config.LONGER_WAIT_DURATION).until(
                lambda browser: _approved_page(browser) and (
                    _visible(browser, PASSWORD_SELECTOR) or _visible(browser, MANUAL_SELECTOR)
                )
            )
            if _visible(driver, MANUAL_SELECTOR):
                _finish_login(driver, manual_login_handler, attempt_started)
                return "credentials"
        _fill(password, config.PASSWORD)
        logging.info("Submitting one EA sign-in attempt.")
        _submit(driver)
        _finish_login(driver, manual_login_handler, attempt_started)
        return "credentials"
    except (TimeoutException, LoginError) as error:
        if explicit_manual_handler and allow_credentials and not handed_off:
            # Preserve the current page after a failed/unknown transition.
            # Never replay a request or retry credential/code submission.
            manual_login_handler()
            if not is_logged_in(driver):
                raise LoginError("Manual sign-in was not verified. No session was saved.") from error
            save_cookies(driver)
            return "manual"
        if isinstance(error, LoginError):
            raise
        raise LoginError("The expected EA login controls did not appear.") from error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--verify-session", action="store_true",
        help="After sign-in, require cookie-only login in a fresh Chrome profile.",
    )
    parser.add_argument(
        "--cookies-only", action="store_true",
        help="Require saved cookies; never enter credentials or request manual login.",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    validate_config()
    driver = create_driver()
    try:
        result = login(driver, allow_credentials=not args.cookies_only)
        print(f"Login verified ({result}).", flush=True)
    finally:
        driver.quit()
    if args.verify_session:
        driver = create_driver()
        try:
            login(driver, allow_credentials=False)
            print("Cookie restoration verified in a fresh browser.", flush=True)
        finally:
            driver.quit()


if __name__ == "__main__":
    try:
        main()
    except LoginError as error:
        raise SystemExit(str(error)) from None
    except WebDriverException:
        raise SystemExit(
            "Browser interaction failed. Any interrupted sign-in has an unknown "
            "outcome; inspect the browser before trying again."
        ) from None
