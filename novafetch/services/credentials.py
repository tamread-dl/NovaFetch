"""Credential storage policy (Stage 7).

Passwords are **never** written to the settings JSON or the SQLite
database. The one credential NovaFetch persists — the global proxy
password — goes to the operating system's credential store via the
optional ``keyring`` package (Windows Credential Manager on
Windows, Secret Service / Keychain elsewhere). When ``keyring`` is
missing or has no usable backend, the password is kept in memory
for the session only and the UI says so plainly.

Per-download HTTP-auth passwords and custom-proxy passwords follow
the existing headers/cookies policy: memory only, for that one
download, never persisted anywhere.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

SERVICE_NAME = "NovaFetch"
#: Keyring account name for the global proxy password.
PROXY_PASSWORD_ACCOUNT = "proxy-password"

SESSION_ONLY_WARNING = (
    "⚠ The 'keyring' package / OS credential store is unavailable, "
    "so this password is kept in memory for this session only and "
    "must be re-entered after restarting NovaFetch. It is never "
    "written to disk in plaintext. Install it with: "
    'pip install "novafetch[credentials]"'
)


def _load_keyring():
    """The keyring module if importable *and* backed by a real store.

    ``keyring`` ships a fail/null backend when no OS store exists;
    treating that as available would silently lose passwords, so it
    counts as unavailable (session-only path instead).
    """
    try:
        import keyring
        from keyring.backends import fail as fail_backend
    except Exception:
        return None
    try:
        backend = keyring.get_keyring()
    except Exception:
        return None
    if isinstance(backend, fail_backend.Keyring):
        return None
    # keyring's chainer with no viable backend behaves like fail.
    if type(backend).__name__ in ("ChainerBackend",) and not getattr(
        backend, "backends", None
    ):
        return None
    return keyring


class CredentialStore:
    """Get/set/delete secrets via keyring, else session memory.

    ``backend`` is injectable for tests: an object with
    ``get_password(service, account)`` / ``set_password(...)`` /
    ``delete_password(...)`` (the keyring API), or ``None`` to force
    the session-only path. The default (``"auto"``) probes keyring.
    """

    def __init__(self, backend: object = "auto") -> None:
        self._session: dict[tuple[str, str], str] = {}
        if backend == "auto":
            self._backend = _load_keyring()
        else:
            self._backend = backend

    @property
    def is_persistent(self) -> bool:
        """True when secrets survive restart (OS credential store)."""
        return self._backend is not None

    def get(self, account: str) -> str:
        if self._backend is not None:
            try:
                return self._backend.get_password(  # type: ignore[attr-defined]
                    SERVICE_NAME, account
                ) or ""
            except Exception:
                logger.exception("credential store read failed")
                return ""
        return self._session.get((SERVICE_NAME, account), "")

    def set(self, account: str, password: str) -> None:
        if not password:
            self.delete(account)
            return
        if self._backend is not None:
            try:
                self._backend.set_password(  # type: ignore[attr-defined]
                    SERVICE_NAME, account, password
                )
                return
            except Exception:
                logger.exception(
                    "credential store write failed; keeping session-only"
                )
                self._backend = None
        self._session[(SERVICE_NAME, account)] = password

    def delete(self, account: str) -> None:
        self._session.pop((SERVICE_NAME, account), None)
        if self._backend is not None:
            try:
                self._backend.delete_password(  # type: ignore[attr-defined]
                    SERVICE_NAME, account
                )
            except Exception:
                pass  # already absent is the common case
