"""
Tests for core 30-day HMAC authentication, LoginRateLimiter, and General Login Gate UI.
"""

from __future__ import annotations

import time
import unittest
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from src.auth import (
    ADMIN_EXPIRY_SECONDS,
    COOKIE_EXPIRY_DAYS,
    MAX_FAILED_LOGIN_ATTEMPTS,
    ROLE_ADMIN,
    ROLE_READONLY,
    LoginRateLimiter,
    generate_admin_token,
    generate_readonly_auth_token,
    get_auth_role,
    verify_admin_token,
)

APP_PATH = str(Path(__file__).resolve().parent.parent / "streamlit_app.py")

MOCK_AUTH_NEWS = {
    "Tech & AI": [
        {
            "title": "Auth Test News",
            "link": "https://example.com/auth-1",
            "summary": "Auth summary",
            "source": "Heise Online News",
            "category": "Tech & AI",
            "timestamp": 1728000000.0,
            "feedback": 0,
        }
    ],
}


class TestCoreAuth30Days(unittest.TestCase):
    def test_30_day_constants(self) -> None:
        self.assertEqual(COOKIE_EXPIRY_DAYS, 30)
        self.assertEqual(ADMIN_EXPIRY_SECONDS, 30 * 86400)

    def test_verify_admin_token_valid_and_invalid(self) -> None:
        secret = "super_secret_pw"
        token = generate_admin_token(secret)
        self.assertTrue(token.startswith("adm:"))
        self.assertTrue(verify_admin_token(token, secret))
        self.assertEqual(get_auth_role(token, secret), ROLE_ADMIN)

        # Wrong password
        self.assertFalse(verify_admin_token(token, "wrong_pw"))
        self.assertIsNone(get_auth_role(token, "wrong_pw"))

        # Tampered signature
        parts = token.split(":")
        tampered = f"{parts[0]}:{parts[1]}:{'0' * 64}"
        self.assertFalse(verify_admin_token(tampered, secret))

        # Malformed tokens
        self.assertFalse(verify_admin_token("adm:not_int:abc", secret))
        self.assertFalse(verify_admin_token("invalid_token", secret))

    def test_verify_admin_token_expiry_and_future_skew(self) -> None:
        secret = "super_secret_pw"
        now = int(time.time())

        # Expired (>30 days)
        with patch("src.auth.time.time", return_value=now - (30 * 86400 + 10)):
            expired_token = generate_admin_token(secret)
        self.assertFalse(verify_admin_token(expired_token, secret))

        # Still valid at 29 days
        with patch("src.auth.time.time", return_value=now - (29 * 86400)):
            valid_29d_token = generate_admin_token(secret)
        self.assertTrue(verify_admin_token(valid_29d_token, secret))

        # Future timestamp beyond skew tolerance
        with patch("src.auth.time.time", return_value=now + 120):
            future_token = generate_admin_token(secret)
        self.assertFalse(verify_admin_token(future_token, secret))

    def test_login_rate_limiter_lockout_and_reset(self) -> None:
        limiter = LoginRateLimiter(max_attempts=MAX_FAILED_LOGIN_ATTEMPTS, lockout_seconds=300)
        locked, wait = limiter.is_locked_out("web")
        self.assertFalse(locked)
        self.assertEqual(wait, 0)

        for _ in range(MAX_FAILED_LOGIN_ATTEMPTS):
            limiter.record_failure("web")

        locked, wait = limiter.is_locked_out("web")
        self.assertTrue(locked)
        self.assertGreater(wait, 0)

        limiter.reset("web")
        locked_after, _ = limiter.is_locked_out("web")
        self.assertFalse(locked_after)


class TestGeneralLoginGateUI(unittest.TestCase):
    def _create_app_test(self) -> AppTest:
        at = AppTest.from_file(APP_PATH, default_timeout=30)
        at.session_state["cached_news_data"] = MOCK_AUTH_NEWS
        at.session_state["cached_rss_registry"] = {
            "all": {"url": "https://example.com/all.xml", "item_count": 1},
            "briefing": {"url": "https://example.com/briefing.xml", "item_count": 1},
        }
        return at

    def test_unauthenticated_visitor_sees_general_login_gate(self) -> None:
        with patch.dict("os.environ", {"APP_PASSWORD": "test_secret_password"}, clear=False):
            at = self._create_app_test()
            at.run()

        self.assertFalse(at.exception, f"Unexpected exceptions: {at.exception}")
        pwd_inputs = [inp for inp in at.text_input if inp.key == "login_gate_pwd_input"]
        remember_checks = [chk for chk in at.checkbox if chk.key == "login_gate_remember_me"]
        self.assertEqual(len(pwd_inputs), 1)
        self.assertEqual(len(remember_checks), 1)
        self.assertTrue(remember_checks[0].value)
        self.assertEqual(len(at.tabs), 0, "Dashboard tabs must not render behind login gate")

    def test_wrong_password_shows_error_on_login_gate(self) -> None:
        with patch.dict("os.environ", {"APP_PASSWORD": "test_secret_password"}, clear=False):
            at = self._create_app_test()
            at.run()
            at.text_input(key="login_gate_pwd_input").set_value("wrong_pw")
            at.button[0].click().run()

        self.assertFalse(at.exception, f"Unexpected exceptions: {at.exception}")
        self.assertTrue(any("Ungültiges Passwort" in err.value for err in at.error))
        self.assertEqual(len(at.tabs), 0)

    def test_valid_password_logs_in_and_sets_admin_token(self) -> None:
        with patch.dict("os.environ", {"APP_PASSWORD": "test_secret_password"}, clear=False):
            at = self._create_app_test()
            at.run()
            at.text_input(key="login_gate_pwd_input").set_value("test_secret_password")
            at.button[0].click().run()

        self.assertFalse(at.exception, f"Unexpected exceptions: {at.exception}")
        self.assertTrue(at.session_state["authenticated"])
        self.assertEqual(at.session_state["auth_role"], ROLE_ADMIN)
        auth_qp = at.query_params.get("auth", "")
        auth_val = auth_qp[0] if isinstance(auth_qp, list) and auth_qp else str(auth_qp)
        self.assertTrue(auth_val.startswith("adm:"), f"Unexpected auth query param: {auth_qp!r}")
        self.assertTrue(len(at.tabs) > 0, "Dashboard tabs should render after successful login")

    def test_readonly_email_token_renders_articles_without_admin_gate(self) -> None:
        ro_token = generate_readonly_auth_token("test_secret_password")
        with patch.dict("os.environ", {"APP_PASSWORD": "test_secret_password"}, clear=False):
            at = self._create_app_test()
            at.query_params["auth"] = ro_token
            at.run()

        self.assertFalse(at.exception, f"Unexpected exceptions: {at.exception}")
        self.assertEqual(at.session_state["auth_role"], ROLE_READONLY)
        self.assertFalse(at.session_state["authenticated"])
        self.assertTrue(len(at.tabs) > 0, "Read-only briefing links should open the articles view")

    def test_logged_out_flag_renders_login_gate(self) -> None:
        with patch.dict("os.environ", {"APP_PASSWORD": "test_secret_password"}, clear=False):
            at = self._create_app_test()
            at.session_state["logged_out"] = True
            at.session_state["authenticated"] = False
            at.run()

        self.assertFalse(at.exception, f"Unexpected exceptions: {at.exception}")
        pwd_inputs = [inp for inp in at.text_input if inp.key == "login_gate_pwd_input"]
        self.assertEqual(len(pwd_inputs), 1)
        self.assertEqual(len(at.tabs), 0)


if __name__ == "__main__":
    unittest.main()
