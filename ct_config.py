"""App settings and key storage (macOS Keychain via the built-in `security` tool)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import asdict, dataclass, field

APP_NAME = "CT Transfer"
KEYCHAIN_SERVICE = "CT Transfer"


def config_dir() -> str:
    if sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
    path = os.path.join(base, APP_NAME)
    os.makedirs(path, exist_ok=True)
    return path


def _write_private(path: str, data: dict):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


@dataclass
class AppSettings:
    download_dir: str = field(default_factory=lambda: os.path.expanduser("~/Downloads"))
    threads: int = 4
    max_active: int = 2
    verify: bool = True
    auto_resume: bool = True
    servers: list = field(default_factory=list)
    last_server: str = ""

    @classmethod
    def load(cls) -> "AppSettings":
        s = cls()
        try:
            with open(os.path.join(config_dir(), "settings.json"), encoding="utf-8") as f:
                for k, v in json.load(f).items():
                    if hasattr(s, k):
                        setattr(s, k, v)
        except (OSError, ValueError):
            pass
        return s

    def save(self):
        _write_private(os.path.join(config_dir(), "settings.json"), asdict(self))


class KeyStore:
    """Stores one AES key per server URL. Keychain on macOS, 0600 JSON file elsewhere."""

    def __init__(self):
        self._mac = sys.platform == "darwin"
        self._file = os.path.join(config_dir(), "keys.json")

    def get(self, url: str) -> str | None:
        if self._mac:
            r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE,
                                "-a", url, "-w"], capture_output=True, text=True)
            if r.returncode != 0:
                return None
            return r.stdout.strip() or None
        return self._read_file().get(url)

    def set(self, url: str, key: str):
        if self._mac:
            r = subprocess.run(["security", "add-generic-password", "-U", "-s", KEYCHAIN_SERVICE,
                                "-a", url, "-l", f"{APP_NAME} – {url}", "-w", key],
                               capture_output=True, text=True)
            if r.returncode != 0:
                raise RuntimeError(f"Keychain error: {r.stderr.strip()}")
            return
        data = self._read_file()
        data[url] = key
        _write_private(self._file, data)

    def delete(self, url: str):
        if self._mac:
            subprocess.run(["security", "delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", url],
                           capture_output=True)
            return
        data = self._read_file()
        if data.pop(url, None) is not None:
            _write_private(self._file, data)

    def _read_file(self) -> dict:
        try:
            with open(self._file, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}
