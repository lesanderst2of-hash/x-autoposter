"""Mac's enabled local HTTPS proxy, independently scoped to fixed official API hosts."""

import os
import re
import subprocess
import sys

from .transport import HTTP, LocalProxyError, proxy_port


def macos_proxy_port():
    try:
        result = subprocess.run(
            ["/usr/sbin/scutil", "--proxy"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=2, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise LocalProxyError("proxy_detection_failed") from None
    if result.returncode or len(result.stdout) > 32000:
        raise LocalProxyError("proxy_detection_failed")
    fields = {}
    for line in result.stdout.splitlines():
        match = re.fullmatch(r"\s*(HTTPSEnable|HTTPSProxy|HTTPSPort)\s*:\s*(\S+)\s*", line)
        if match:
            name, value = match.groups()
            if name in fields:
                raise LocalProxyError("proxy_settings_invalid")
            fields[name] = value
    if fields.get("HTTPSEnable", "0") == "0":
        return None
    if fields.get("HTTPSEnable") != "1" or fields.get("HTTPSProxy") != "127.0.0.1":
        raise LocalProxyError("proxy_settings_invalid")
    if not re.fullmatch(r"[0-9]{1,5}", fields.get("HTTPSPort", "")):
        raise LocalProxyError("proxy_settings_invalid")
    return proxy_port(int(fields["HTTPSPort"]))


def openai_http(*, timeout=25, local_port=None, direct=False):
    cloud = os.environ.get("GITHUB_ACTIONS", "").lower() == "true"
    if cloud and local_port is not None:
        raise LocalProxyError("proxy_cloud_not_allowed")
    if direct and local_port is not None:
        raise LocalProxyError("proxy_settings_invalid")
    port = None
    if not direct and not cloud:
        port = proxy_port(local_port) if local_port is not None else (
            macos_proxy_port() if sys.platform == "darwin" else None
        )
    return HTTP(timeout=timeout, openai_proxy_port=port)


def route_info(http):
    if not isinstance(http, HTTP):
        return {"mode": "injected_test_transport"}
    return {
        "mode": "local_http_proxy" if http.openai_proxy_port else "direct",
        "proxy_host": "127.0.0.1" if http.openai_proxy_port else None,
        "proxy_port": http.openai_proxy_port,
        "destination": "api.openai.com:443",
        "tls_verification": True,
        "automatic_direct_fallback": False,
    }


def buffer_http(*, timeout=25, local_port=None, direct=False):
    """The Buffer onboarding/smoke flow only; no RSS, OpenAI or arbitrary proxy target."""
    cloud = os.environ.get("GITHUB_ACTIONS", "").lower() == "true"
    if cloud and local_port is not None:
        raise LocalProxyError("proxy_cloud_not_allowed")
    if direct and local_port is not None:
        raise LocalProxyError("proxy_settings_invalid")
    port = None
    if not direct and not cloud:
        port = proxy_port(local_port) if local_port is not None else (
            macos_proxy_port() if sys.platform == "darwin" else None
        )
    return HTTP(timeout=timeout, buffer_proxy_port=port)


def buffer_route_info(http):
    if not isinstance(http, HTTP):
        return {"mode": "injected_test_transport"}
    return {"mode": "local_http_proxy" if http.buffer_proxy_port else "direct",
            "destination": "api.buffer.com:443", "tls_verification": True,
            "automatic_direct_fallback": False}
