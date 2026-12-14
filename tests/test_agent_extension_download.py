"""The Avora Chrome extension, downloaded from inside Avora.

It used to zip a sibling folder that never made it into the production image,
so the download answered 404 there. It now ships inside the repo.
"""

from __future__ import annotations

import io
import json
import pathlib
import zipfile

import pytest
from httpx import AsyncClient

from app.core.config import Settings
from app.services.agent_extension import ExtensionUnavailable, package
from tests.conftest import _Seed, auth_headers

_URL = "/api/v1/agent/extension"


async def test_signed_out_gets_nothing(client: AsyncClient) -> None:
    assert (await client.get(_URL)).status_code == 401


async def test_an_employee_downloads_the_bundled_extension(
    client: AsyncClient, settings: Settings, seed: _Seed
) -> None:
    res = await client.get(_URL, headers=auth_headers(settings, seed.report))

    assert res.status_code == 200, res.text
    assert 'filename="avora-extension.zip"' in res.headers["content-disposition"]
    names = zipfile.ZipFile(io.BytesIO(res.content)).namelist()
    manifest = json.loads(zipfile.ZipFile(io.BytesIO(res.content)).read("manifest.json"))
    assert manifest["name"] == "Avora"
    # The agent's all-sites access must stay optional, never asked at install.
    assert "http://*/*" not in manifest["host_permissions"]
    assert "https://*/*" in manifest["optional_host_permissions"]
    assert "agent/page.js" in names
    assert not any(n.endswith(".map") for n in names)


def test_source_maps_and_secrets_are_left_out(tmp_path: pathlib.Path) -> None:
    (tmp_path / "manifest.json").write_text("{}")
    (tmp_path / "app.js").write_text("x")
    (tmp_path / "app.js.map").write_text("{}")
    (tmp_path / ".env").write_text("SECRET=1")

    names = zipfile.ZipFile(io.BytesIO(package(str(tmp_path)))).namelist()
    assert sorted(names) == ["app.js", "manifest.json"]


def test_a_missing_build_is_refused_not_zipped_empty(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ExtensionUnavailable):
        package(str(tmp_path))
