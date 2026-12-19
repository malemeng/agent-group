from __future__ import annotations

import json
import logging
from pathlib import Path
import sys
import urllib.error

import pytest

from agent_group import launcher


class _FakeResponse:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


class _FakeOpener:
    def __init__(self, responses: dict[str, _FakeResponse | Exception]) -> None:
        self._responses = responses
        self.requested_urls: list[str] = []

    def open(self, req, timeout: float = 1.0) -> _FakeResponse:
        url = req.full_url if hasattr(req, "full_url") else str(req)
        self.requested_urls.append(url)
        result = self._responses.get(url)
        if result is None:
            raise urllib.error.URLError("connection refused")
        if isinstance(result, Exception):
            raise result
        return result


def _patch_opener(monkeypatch: pytest.MonkeyPatch, responses: dict[str, _FakeResponse | Exception]) -> _FakeOpener:
    opener = _FakeOpener(responses)
    monkeypatch.setattr(launcher.urllib.request, "build_opener", lambda *_args, **_kwargs: opener)
    return opener


# ── Health probe & reuse ─────────────────────────────────────────────────────


def test_probe_health_accepts_ok_true_and_rejects_other_services(monkeypatch: pytest.MonkeyPatch) -> None:
    opener = _patch_opener(
        monkeypatch,
        {
            "http://127.0.0.1:8787/api/health": _FakeResponse(b'{"ok": true}'),
            "http://127.0.0.1:8788/api/health": _FakeResponse(b'{"ok": false}'),
            "http://127.0.0.1:8789/api/health": _FakeResponse(b'{"status": "alive"}'),
            "http://127.0.0.1:8790/api/health": _FakeResponse(b"not-json"),
            "http://127.0.0.1:8791/api/health": _FakeResponse(b'{"ok": true}', status=500),
            "http://127.0.0.1:8792/api/health": urllib.error.URLError("refused"),
        },
    )

    assert launcher.probe_health("http://127.0.0.1:8787/") is True
    assert launcher.probe_health("http://127.0.0.1:8788") is False
    assert launcher.probe_health("http://127.0.0.1:8789") is False
    assert launcher.probe_health("http://127.0.0.1:8790") is False
    assert launcher.probe_health("http://127.0.0.1:8791") is False
    assert launcher.probe_health("http://127.0.0.1:8792") is False
    assert "http://127.0.0.1:8787/api/health" in opener.requested_urls


def test_find_running_server_url_prefers_saved_port_then_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_path = tmp_path / "launcher_state.json"
    launcher.save_launcher_state(state_path, host="127.0.0.1", port=8790, server_pid=4321, launcher_pid=1234)

    opener = _patch_opener(
        monkeypatch,
        {
            "http://127.0.0.1:8790/api/health": _FakeResponse(b'{"ok": true}'),
            "http://127.0.0.1:8787/api/health": _FakeResponse(b'{"ok": true}'),
        },
    )
    assert launcher.find_running_server_url(state_path) == "http://127.0.0.1:8790"
    assert opener.requested_urls == ["http://127.0.0.1:8790/api/health"]

    # Occupied non-agent-group service on saved port should fall through to healthy default port
    _patch_opener(
        monkeypatch,
        {
            "http://127.0.0.1:8790/api/health": _FakeResponse(b"<html>other app</html>"),
            "http://127.0.0.1:8787/api/health": _FakeResponse(b'{"ok": true}'),
        },
    )
    assert launcher.find_running_server_url(state_path) == "http://127.0.0.1:8787"

    # Neither healthy -> None
    _patch_opener(monkeypatch, {"http://127.0.0.1:8787/api/health": _FakeResponse(b'{"ok": false}')})
    assert launcher.find_running_server_url(state_path) is None


# ── Port fallback ────────────────────────────────────────────────────────────


def test_pick_port_uses_preferred_or_first_free_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launcher, "is_port_free", lambda _host, port: port == 8787)
    assert launcher.pick_port("127.0.0.1") == 8787

    occupied = {8787, 8788, 8789}
    monkeypatch.setattr(launcher, "is_port_free", lambda _host, port: port not in occupied)
    assert launcher.pick_port("127.0.0.1") == 8790

    monkeypatch.setattr(launcher, "is_port_free", lambda _host, _port: False)
    with pytest.raises(RuntimeError, match="无可用端口"):
        launcher.pick_port("127.0.0.1")


# ── launcher_state.json write / read / cleanup ───────────────────────────────


def test_launcher_state_write_read_and_owner_cleanup(tmp_path: Path) -> None:
    state_path = tmp_path / "runtime" / "launcher_state.json"

    assert launcher.load_launcher_state(state_path) is None

    # Corrupt JSON returns None without raising
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("{broken json", encoding="utf-8")
    assert launcher.load_launcher_state(state_path) is None

    launcher.save_launcher_state(
        state_path,
        host="127.0.0.1",
        port=8791,
        server_pid=9999,
        launcher_pid=5555,
    )
    loaded = launcher.load_launcher_state(state_path)
    assert loaded is not None
    assert loaded["pid"] == 5555
    assert loaded["server_pid"] == 9999
    assert loaded["host"] == "127.0.0.1"
    assert loaded["port"] == 8791
    assert loaded["url"] == "http://127.0.0.1:8791"
    assert isinstance(loaded["started_at"], str) and loaded["started_at"]
    assert list(state_path.parent.glob("*.tmp")) == []

    # Different owner PID must not delete the state file
    launcher.remove_launcher_state(state_path, owner_pid=1111)
    assert state_path.is_file()

    # Matching owner PID deletes it
    launcher.remove_launcher_state(state_path, owner_pid=5555)
    assert not state_path.exists()

    # Unconditional removal when owner_pid is None
    launcher.save_launcher_state(state_path, host="127.0.0.1", port=8792, server_pid=123, launcher_pid=456)
    launcher.remove_launcher_state(state_path)
    assert not state_path.exists()


