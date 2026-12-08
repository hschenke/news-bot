import os
import sys
import time
import hmac
import hashlib
import threading
from typing import Any

AUTH_SALT_READONLY = b"news_bot_readonly_salt_v1"
AUTH_SALT_ADMIN = b"news_bot_admin_salt_v1"
AUTH_SALT_LEGACY = b"news_aggregator_bot_secure_salt_v1"
COOKIE_AUTH_NAME = "news_bot_session"
COOKIE_ADMIN_NAME = "news_bot_admin_session"
COOKIE_EXPIRY_DAYS = 30
ADMIN_EXPIRY_SECONDS = COOKIE_EXPIRY_DAYS * 86400  # 30 Tage (2.592.000 Sekunden)
CLOCK_SKEW_TOLERANCE_SECONDS = 60
MAX_FAILED_LOGIN_ATTEMPTS = 5
LOGIN_LOCKOUT_SECONDS = 300

ROLE_ADMIN = "admin"
ROLE_READONLY = "readonly"
ROLE_GUEST = "guest"


def get_configured_app_password(*_args: Any, **_kwargs: Any) -> str:
    """
    Ermittelt das App-Passwort ausschließlich aus sicheren Secrets:
    1. Umgebungsvariable APP_PASSWORD (.env lokal oder GitHub Actions Secrets)
    2. Streamlit Secrets (st.secrets["APP_PASSWORD"])
    (Wird niemals im Quelltext oder in Konfigurationsdateien gespeichert!)
    """
    env_pw = os.getenv("APP_PASSWORD")
    if env_pw and env_pw.strip():
        return env_pw.strip()

    if "STREAMLIT_SERVER_PORT" in os.environ or "streamlit" in sys.modules:
        try:
            import streamlit as st
            if hasattr(st, "secrets") and "APP_PASSWORD" in st.secrets:
                pw = str(st.secrets["APP_PASSWORD"]).strip()
                if pw:
                    return pw
        except Exception:
            pass

    return ""


def generate_readonly_auth_token(password: str) -> str:
    """
    Erstellt ein sicheres HMAC-Token für reinen LESE-ZUGRIFF.
    Dieses Token wird an die Links im täglichen E-Mail-Briefing angehängt.
    Selbst wenn jemand den Link kopiert oder mitliest, erhält er damit NUR Lesezugriff
    und kann keinerlei Feeds, Quellen oder Einstellungen verändern!
    """
    if not password:
        return ""
    return hmac.new(password.encode("utf-8"), AUTH_SALT_READONLY, hashlib.sha256).hexdigest()


def generate_persistent_auth_token(password: str) -> str:
    """Abwärtskompatible Alias-Funktion für das Readonly-Token."""
    return generate_readonly_auth_token(password)


def generate_admin_auth_token(password: str) -> str:
    """
    Erstellt ein signiertes, zeitgestempeltes HMAC-Token für Admin-Rechte (gültig für 30 Tage).
    Wird nach erfolgreicher Passworteingabe als Cookie & LocalStorage hinterlegt,
    sodass eine erneute Anmeldung nur alle 30 Tage erforderlich ist.
    """
    if not password:
        return ""
    ts = str(int(time.time()))
    sig = hmac.new(
        password.encode("utf-8"),
        f"admin:{ts}:{AUTH_SALT_ADMIN.decode()}".encode("utf-8"),
        hashlib.sha256
    ).hexdigest()
    return f"adm:{ts}:{sig}"


# Alias for concise import
generate_admin_token = generate_admin_auth_token


