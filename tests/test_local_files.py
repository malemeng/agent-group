"""Local chat file boundaries. No real Explorer launch or live database."""
import os
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from agent_group.api import create_app
from agent_group.config import AppSettings
from agent_group.models import GroupCreate


@pytest.fixture
def local(tmp_path):
    app = create_app(AppSettings(data_dir=tmp_path / "data", web_dir=tmp_path / "web"), adapters={})
    app.state.scheduler.probe_all = AsyncMock(return_value=[])
    root = tmp_path / "聊天 空格"
    root.mkdir()
    with TestClient(app, base_url="http://127.0.0.1:8788", client=("127.0.0.1", 5000)) as client:
        group = app.state.store.create_group(GroupCreate(name="local", workspace_path=str(root)))
        yield client, root, group.id


def media(c, path, **kwargs):
    return c.get("/api/local/media", params={"path": str(path)}, **kwargs)


@pytest.mark.parametrize("ext,mime", [("png", "png"), ("jpg", "jpeg"), ("jpeg", "jpeg"),
                                       ("gif", "gif"), ("webp", "webp")])
def test_media(local, ext, mime):
    c, root, _ = local
    f = root / f"白龙 #1.{ext}"
    Image.new("RGB", (8, 8)).save(f)
    for path in (f, f.as_uri()):
        r = media(c, path)
        assert r.status_code == 200, r.text
        assert r.content == f.read_bytes() and r.headers["content-type"] == "image/" + mime
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["cross-origin-resource-policy"] == "same-origin"


@pytest.mark.skipif(os.name != "nt", reason="Explorer")
def test_reveal(local):
    c, root, gid = local
    f = root / "hello & (1).txt"
    f.write_text("hello")
    other = root.parent / "sibling.png"
    Image.new("RGB", (4, 4)).save(other)
    assert media(c, other).status_code == 403
    att = c.app.state.files.ingest_local_ref(gid, str(other))
    c.app.state.store.create_attachment(att)
    assert media(c, other).status_code == 200
    assert media(c, root.parent / "outside.png").status_code == 403
    for body, arg in (({"path": f.as_uri() + "#L10-L20"}, "/select," + str(f)),
                      ({"path": str(root)}, str(root)), ({"att_id": att.id}, "/select," + str(other))):
        with patch.object(subprocess, "Popen") as launch:
            response = c.post("/api/local/reveal", json=body)
            assert response.json() == {"ok": True}, response.text
            launch.assert_called_once_with([str(Path(os.environ["SystemRoot"]) / "explorer.exe"), arg], shell=False)


def test_invalid_paths(local):
    c, root, _ = local
    with patch.object(subprocess, "Popen") as launch:
        for path in ("../x", str(root) + "/x/../a", str(root) + "/nul\x00.png",
                     root.as_uri() + "/%2e%2e/outside.png", root.as_uri() + "/x%00.png",
                     "file://server/share/x", "//server/share", "file:////server/share",
                     "file:///C:/a:stream", "javascript:alert(1)", str(root) + "-sibling/x"):
            assert c.post("/api/local/reveal", json={"path": path}).status_code == 403, path
            assert media(c, path).status_code == 403, path
        assert c.post("/api/local/reveal", json={"att_id": "missing"}).status_code == 404
        assert c.post("/api/local/reveal", json={"att_id": "a", "path": str(root)}).status_code == 422
        assert media(c, root / "missing.png").status_code == 404
        for ext in ("exe", "bat", "cmd", "ps1", "vbs", "msi", "svg", "html", "lnk", "png"):
            f = root / ("x." + ext)
            f.write_bytes(b"<html>not an image</html>")
            assert media(c, f).status_code == 415
            assert c.post("/api/local/open", json={"path": str(f)}).status_code in (404, 405)
        launch.assert_not_called()


def test_local_origin_and_data(local):
    c, root, _ = local
    f = c.app.state.settings.data_dir / "preview.png"
    Image.new("RGB", (2, 2)).save(f)
    assert media(c, f, headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200
    for headers in ({"Origin": "https://example.org"}, {"Origin": "null"},
                    {"Host": "example.org"}, {"Sec-Fetch-Site": "cross-site"}):
        assert media(c, f, headers=headers).status_code == 403
        assert c.post("/api/local/reveal", json={"path": str(root)}, headers=headers).status_code == 403
    assert c.post("/api/local/reveal", content=b"{}").status_code == 403
    remote = TestClient(c.app, base_url="http://localhost", client=("192.0.2.1", 1234))
    assert media(remote, f, headers={"X-Forwarded-For": "127.0.0.1"}).status_code == 403


def test_symlink_outside(local):
    c, root, _ = local
    outside = root.parent / "other"
    outside.mkdir()
    Image.new("RGB", (2, 2)).save(outside / "secret.png")
    link = root / "link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(str(exc))
    assert media(c, link / "secret.png").status_code == 403

def test_brain_root(local, monkeypatch):
    c, root, _ = local
    home = root.parent / "fake_home"
    brain = home / ".gemini/antigravity-cli/brain"
    brain.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    img = brain / "龙娘.png"
    Image.new("RGB", (2, 2)).save(img)
    assert media(c, img.as_uri()).status_code == 200
    assert media(c, brain.parent / "hidden.png").status_code == 403
