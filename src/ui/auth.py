"""
Authentication and session management for News Bot UI.
Provides a general login gate with 30-day cookie/localStorage persistence,
brute-force protection, and read-only support for signed email briefing links.
"""

from __future__ import annotations

import hmac
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import streamlit as st

from src.auth import (
    ADMIN_EXPIRY_SECONDS,
    COOKIE_ADMIN_NAME,
    COOKIE_AUTH_NAME,
    COOKIE_EXPIRY_DAYS,
    ROLE_ADMIN,
    ROLE_GUEST,
    ROLE_READONLY,
    LoginRateLimiter,
    generate_admin_token,
    get_auth_role,
    get_configured_app_password,
    verify_admin_token,
)
from src.ui.styles import embed_client_script

logger = logging.getLogger(__name__)

_ADMIN_TOKEN_PATTERN = re.compile(r"^adm:\d+:[0-9a-f]{64}$")

try:
    from streamlit_cookies_controller import CookieController
except Exception:
    CookieController = None  # type: ignore[assignment, misc]


def _get_cookie_controller() -> Any | None:
    """Erstellt einen sitzungsgebundenen CookieController innerhalb des aktiven ScriptRunContext."""
    if CookieController is None:
        return None
    try:
        return CookieController(key="news_bot_auth_cookie_ctrl")
    except Exception as exc:
        logger.debug("CookieController konnte nicht initialisiert werden: %s", exc)
        return None


@st.cache_resource
def _get_rate_limiter() -> LoginRateLimiter:
    """Prozessweiter Rate-Limiter gegen Brute-Force-Passwortversuche."""
    return LoginRateLimiter()


def _is_valid_admin_token_format(token: str) -> bool:
    """Prüft strikt das Token-Format vor clientseitiger JS-Einbettung (XSS-Schutz)."""
    return bool(token and _ADMIN_TOKEN_PATTERN.fullmatch(token))


def _render_save_storage_script(token: str) -> None:
    """Persistiert das 30-Tage-Admin-Token in localStorage und document.cookie."""
    if not _is_valid_admin_token_format(token):
        return
    embed_client_script(
        f"""
        (function() {{
            var token = "{token}";
            var secFlag = (window.location && window.location.protocol === "https:") ? "; Secure" : "";
            var cookieVal = "{COOKIE_ADMIN_NAME}=" + encodeURIComponent(token) +
                            "; path=/; max-age={ADMIN_EXPIRY_SECONDS}; SameSite=Lax" + secFlag;
            try {{ localStorage.setItem("{COOKIE_ADMIN_NAME}", token); }} catch(e) {{}}
            try {{ document.cookie = cookieVal; }} catch(e) {{}}
            try {{
                if (window.parent && window.parent !== window) {{
                    window.parent.localStorage.setItem("{COOKIE_ADMIN_NAME}", token);
                    window.parent.document.cookie = cookieVal;
                }}
            }} catch(e) {{}}
        }})();
        """
    )


def _render_clear_storage_script() -> None:
    """Entfernt Auth-Tokens aus localStorage und document.cookie."""
    embed_client_script(
        f"""
        (function() {{
            var secFlag = (window.location && window.location.protocol === "https:") ? "; Secure" : "";
            var clearAuth = "{COOKIE_AUTH_NAME}=; expires=Thu, 01 Jan 1970 00:00:00 UTC; path=/; max-age=0; SameSite=Lax" + secFlag;
            var clearAdmin = "{COOKIE_ADMIN_NAME}=; expires=Thu, 01 Jan 1970 00:00:00 UTC; path=/; max-age=0; SameSite=Lax" + secFlag;
            try {{
                localStorage.removeItem("{COOKIE_AUTH_NAME}");
                localStorage.removeItem("{COOKIE_ADMIN_NAME}");
                document.cookie = clearAuth;
                document.cookie = clearAdmin;
            }} catch(e) {{}}
            try {{
                if (window.parent && window.parent !== window) {{
                    window.parent.localStorage.removeItem("{COOKIE_AUTH_NAME}");
                    window.parent.localStorage.removeItem("{COOKIE_ADMIN_NAME}");
                    window.parent.document.cookie = clearAuth;
                    window.parent.document.cookie = clearAdmin;
                }}
            }} catch(e) {{}}
        }})();
        """
    )


