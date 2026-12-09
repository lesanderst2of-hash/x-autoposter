"""Bounded HTTP transport. Mutations are never retried by this layer."""

import json
import http.client
import random
import socket
import ssl
import time
import urllib.error
import urllib.request
from functools import partial
from datetime import datetime
from email.utils import parsedate_to_datetime

from .security import OutboundPolicyError, public_addresses, public_url


class RemoteError(Exception):
    def __init__(self, message, status=0, retry_after=0, *, kind=None):
        super().__init__(message)
        self.safe_message = message
        self.status = status
        self.retry_after = retry_after
        self.kind = kind


class LocalProxyError(OSError):
    def __init__(self, code):
        super().__init__("Local OpenAI proxy operation failed")
        self.code = code


def proxy_port(value):
    if type(value) is not int or not 1 <= value <= 65535:
        raise LocalProxyError("proxy_settings_invalid")
    return value


def network_error_kind(error):
    """Classify types only: exception text may contain credentials or remote data."""
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, LocalProxyError):
        return reason.code
    if isinstance(reason, ssl.SSLCertVerificationError):
        return "tls_certificate"
    if isinstance(reason, ssl.SSLError):
        return "tls_handshake"
    if isinstance(reason, socket.gaierror):
        return "dns_failed"
    if isinstance(reason, TimeoutError):
        return "network_timeout"
    if isinstance(reason, ConnectionRefusedError):
        return "connection_refused"
    if isinstance(reason, http.client.HTTPException):
        return "http_protocol"
    return "network_unconfirmed"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class PublicHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        if self._tunnel_host or self.port != 443:
            raise ValueError("Proxies and non-standard ports prohibited")
        # Resolve once per attempt; connect directly to that validated sockaddr.
        addresses = public_addresses(self.host, self.port)
        last = None
        deadline = time.monotonic() + self.timeout
        for family, kind, protocol, _, address in addresses:
            sock = socket.socket(family, kind, protocol)
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Public connection deadline reached")
                sock.settimeout(remaining)
                sock.connect(address)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                return
            except ssl.SSLCertVerificationError:
                sock.close()
                raise
            except OSError as ex:
                sock.close()
                last = ex
        raise last or OSError("No usable public address")


class LocalAPIProxyConnection(http.client.HTTPSConnection):
    """A concrete subclass supplies one fixed official API target; no generic proxy."""

    API_HOST = None

    def __init__(self, host, *, proxy_port_value, **kwargs):
        if self.API_HOST not in ("api.openai.com", "api.buffer.com") or host not in (
                self.API_HOST, self.API_HOST + ":443"):
            raise LocalProxyError("proxy_settings_invalid")
        self.local_port = proxy_port(proxy_port_value)
        super().__init__(host, **kwargs)
        self.set_tunnel(self.API_HOST, 443)

    def connect(self):
        if (self.host, self.port, self._tunnel_host, self._tunnel_port) != (
            self.API_HOST, 443, self.API_HOST, 443,
        ) or any(name.lower() != "host" or value != self.API_HOST + ":443"
                 for name, value in self._tunnel_headers.items()):
            raise LocalProxyError("proxy_settings_invalid")
        if not self._context.check_hostname or self._context.verify_mode != ssl.CERT_REQUIRED:
            raise LocalProxyError("proxy_settings_invalid")
        deadline = time.monotonic() + self.timeout
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock = sock
        try:
            sock.settimeout(self.timeout)
            try:
                sock.connect(("127.0.0.1", self.local_port))
            except OSError:
                raise LocalProxyError("proxy_unreachable") from None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Local tunnel deadline reached")
            sock.settimeout(remaining)
            try:
                self._tunnel()  # No Authorization or Proxy-Authorization in plaintext CONNECT.
            except (OSError, http.client.HTTPException):
                raise LocalProxyError("proxy_tunnel_failed") from None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Local tunnel deadline reached")
            sock.settimeout(remaining)
            self.sock = self._context.wrap_socket(sock, server_hostname=self.API_HOST)
        except BaseException:
            sock.close()
            self.sock = None
            raise


