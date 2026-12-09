"""Explicit X reader credentials; no browser extraction or general .env reads."""

import os
import re
import stat
from pathlib import Path

from .security import atomic_write, local_file_lock

FIELDS = ("TWITTER_AUTH_TOKEN", "TWITTER_CT0")
VALUE = re.compile(r"[A-Za-z0-9_-]{8,512}")


def validate_credentials(values):
    if (not isinstance(values, dict) or set(values) != set(FIELDS)
            or any(not isinstance(v, str) or not VALUE.fullmatch(v) for v in values.values())):
        raise ValueError("Invalid explicit X reader credentials")
    return dict(values)


def credential_path(root):
    root = Path(root).absolute()
    path = root / ".x-reader.env"
    if root.is_symlink() or path.is_symlink() or any(parent.is_symlink() for parent in root.parents):
        raise ValueError("Unsafe X reader credential location")
    return path


def read_credentials(root, environ=None):
    """Read only two explicit fields. Missing credentials do not trigger discovery."""
    environ = os.environ if environ is None else environ
    supplied = {name: environ[name] for name in FIELDS if name in environ}
    if supplied:
        return validate_credentials(supplied)
    path = credential_path(root)
    if not path.exists():
        return {}
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "r", encoding="utf-8") as file:
        info = os.fstat(file.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_size > 2048
                or os.name != "nt" and (info.st_mode & 0o077 or info.st_uid != os.getuid())):
            raise ValueError("X reader credential file must be private")
        values = {}
        for line in file.read(2049).splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            key, separator, value = line.partition("=")
            if not separator or key not in FIELDS or key in values:
                raise ValueError("Invalid X reader credential file")
            values[key] = value
    return validate_credentials(values)


def save_credentials(root, values):
    """Human setup only: private atomic replacement, no network or config change."""
    values = validate_credentials(values)
    path = credential_path(root)
    with local_file_lock(str(path) + ".lock") as acquired:
        if not acquired:
            raise ValueError("X reader credential setup is already active")
        atomic_write(path, "".join(name + "=" + values[name] + "\n" for name in FIELDS), mode=0o600)