def _render_auto_restore_script() -> None:
    """Stellt gespeichertes 30-Tage-Admin-Token aus localStorage/Cookie beim Start wieder her."""
    embed_client_script(
        f"""
        (function() {{
            try {{
                var token = "";
                try {{ token = localStorage.getItem("{COOKIE_ADMIN_NAME}") || ""; }} catch(e) {{}}
                if (!token) {{
                    try {{
                        if (window.parent && window.parent !== window) {{
                            token = window.parent.localStorage.getItem("{COOKIE_ADMIN_NAME}") || "";
                        }}
                    }} catch(e) {{}}
                }}
                if (!token) {{
                    var re = new RegExp("(^|;\\\\s*){COOKIE_ADMIN_NAME}=([^;]*)");
                    var m = document.cookie.match(re);
                    if (!m && window.parent && window.parent !== window) {{
                        try {{ m = window.parent.document.cookie.match(re); }} catch(e) {{}}
                    }}
                    if (m) token = decodeURIComponent(m[2]);
                }}
                if (token && /^adm:\\d+:[0-9a-f]{{64}}$/.test(token)) {{
                    var targetWin = window;
                    try {{
                        if (window.parent && window.parent !== window && window.parent.location && window.parent.location.href) {{
                            targetWin = window.parent;
                        }}
                    }} catch(e) {{}}
                    var url = new URL(targetWin.location.href);
                    if (url.searchParams.get("auth") !== token) {{
                        url.searchParams.set("auth", token);
                        targetWin.location.replace(url.toString());
                    }}
                }}
            }} catch(e) {{}}
        }})();
        """
    )


def _set_cookie_val(token: str) -> None:
    """Speichert das Admin-Token über den CookieController für 30 Tage."""
    cookie_controller = _get_cookie_controller()
    if not cookie_controller or not _is_valid_admin_token_format(token):
        return
    try:
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=ADMIN_EXPIRY_SECONDS)
        cookie_controller.set(
            COOKIE_ADMIN_NAME,
            token,
            max_age=float(ADMIN_EXPIRY_SECONDS),
            expires=expires_at,
            same_site="lax",
        )
    except Exception as exc:
        logger.debug("Fehler beim Setzen des Auth-Cookies: %s", exc)


def _remove_cookie_val() -> None:
    """Entfernt gespeicherte Session-Cookies über den CookieController."""
    cookie_controller = _get_cookie_controller()
    if not cookie_controller:
        return
    for name in (COOKIE_AUTH_NAME, COOKIE_ADMIN_NAME):
        try:
            cookie_controller.remove(name, same_site="lax")
        except Exception as exc:
            logger.debug("Fehler beim Entfernen des Cookies %s: %s", name, exc)


def _clear_url_auth_params() -> None:
    """Bereinigt auth- und token-Query-Parameter aus der aktuellen URL."""
    for key in ("auth", "token"):
        if key in st.query_params:
            del st.query_params[key]