class LocalOpenAIProxyConnection(LocalAPIProxyConnection):
    API_HOST = "api.openai.com"


class LocalBufferProxyConnection(LocalAPIProxyConnection):
    API_HOST = "api.buffer.com"


class PublicHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, openai_proxy_port=None, buffer_proxy_port=None):
        super().__init__()
        self.openai_proxy_port = openai_proxy_port
        self.buffer_proxy_port = buffer_proxy_port

    def https_open(self, req):
        if self.openai_proxy_port and req.host in ("api.openai.com", "api.openai.com:443"):
            return self.do_open(
                partial(LocalOpenAIProxyConnection, proxy_port_value=self.openai_proxy_port),
                req, context=self._context,
            )
        if self.buffer_proxy_port and req.host in ("api.buffer.com", "api.buffer.com:443"):
            return self.do_open(
                partial(LocalBufferProxyConnection, proxy_port_value=self.buffer_proxy_port),
                req, context=self._context,
            )
        return self.do_open(PublicHTTPSConnection, req, context=self._context)


class HTTP:
    def __init__(self, timeout=25, sleep=time.sleep, max_bytes=2_000_000, *, openai_proxy_port=None,
                 buffer_proxy_port=None):
        self.timeout, self.sleep, self.max_bytes = timeout, sleep, max_bytes
        self.openai_proxy_port = None if openai_proxy_port is None else proxy_port(openai_proxy_port)
        self.buffer_proxy_port = None if buffer_proxy_port is None else proxy_port(buffer_proxy_port)
        # Feeds never inherit proxies. The optional Buffer tunnel is separately scoped;
        # existing OpenAI-only transports still use a direct Buffer connection.
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), PublicHTTPSHandler(self.openai_proxy_port, self.buffer_proxy_port), NoRedirect()
        )

    def request(self, url, *, payload=None, headers=None, safe_read=False, attempts=3):
        public_url(url)
        if type(attempts) is not int or not 1 <= attempts <= 3:
            raise ValueError("Read attempts must be 1..3")
        h = {"User-Agent": "XAutoposter/1.3 (RSS reader)", **(headers or {})}
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
        if data is not None:
            h["Content-Type"] = "application/json"
        # Safe GraphQL queries may use POST. All side-effecting requests have ONE attempt.
        tries = attempts if safe_read else 1
        for attempt in range(tries):
            try:
                req = urllib.request.Request(url, data=data, headers=h)
                with self.opener.open(req, timeout=self.timeout) as r:
                    body = r.read(self.max_bytes + 1)
                    if len(body) > self.max_bytes:
                        raise RemoteError("response exceeds size limit", kind="response_size_limit")
                    return body, r.headers
            except urllib.error.HTTPError as ex:
                retry = self.retry_seconds((ex.headers or {}).get("Retry-After", "0"))
                error = RemoteError("HTTP request rejected", ex.code, retry)
                if safe_read and ex.code in (429, 500, 502, 503, 504) and attempt + 1 < tries:
                    delay = retry or 2**attempt + random.random()
                    if delay <= 30:
                        self.sleep(delay)
                        continue
                raise error from None
            except OutboundPolicyError as ex:
                raise RemoteError("outbound address policy rejected", kind=ex.code) from None
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as ex:
                kind = network_error_kind(ex)
                if safe_read and kind != "tls_certificate" and attempt + 1 < tries:
                    self.sleep(2**attempt + random.random())
                    continue
                raise RemoteError("transport result unknown", kind=kind) from None
        raise RemoteError("request attempts exhausted")

    @staticmethod
    def retry_seconds(value):
        try:
            return max(0, int(value))
        except (ValueError, TypeError):
            try:
                dt = parsedate_to_datetime(value)
                return max(0, int((dt - datetime.now(dt.tzinfo)).total_seconds()))
            except (ValueError, TypeError):
                return 0

    def json(self, url, **kwargs):
        body, headers = self.request(url, **kwargs)
        try:
            return json.loads(body), headers
        except (ValueError, UnicodeError):
            raise RemoteError("invalid JSON response; result unknown", kind="invalid_json") from None
