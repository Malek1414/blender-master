# SPDX-FileCopyrightText: 2026 Blender Master contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""The loopback exception to HTTPS that lets the addon use its local server."""

import http.client
import ssl

import pytest

from blender_master.core import config
from blender_master.core.api import assets, endpoints
from blender_master.core.api.errors import ScenarioError
from blender_master.core.api.sdk_adapter import Credentials, SDKAdapter
from blender_master.core.jobs.store import JobScope
from blender_master.core.jobs.transfers import StoragePolicy, TransferError
from blender_master.core.jobs.upload_transfers import S3UploadPolicy


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1:8790/v1", "http://[::1]:8790/v1", "http://localhost:9000/v1"],
)
def test_loopback_http_is_accepted(url):
    assert endpoints.is_loopback_http(url)
    assert endpoints.secure_or_loopback(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com:8790/v1",
        "http://127.0.0.1.nip.io:8790/v1",
        "http://user:pw@127.0.0.1:8790/v1",
        "http://127.0.0.1/v1",
        "ftp://127.0.0.1:21/",
        "",
        None,
    ],
)
def test_other_plain_http_is_refused(url):
    assert not endpoints.is_loopback_http(url)
    assert not endpoints.secure_or_loopback(url)


def test_https_stays_accepted():
    assert endpoints.secure_or_loopback("https://api.cloud.scenario.com/v1")


def test_local_api_url_uses_the_port():
    assert endpoints.local_api_url(9100) == "http://127.0.0.1:9100/v1"
    assert endpoints.LOCAL_API_URL == "http://127.0.0.1:8790/v1"


def test_local_credentials_are_a_fixed_pair_bound_to_the_port():
    first = config.resolve_credentials("ignored", "ignored", source="LOCAL", local_port=8790)
    moved = config.resolve_credentials("", "", source="LOCAL", local_port=9100)
    assert first.valid and not first.browser
    assert first.key == "local-8790" and first.secret == endpoints.LOCAL_SECRET
    assert first != moved
    header = Credentials(first.key, first.secret).authorization()
    assert header.startswith("Basic ")


def test_adapter_accepts_the_local_server_and_still_refuses_remote_http():
    creds = Credentials("local-8790", endpoints.LOCAL_SECRET)
    adapter = SDKAdapter(creds, online=lambda: True, base_url=endpoints.LOCAL_API_URL)
    try:
        assert adapter.base_url == endpoints.LOCAL_API_URL
    finally:
        adapter.close()
    with pytest.raises(ValueError):
        SDKAdapter(creds, online=lambda: True, base_url="http://example.com/v1")


def test_job_scope_accepts_loopback_only():
    assert JobScope(endpoints.LOCAL_API_URL, "local").service == endpoints.LOCAL_API_URL
    with pytest.raises(ValueError):
        JobScope("http://example.com/v1", "local")


def test_asset_downloads_accept_loopback_files(tmp_path):
    assets._check_url("http://127.0.0.1:8790/files/asset_x/image.png")
    with pytest.raises(ScenarioError):
        assets._check_url("http://example.com/files/asset_x/image.png")


def policy(**kwargs):
    return StoragePolicy(frozenset({"cdn.cloud.scenario.com"}), **kwargs)


def test_storage_policy_allows_only_configured_loopback_origins():
    local = policy(loopback=frozenset({"127.0.0.1:8790"}))
    assert local.destination("http://127.0.0.1:8790/files/a/b.png?x=1") == (
        "127.0.0.1:8790",
        "/files/a/b.png?x=1",
    )
    for url in (
        "http://127.0.0.1:8791/files/a/b.png",
        "http://localhost:8790/files/a/b.png",
        "http://cdn.cloud.scenario.com/a.png",
    ):
        with pytest.raises(TransferError):
            local.destination(url)
    with pytest.raises(TransferError):
        policy().destination("http://127.0.0.1:8790/files/a/b.png")
    assert policy().destination("https://cdn.cloud.scenario.com/a.png")[0] == (
        "cdn.cloud.scenario.com"
    )


@pytest.mark.parametrize(
    "origin", ["localhost:8790", "127.0.0.1", "127.0.0.1:0", "127.0.0.1:080", "10.0.0.1:80"]
)
def test_storage_policy_rejects_loose_loopback_origins(origin):
    with pytest.raises(ValueError):
        policy(loopback=frozenset({origin}))


def test_connections_use_plain_http_only_for_loopback():
    local = policy(loopback=frozenset({"127.0.0.1:8790"}))
    context = ssl.create_default_context()
    plain = local.connection("127.0.0.1:8790", timeout=1, context=context)
    secure = local.connection("cdn.cloud.scenario.com", timeout=1, context=context)
    assert type(plain) is http.client.HTTPConnection
    assert isinstance(secure, http.client.HTTPSConnection)


def test_upload_policy_carries_the_loopback_origin():
    uploads = S3UploadPolicy(loopback=frozenset({"127.0.0.1:8790"}))
    assert uploads.destination("http://127.0.0.1:8790/uploads/u/1")[0] == "127.0.0.1:8790"
    with pytest.raises(TransferError):
        S3UploadPolicy().destination("http://127.0.0.1:8790/uploads/u/1")