def get_current_role() -> str:
    """
    Ermittelt die aktuelle Benutzerrolle:
    - ROLE_ADMIN: authentifiziert als Admin (oder kein APP_PASSWORD konfiguriert).
    - ROLE_READONLY: gültiges Lese-Token aus E-Mail-Briefing.
    - ROLE_GUEST: nicht authentifiziert (Login-Gate wird angezeigt).
    """
    expected_password = get_configured_app_password()
    if not expected_password:
        return ROLE_ADMIN

    if st.session_state.get("logged_out", False):
        return ROLE_GUEST

    # 1. Aktive Admin-Session im Speicher
    if st.session_state.get("auth_role") == ROLE_ADMIN or st.session_state.get("authenticated") is True:
        st.session_state["authenticated"] = True
        st.session_state["auth_role"] = ROLE_ADMIN
        return ROLE_ADMIN

    # 2. Request-Header-Cookies (st.context.cookies)
    if hasattr(st, "context") and hasattr(st.context, "cookies"):
        admin_cookie = st.context.cookies.get(COOKIE_ADMIN_NAME)
        if admin_cookie and verify_admin_token(
            admin_cookie, expected_password, max_age_seconds=ADMIN_EXPIRY_SECONDS
        ):
            st.session_state["authenticated"] = True
            st.session_state["auth_role"] = ROLE_ADMIN
            st.session_state["_pending_admin_token"] = str(admin_cookie).strip()
            return ROLE_ADMIN

    # 3. CookieController
    cookie_controller = _get_cookie_controller()
    if cookie_controller:
        try:
            admin_ctrl = cookie_controller.get(COOKIE_ADMIN_NAME)
            if admin_ctrl and verify_admin_token(
                admin_ctrl, expected_password, max_age_seconds=ADMIN_EXPIRY_SECONDS
            ):
                st.session_state["authenticated"] = True
                st.session_state["auth_role"] = ROLE_ADMIN
                st.session_state["_pending_admin_token"] = str(admin_ctrl).strip()
                return ROLE_ADMIN
        except Exception as exc:
            logger.debug("CookieController-Zugriff fehlgeschlagen: %s", exc)

    # 4. Query-Parameter (?auth=... oder ?token=...)
    url_auth = str(st.query_params.get("auth") or st.query_params.get("token") or "").strip()
    if url_auth:
        role = get_auth_role(url_auth, expected_password)
        if role == ROLE_ADMIN:
            st.session_state["authenticated"] = True
            st.session_state["auth_role"] = ROLE_ADMIN
            st.session_state["_pending_admin_token"] = url_auth
            return ROLE_ADMIN
        if role == ROLE_READONLY:
            st.session_state["authenticated"] = False
            st.session_state["auth_role"] = ROLE_READONLY
            return ROLE_READONLY
        _clear_url_auth_params()
        _render_clear_storage_script()

    if st.session_state.get("auth_role") == ROLE_READONLY:
        return ROLE_READONLY

    return ROLE_GUEST


def is_admin_user() -> bool:
    """Helper returning True if current session has admin privileges."""
    return get_current_role() == ROLE_ADMIN


def login_admin(password: str, remember_me: bool = True) -> bool:
    """Führt den Admin-Login mit Konstantzeit-Passwortprüfung durch."""
    expected_password = get_configured_app_password()
    candidate = str(password or "").strip()
    if not expected_password or (
        candidate and hmac.compare_digest(candidate, expected_password.strip())
    ):
        st.session_state["authenticated"] = True
        st.session_state["auth_role"] = ROLE_ADMIN
        st.session_state["logged_out"] = False
        st.session_state.pop("force_admin_login", None)
        st.session_state.pop("readonly_return_token", None)
        st.session_state.pop("_logout_storage_cleared", None)

        if expected_password:
            _get_rate_limiter().reset("web")
            admin_token = generate_admin_token(expected_password)
            if remember_me:
                st.session_state["remember_me"] = True
                st.session_state["_pending_admin_token"] = admin_token
                st.session_state["_auth_storage_synced"] = False
                st.query_params["auth"] = admin_token
                _set_cookie_val(admin_token)
                _render_save_storage_script(admin_token)
            else:
                st.session_state["remember_me"] = False
                st.session_state.pop("_pending_admin_token", None)
                st.session_state["_auth_storage_synced"] = True
                _clear_url_auth_params()
                _remove_cookie_val()
                _render_clear_storage_script()
        logger.debug("Admin login successful.")
        return True

    logger.warning("Failed admin login attempt.")
    return False


def logout_admin() -> None:
    """Meldet den Administrator ab und setzt die Sitzung auf ROLE_GUEST zurück."""
    st.session_state["authenticated"] = False
    st.session_state["auth_role"] = ROLE_GUEST
    st.session_state["logged_out"] = True
    st.session_state.pop("_pending_admin_token", None)
    st.session_state.pop("_auth_storage_synced", None)
    st.session_state.pop("remember_me", None)
    st.session_state.pop("force_admin_login", None)
    st.session_state.pop("readonly_return_token", None)
    st.session_state.pop("_logout_storage_cleared", None)

    _clear_url_auth_params()
    _remove_cookie_val()
    _render_clear_storage_script()
    logger.debug("Admin logged out.")


def switch_to_admin_login() -> None:
    """Wechselt aus der Read-Only-Ansicht zum General-Admin-Login."""
    url_token = str(st.query_params.get("auth") or st.query_params.get("token") or "").strip()
    if url_token:
        st.session_state["readonly_return_token"] = url_token
    _clear_url_auth_params()
    st.session_state["force_admin_login"] = True


