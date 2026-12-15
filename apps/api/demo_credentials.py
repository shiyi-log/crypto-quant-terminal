"""Local-only storage for Binance Demo credentials.

The API key and secret are kept in the macOS login Keychain.  They are never
written to the repository, a TOML file, an environment file, or an API
response.  On non-macOS hosts the store is unavailable and fails closed.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from dataclasses import dataclass, field


SERVICE = "quant-terminal/binance-demo"
ACCOUNT = "quant-terminal"


class DemoCredentialStoreError(RuntimeError):
    """Raised when the local secure credential store cannot be used."""

    def __init__(self, code: str, *, missing: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.missing = missing


@dataclass(frozen=True, slots=True)
class DemoCredentials:
    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)

    @property
    def submission_marker(self) -> str:
        """Bind the local opt-in to this Demo credential pair."""
        return hashlib.sha256(
            f"binance-usdm-demo-orders\0{self.api_key}\0{self.api_secret}".encode()
        ).hexdigest()


class DemoCredentialStore:
    """Read and write two Keychain entries without exposing their values."""

    def __init__(self, *, service: str = SERVICE, account: str = ACCOUNT) -> None:
        self.service = service
        self.account = account

    @property
    def available(self) -> bool:
        return os.name == "posix" and os.uname().sysname == "Darwin"

    def _run(self, args: list[str], *, stdin: str | None = None) -> str:
        if not self.available:
            raise DemoCredentialStoreError("macos_keychain_unavailable")
        try:
            result = subprocess.run(
                ["/usr/bin/security", *args],
                check=False,
                capture_output=True,
                text=True,
                input=stdin,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise DemoCredentialStoreError("keychain_operation_failed") from exc
        if result.returncode != 0:
            # A missing generic password is the only expected non-zero read.
            missing = "could not be found" in result.stderr.lower()
            raise DemoCredentialStoreError("keychain_item_missing" if missing else "keychain_operation_failed", missing=missing)
        return result.stdout.strip()

    def _read(self, name: str) -> str | None:
        if not self.available:
            raise DemoCredentialStoreError("macos_keychain_unavailable")
        try:
            value = self._run(
                ["find-generic-password", "-a", f"{self.account}:{name}", "-s", self.service, "-w"]
            )
        except DemoCredentialStoreError as exc:
            # `security` uses a non-zero exit code for a missing item.  Do not
            # expose stderr because it can contain Keychain diagnostics.
            if exc.missing:
                return None
            raise
        return value or None

    def load(self) -> DemoCredentials | None:
        api_key = self._read("api-key")
        api_secret = self._read("api-secret")
        if api_key is None and api_secret is None:
            return None
        if not api_key or not api_secret:
            raise DemoCredentialStoreError("incomplete_demo_credentials")
        return DemoCredentials(api_key=api_key, api_secret=api_secret)

    def save(self, api_key: str, api_secret: str) -> None:
        if not api_key.strip() or not api_secret.strip():
            raise ValueError("api_key_and_api_secret_required")
        values = (("api-key", api_key.strip()), ("api-secret", api_secret.strip()))
        if not self.available:
            raise DemoCredentialStoreError("macos_keychain_unavailable")
        for name, value in values:
            self._run(
                [
                    "add-generic-password",
                    "-a",
                    f"{self.account}:{name}",
                    "-s",
                    self.service,
                    "-U",
                    "-w",
                ],
                # `security -w` prompts twice. The secret stays in stdin and
                # never appears in the command arguments or API response.
                stdin=value + "\n" + value + "\n",
            )

    def load_account_read_enabled(self) -> bool | None:
        """Return the persisted read switch, or None for legacy entries."""
        value = self._read("account-read-enabled")
        if value is None:
            return None
        if value not in {"0", "1"}:
            raise DemoCredentialStoreError("invalid_account_read_marker")
        return value == "1"

    def save_account_read_enabled(self, enabled: bool) -> None:
        self._save_marker("account-read-enabled", "1" if enabled else "0")

    def submission_enabled(self, credentials: DemoCredentials) -> bool:
        return self._read("order-submission-enabled") == credentials.submission_marker

    def save_submission_permission(self, credentials: DemoCredentials | None) -> None:
        value = credentials.submission_marker if credentials is not None else "0"
        self._save_marker("order-submission-enabled", value)
        if self._read("order-submission-enabled") != value:
            raise DemoCredentialStoreError("submission_marker_not_saved")

    def _save_marker(self, name: str, value: str) -> None:
        if not self.available:
            raise DemoCredentialStoreError("macos_keychain_unavailable")
        self._run(
            [
                "add-generic-password",
                "-a",
                f"{self.account}:{name}",
                "-s",
                self.service,
                "-U",
                "-w",
            ],
            stdin=value + "\n" + value + "\n",
        )

    def delete(self) -> None:
        if not self.available:
            raise DemoCredentialStoreError("macos_keychain_unavailable")
        for name in ("order-submission-enabled", "api-key", "api-secret", "account-read-enabled"):
            try:
                self._run(
                    ["delete-generic-password", "-a", f"{self.account}:{name}", "-s", self.service]
                )
            except DemoCredentialStoreError as exc:
                if not exc.missing:
                    raise

    def status(self) -> dict[str, object]:
        credentials = self.load()
        if credentials is None:
            return {
                "available": True,
                "storage": "keychain" if self.available else "process_memory",
                "configured": False,
                "api_key_hint": None,
            }
        digest = hashlib.sha256(credentials.api_key.encode("utf-8")).hexdigest()[:12]
        key = credentials.api_key
        hint = f"{key[:4]}…{key[-4:]}" if len(key) >= 8 else f"sha256:{digest}"
        return {
            "available": True,
            "storage": "keychain" if self.available else "process_memory",
            "configured": True,
            "api_key_hint": hint,
        }


__all__ = ["DemoCredentialStore", "DemoCredentialStoreError", "DemoCredentials"]