# ── Browser --app= launch & fallback ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("kind", "exe_path"),
    [
        ("edge", Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")),
        ("chrome", Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")),
    ],
)
def test_open_app_window_builds_app_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str, exe_path: Path
) -> None:
    profile_dir = tmp_path / "browser_profile"
    captured: dict[str, object] = {}
    web_opened: list[str] = []

    monkeypatch.setattr(launcher, "discover_app_browser", lambda: (kind, exe_path))
    monkeypatch.setattr(
        launcher.subprocess,
        "Popen",
        lambda cmd, **kwargs: captured.update({"cmd": cmd, "kwargs": kwargs}),
    )
    monkeypatch.setattr(launcher.webbrowser, "open", lambda url: (web_opened.append(url), True)[1])

    assert launcher.open_app_window("http://127.0.0.1:8790", profile_dir, window_size="1200,760") is True
    assert profile_dir.is_dir()
    assert web_opened == []
    assert captured["cmd"] == [
        str(exe_path),
        "--app=http://127.0.0.1:8790",
        "--window-size=1200,760",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
    ]


def test_open_app_window_falls_back_to_webbrowser(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    opened_urls: list[str] = []
    monkeypatch.setattr(launcher, "discover_app_browser", lambda: None)
    monkeypatch.setattr(launcher.webbrowser, "open", lambda url: (opened_urls.append(url), True)[1])

    assert launcher.open_app_window("http://127.0.0.1:8787", tmp_path / "profile") is True
    assert opened_urls == ["http://127.0.0.1:8787"]

    # Also falls back if launching the discovered browser raises an error
    def _boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("cannot execute")

    monkeypatch.setattr(launcher, "discover_app_browser", lambda: ("edge", Path(r"C:\missing\msedge.exe")))
    monkeypatch.setattr(launcher.subprocess, "Popen", _boom)

    assert launcher.open_app_window("http://127.0.0.1:8788", tmp_path / "profile2") is True
    assert opened_urls == ["http://127.0.0.1:8787", "http://127.0.0.1:8788"]


# ── pythonw.exe safety ───────────────────────────────────────────────────────


def test_setup_logging_safe_when_stdout_and_stderr_are_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    log_path = tmp_path / "logs" / "launcher.log"
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    launcher.setup_logging(log_path)
    try:
        launcher.logger.info("启动测试: 无控制台安全")
        launcher.logger.warning("警告测试")
        for handler in launcher.logger.handlers:
            handler.flush()
    finally:
        for handler in list(launcher.logger.handlers):
            launcher.logger.removeHandler(handler)
            handler.close()
        launcher.logger.setLevel(logging.NOTSET)

    content = log_path.read_text(encoding="utf-8")
    assert "INFO 启动测试: 无控制台安全" in content
    assert "WARNING 警告测试" in content


def test_resolve_python_exe_prefers_console_sibling_for_pythonw(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scripts_dir = tmp_path / "Scripts"
    scripts_dir.mkdir()
    pyw = scripts_dir / "pythonw.exe"
    py = scripts_dir / "python.exe"
    pyw.write_bytes(b"")
    py.write_bytes(b"")

    monkeypatch.setattr(sys, "executable", str(pyw))
    assert launcher.resolve_python_exe() == py


# ── MCP snippet generation ───────────────────────────────────────────────────


def test_build_qoder_mcp_snippet_uses_dynamic_port() -> None:
    fake_py = Path(r"F:\dev\agent-group\.venv\Scripts\python.exe")
    snippet_a = json.loads(launcher.build_qoder_mcp_snippet(8793, python_exe=fake_py))
    snippet_b = json.loads(launcher.build_qoder_mcp_snippet(8799, python_exe=fake_py))

    server_a = snippet_a["mcpServers"]["agent-group"]
    assert server_a["command"] == str(fake_py)
    assert server_a["args"] == ["-m", "agent_group", "mcp"]
    assert server_a["env"]["AGENT_GROUP_URL"] == "http://127.0.0.1:8793"

    assert snippet_b["mcpServers"]["agent-group"]["env"]["AGENT_GROUP_URL"] == "http://127.0.0.1:8799"


def test_frozen_mode_uses_sibling_cli_exe(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    gui_exe = tmp_path / "AgentQQGroup.exe"
    cli_exe = tmp_path / "agent-group.exe"
    gui_exe.write_bytes(b"")
    cli_exe.write_bytes(b"")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(gui_exe))

    assert launcher.resolve_cli_exe() == cli_exe.resolve()
    assert launcher.build_server_command("127.0.0.1", 8791) == [
        str(cli_exe.resolve()),
        "serve",
        "--host",
        "127.0.0.1",
        "--port",
        "8791",
    ]
    snippet = json.loads(launcher.build_qoder_mcp_snippet(8791))
    server = snippet["mcpServers"]["agent-group"]
    assert server["command"] == str(cli_exe.resolve())
    assert server["args"] == ["mcp"]
    assert server["env"]["AGENT_GROUP_URL"] == "http://127.0.0.1:8791"