def enforce_authentication() -> str:
    """
    Zentrales General-Login-Gate für die gesamte Web-App.
    Prüft Session, 30-Tage-Cookie/LocalStorage und signierte URL-Tokens.
    Rendert für nicht authentifizierte Besucher den Login-Screen und beendet den Rerun via st.stop().
    """
    expected_password = get_configured_app_password()
    if not expected_password:
        return ROLE_ADMIN

    role = get_current_role()
    force_admin = bool(st.session_state.get("force_admin_login", False))

    if role == ROLE_ADMIN:
        st.session_state.pop("force_admin_login", None)
        st.session_state.pop("readonly_return_token", None)
        pending_token = str(st.session_state.get("_pending_admin_token", "")).strip()
        if (
            pending_token
            and st.session_state.get("remember_me", True)
            and not st.session_state.get("_auth_storage_synced", False)
        ):
            _render_save_storage_script(pending_token)
            st.session_state["_auth_storage_synced"] = True
        return ROLE_ADMIN

    if role == ROLE_READONLY and not force_admin:
        return ROLE_READONLY

    if st.session_state.get("logged_out", False):
        if not st.session_state.get("_logout_storage_cleared", False):
            _remove_cookie_val()
            _render_clear_storage_script()
            st.session_state["_logout_storage_cleared"] = True
    else:
        _render_auto_restore_script()

    _render_login_gate()
    st.stop()
    return ROLE_GUEST


def _render_login_gate() -> None:
    """Rendert die zentrierte Login-Seite im Editorial-Stil (ohne Sidebar)."""
    st.markdown(
        """
        <style>
            section[data-testid="stSidebar"],
            [data-testid="stSidebarCollapsedControl"] {
                display: none !important;
            }
        </style>
        """,
        unsafe_allow_html=True,
    )

    _, center_col, _ = st.columns([1, 1.35, 1])
    with center_col:
        st.markdown(
            """
            <div class="nb-login-brand">
                <h1>News Bot</h1>
                <p>Geschützter Zugang – bitte Passwort eingeben.</p>
            </div>
            """,
            unsafe_allow_html=True,
        )

        limiter = _get_rate_limiter()
        locked, wait_sec = limiter.is_locked_out("web")
        if locked:
            st.error(f"Zu viele Fehlversuche. Bitte {wait_sec}s warten.")
            return

        with st.form("general_login_form", clear_on_submit=True):
            pwd_input = st.text_input(
                "Passwort",
                type="password",
                placeholder="App-Passwort eingeben...",
                key="login_gate_pwd_input",
            )
            remember_me = st.checkbox(
                "30 Tage angemeldet bleiben",
                value=True,
                key="login_gate_remember_me",
            )
            submitted = st.form_submit_button(
                "Anmelden",
                type="primary",
                use_container_width=True,
            )

        if submitted:
            if login_admin(pwd_input, remember_me=remember_me):
                st.rerun()
            else:
                limiter.record_failure("web")
                st.error("Ungültiges Passwort.")

        return_token = str(st.session_state.get("readonly_return_token", "")).strip()
        if st.session_state.get("force_admin_login") and return_token:
            if st.button(
                "Zurück zur Leseansicht",
                key="btn_login_back_readonly",
                use_container_width=True,
            ):
                st.session_state.pop("force_admin_login", None)
                st.session_state["auth_role"] = ROLE_READONLY
                st.query_params["auth"] = return_token
                st.rerun()


def render_sidebar_auth(is_admin: bool) -> None:
    """Rendert Logout (Admin) bzw. Wechsel zum Admin-Login (Read-Only) in der Seitenleiste."""
    expected_password = get_configured_app_password()
    if not expected_password:
        return

    st.sidebar.markdown("---")
    if is_admin:
        col_adm, col_btn = st.sidebar.columns([3, 2], vertical_alignment="center")
        with col_adm:
            st.caption("Admin aktiv")
        with col_btn:
            if st.button("Abmelden", key="btn_sidebar_logout", use_container_width=True):
                logout_admin()
                st.rerun()
    else:
        if st.sidebar.button(
            "Admin-Anmeldung",
            key="btn_sidebar_switch_admin",
            use_container_width=True,
        ):
            switch_to_admin_login()
            st.rerun()
