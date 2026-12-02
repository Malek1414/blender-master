# SPDX-FileCopyrightText: 2026 Blender Master contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Which API service a connection talks to, and the one loopback exception to HTTPS. No bpy.

Blender Master defaults to its local server (blender_master.local_server), which
runs on this computer and speaks the same REST API as the Scenario cloud. Every
transport keeps its HTTPS-only rule for remote hosts; plain HTTP is accepted only
for a loopback address, never for a hostname that merely resolves to one.
"""

from urllib.parse import urlsplit

CLOUD_API_URL = "https://api.cloud.scenario.com/v1"
LOCAL_HOST = "127.0.0.1"
LOCAL_PORT = 8790
LOCAL_API_URL = f"http://{LOCAL_HOST}:{LOCAL_PORT}/v1"
# The key pair the local server accepts. It is not a secret: the server binds to
# loopback and spends nothing. It exists so the shared credential code stays unchanged.
LOCAL_KEY = "local"
LOCAL_SECRET = "blender-master-local"

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def is_loopback_http(url):
    """True for an http URL whose host is a loopback literal, without credentials."""
    try:
        parts = urlsplit(url)
        return (
            isinstance(url, str)
            and parts.scheme == "http"
            and parts.hostname in LOOPBACK_HOSTS
            and parts.username is None
            and parts.password is None
            and parts.port not in (None, 0)
        )
    except (TypeError, ValueError, AttributeError):
        return False


def secure_or_loopback(url):
    """The scheme rule every API, asset and storage URL must pass."""
    try:
        parts = urlsplit(url)
    except (TypeError, ValueError, AttributeError):
        return False
    if parts.scheme == "https":
        return bool(parts.hostname)
    return is_loopback_http(url)


def loopback_netloc(url):
    """`host:port` of a loopback http URL, else None."""
    if not is_loopback_http(url):
        return None
    parts = urlsplit(url)
    return parts.netloc


def local_api_url(port=LOCAL_PORT):
    return f"http://{LOCAL_HOST}:{int(port)}/v1"