def verify_admin_token(token: str, password: str, max_age_seconds: int = ADMIN_EXPIRY_SECONDS) -> bool:
    """
    Prüft, ob ein Admin-Token gültig und noch nicht älter als max_age_seconds (Standard: 30 Tage) ist.
    """
    if not token or not password or not str(token).startswith("adm:"):
        return False
    parts = str(token).split(":", 2)
    if len(parts) != 3 or not parts[1].isdigit():
        return False
    _, ts_str, sig = parts
    ts = int(ts_str)
    current_time = time.time()
    # Prüfen ob abgelaufen oder unzulässig in der Zukunft
    if (current_time - ts) > max_age_seconds or ts > (current_time + CLOCK_SKEW_TOLERANCE_SECONDS):
        return False
    expected_sig = hmac.new(
        password.encode("utf-8"),
        f"admin:{ts_str}:{AUTH_SALT_ADMIN.decode()}".encode("utf-8"),
        hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(sig, expected_sig)


def get_auth_role(credential: str, password: str) -> str | None:
    """
    Prüft die übergebene Eingabe (Passwort oder Token) und ermittelt die Berechtigung:
    - ROLE_ADMIN ("admin"): Wenn das echte APP_PASSWORD im Klartext oder ein gültiges 24h-Admin-Token vorliegt.
    - ROLE_READONLY ("readonly"): Wenn das signierte HMAC-Token aus der E-Mail übergeben wurde.
    - None: Ungültige Zugangsdaten.
    """
    if not credential or not password:
        return None

    credential = str(credential).strip()
    password = str(password).strip()

    # 1. Echtes Passwort im Klartext eingegeben -> Volle Administrationsrechte
    if hmac.compare_digest(credential, password):
        return ROLE_ADMIN

    # 2. Zeitgestempeltes 24h-Admin-Cookie/Token prüfen
    if verify_admin_token(credential, password):
        return ROLE_ADMIN

    # 3. Signiertes Readonly-Token aus dem E-Mail-Briefing
    expected_readonly = generate_readonly_auth_token(password)
    if hmac.compare_digest(credential, expected_readonly):
        return ROLE_READONLY

    # 4. Vorheriges Salt (Abwärtskompatibilität für bereits versendete E-Mails)
    legacy_token = hmac.new(password.encode("utf-8"), AUTH_SALT_LEGACY, hashlib.sha256).hexdigest()
    if hmac.compare_digest(credential, legacy_token):
        return ROLE_READONLY

    # 5. Zeitgestempeltes Legacy-Token (falls vorhanden) -> Readonly
    if ":" in credential and not credential.startswith("adm:"):
        try:
            timestamp_str, sig = credential.split(":", 1)
            for salt in [AUTH_SALT_READONLY, AUTH_SALT_LEGACY]:
                expected_sig = hmac.new(
                    password.encode("utf-8"),
                    f"{timestamp_str}:{salt.decode()}".encode("utf-8"),
                    hashlib.sha256
                ).hexdigest()
                if hmac.compare_digest(sig, expected_sig):
                    return ROLE_READONLY
        except Exception:
            pass

    return None


def verify_auth_token(token: str, password: str, max_age_days: int = COOKIE_EXPIRY_DAYS) -> bool:
    """Verifiziert, ob ein Token gültig ist (entweder Admin oder Readonly)."""
    return get_auth_role(token, password) is not None


class LoginRateLimiter:
    """Thread-sicherer Brute-Force-Schutz für Passwort-Anmeldungen."""

    def __init__(
        self,
        max_attempts: int = MAX_FAILED_LOGIN_ATTEMPTS,
        lockout_seconds: int = LOGIN_LOCKOUT_SECONDS,
    ) -> None:
        self._max_attempts = max_attempts
        self._lockout_seconds = lockout_seconds
        self._lock = threading.Lock()
        self._failed_timestamps: dict[str, list[float]] = {}

    def is_locked_out(self, client_key: str = "global") -> tuple[bool, int]:
        """Prüft, ob eine Anmeldung gesperrt ist und liefert verbleibende Sperrsekunden."""
        now = time.monotonic()
        with self._lock:
            recent = self._prune_expired(client_key, now)
            if len(recent) < self._max_attempts:
                return False, 0
            remaining = int(self._lockout_seconds - (now - recent[0])) + 1
            return (remaining > 0), max(0, remaining)

    def record_failure(self, client_key: str = "global") -> None:
        """Zeichnet einen fehlgeschlagenen Anmeldeversuch auf."""
        now = time.monotonic()
        with self._lock:
            recent = self._prune_expired(client_key, now)
            recent.append(now)
            self._failed_timestamps[client_key] = recent

    def reset(self, client_key: str = "global") -> None:
        """Setzt den Fehlversuchszähler nach erfolgreicher Anmeldung zurück."""
        with self._lock:
            self._failed_timestamps.pop(client_key, None)

    def _prune_expired(self, client_key: str, now: float) -> list[float]:
        cutoff = now - self._lockout_seconds
        entries = [ts for ts in self._failed_timestamps.get(client_key, []) if ts >= cutoff]
        self._failed_timestamps[client_key] = entries
        return entries


