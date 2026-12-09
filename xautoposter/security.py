"""Outbound address policy, secret screening, and private atomic local writes."""

import errno
import ipaddress
import json
import os
import re
import socket
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

SECRET = re.compile(
    r"(?:sk-(?:proj-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|postgres(?:ql)?://[^/\s]+:[^@\s]+@|"
    r"authorization\s*:\s*bearer\s+\S+)",
    re.I,
)
SECRET_QUERY = {"api_key", "apikey", "access_token", "token", "password", "secret", "key"}


class OutboundPolicyError(ValueError):
    """A fixed diagnostic code, with no address or caller-provided text."""

    def __init__(self, code):
        super().__init__("Public DNS address policy failed")
        self.code = code


@contextmanager
def local_file_lock(path):
    """Nonblocking advisory lock shared by consoles; closing fd releases the lock."""
    path = Path(path)
    if path.is_symlink():
        raise ValueError("Refusing symlink lock file")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags, 0o600), "r+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                if os.fstat(handle.fileno()).st_size == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            acquired = False
        yield acquired


def sensitive(value):
    return bool(SECRET.search(value if isinstance(value, str) else json.dumps(value)))


def redact(value):
    value = str(value)
    for name, secret in os.environ.items():
        if any(k in name.upper() for k in ("KEY", "TOKEN", "PASSWORD", "SECRET", "DATABASE_URL")):
            if len(secret) >= 8:
                value = value.replace(secret, "[REDACTED]")
    value = SECRET.sub("[REDACTED]", value)
    value = re.sub(
        r"(?i)([?&](?:api_key|apikey|token|access_token|password|secret|key)=)[^&\s]+",
        r"\1[REDACTED]",
        value,
    )
    return re.sub(r"[\x00-\x1f\x7f]", " ", value)[:1000]


def public_addresses(host, port=443):
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not addresses:
        raise OutboundPolicyError("dns_empty")
    if len(addresses) > 32:
        raise OutboundPolicyError("dns_result_limit")
    for _, _, _, _, address in addresses:
        ip = ipaddress.ip_address(address[0])
        mapped = getattr(ip, "ipv4_mapped", None)
        if not ip.is_global or (mapped and not mapped.is_global):
            raise OutboundPolicyError("non_public_dns")
    return addresses


def public_url(url, allowed_domains=None, *, resolve=False):
    if not isinstance(url, str) or len(url) > 4096 or re.search(r"[\x00-\x20\x7f\\]", url):
        raise ValueError("Invalid HTTPS address")
    p = urlsplit(url)
    host = (p.hostname or "").lower()
    if p.scheme != "https" or p.username or p.password or p.port not in (None, 443) or not host:
        raise ValueError("Public HTTPS on port 443 required")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if (
            len(host) > 253
            or "." not in host
            or any(
                not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                for part in host.split(".")
            )
        ):
            raise ValueError("Invalid public host name")
    else:
        if not ip.is_global:
            raise ValueError("Non-public network destination prohibited")
    if allowed_domains is not None and not any(
        host == d or host.endswith("." + d) for d in allowed_domains
    ):
        raise ValueError("Source URL outside configured domain allowlist")
    if sensitive(url) or any(k.lower() in SECRET_QUERY for k, _ in parse_qsl(p.query)):
        raise ValueError("Credentials in source URLs prohibited; use token_env")
    if resolve:
        public_addresses(host)
    return host


def atomic_write(path, data, *, mode=0o600):
    """Same-directory replace: a failed write leaves the previous file intact."""
    path = Path(path)
    if path.is_symlink():
        raise ValueError("Symlink writes prohibited")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix="." + path.name + "-", dir=path.parent)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)
