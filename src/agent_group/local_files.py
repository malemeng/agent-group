"""Loopback-only Explorer selection and bounded raster previews for chat links."""

import hashlib
import io
import ipaddress
import os
import re
import stat
import subprocess
from pathlib import Path
from typing import NoReturn
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

from .store import GroupStore


def _deny() -> NoReturn:
    raise HTTPException(403, "本机路径或请求来源不在允许范围内")


def _local(request: Request):
    try:
        peer = ipaddress.ip_address(request.client.host) if request.client else None
    except ValueError:
        _deny()
    host = request.headers.get("host", "").lower()
    if not peer or not peer.is_loopback or not re.fullmatch(
        r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?", host
    ):
        _deny()
    for name in ("origin", "sec-fetch-site", "host"):
        if len(request.headers.getlist(name)) > 1:
            _deny()
    for name in ("x-forwarded-for", "forwarded", "x-real-ip"):
        if request.headers.get(name):
            _deny()
    if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
        _deny()
    origin = request.headers.get("origin")
    if origin is not None and origin.lower() != f"{request.url.scheme}://{host}":
        _deny()
    if request.method == "POST" and request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        _deny()


router = APIRouter(prefix="/api/local", dependencies=[Depends(_local)])
_FORMATS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".gif": "GIF", ".webp": "WEBP"}
_MAX_IMAGE = 25 * 1024 * 1024


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str | None = None
    att_id: str | None = None


def _absolute(raw: str) -> Path:
    if not raw or len(raw) > 32767 or re.search(r'[\x00-\x1f\x7f"<>|?*]', raw):
        _deny()
    text = raw.replace("\\", "/")
    if text.startswith("//") or ".." in text.split("/"):
        _deny()
    if os.name == "nt":
        if not re.match(r"^[a-zA-Z]:/", text) or ":" in text[2:]:
            _deny()
        for part in text[3:].split("/"):
            if part.endswith((" ", ".")) or re.match(
                r"^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]) *(?:\.|$)", part, re.I
            ):
                _deny()
    path = Path(text)
    if not path.is_absolute():
        _deny()
    return path


def _parse(raw: str) -> Path:
    # ASGI decoded the outer query string. Decode only the inner file URI once.
    if raw.lower().startswith("file:"):
        if not raw.lower().startswith("file:///") or re.search(r"[\x00-\x1f]", raw):
            _deny()
        try:
            uri = urlsplit(raw)
            if uri.netloc or uri.query or (uri.fragment and not re.fullmatch(r"L\d+(?:-L?\d+)?", uri.fragment)):
                _deny()
            raw = unquote(uri.path, errors="strict")
        except ValueError:
            _deny()
        if os.name == "nt" and re.match(r"^/[a-zA-Z]:/", raw):
            raw = raw[1:]
    return _absolute(raw)


def _checked(request: Request, target: Target) -> Path:
    try:
        return _primary(request, target)
    except HTTPException as exc:
        if exc.status_code != 404 or not target.att_id:
            raise
        # A local_ref stores the original path only. Never infer a sibling copy
        # or reuse a different group's upload solely because the name matches.
        store = request.app.state.store
        att = store.get_attachment(target.att_id)
        if not att or att.source_type != "local_ref" or not att.sha256:
            raise
        files = request.app.state.settings.files_dir.absolute()
        for copy in store.list_group_attachments(att.group_id):
            if copy.source_type != "upload" or copy.sha256 != att.sha256 or not copy.storage_path:
                continue
            if not _absolute(copy.storage_path).is_relative_to(files):
                continue
            try:
                path = _primary(request, Target(att_id=copy.id))
            except HTTPException as error:
                if error.status_code == 404:
                    continue
                raise
            if path.suffix.lower() != Path(att.original_name).suffix.lower() or not path.is_file():
                continue
            try:
                if path.stat().st_size != att.size_bytes:
                    continue
                with path.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() == att.sha256:
                        return path
            except OSError:
                continue
        raise


def _primary(request: Request, target: Target) -> Path:
    store: GroupStore = request.app.state.store
    if (target.path is None) == (target.att_id is None):
        raise HTTPException(422, "请提供 path 或 att_id 其中一项")
    if target.att_id is not None:
        att = store.get_attachment(target.att_id)
        if not att or not att.storage_path:
            raise HTTPException(404, "附件不存在")
        path = _absolute(att.storage_path)
    else:
        path = _parse(target.path or "")
    if path.name.casefold() == "vault.json":
        _deny()
    roots = [request.app.state.settings.data_dir.absolute(), Path.home() / ".gemini/antigravity-cli/brain"]
    for raw in store.local_workspace_paths():
        try:
            roots.append(_absolute(raw))
        except HTTPException:
            continue
    # Attachment grants are exact files, never their siblings or parent directory.
    exact = target.att_id is not None or store.has_attachment_path(str(path))
    allowed = [root for root in roots if root.parent != root and path.is_relative_to(root)]
    if not allowed and not exact:
        _deny()
    if os.name == "nt":
        import ctypes
        if ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 6):
            _deny()
    try:
        # Avoid following even an intermediate junction to a UNC share.
        for item in (*reversed(path.parents), path):
            info = item.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                _deny()
        resolved = path.resolve(strict=True)
        if resolved != path or not (resolved.is_file() or resolved.is_dir()):
            _deny()
        if not allowed and not resolved.is_file():
            _deny()
        return resolved
    except FileNotFoundError:
        raise HTTPException(404, "文件不存在") from None
    except (OSError, RuntimeError, ValueError):
        _deny()


@router.post("/reveal")
def reveal(request: Request, target: Target):
    path = _checked(request, target)
    if os.name != "nt":
        raise HTTPException(501, "仅支持 Windows 资源管理器")
    explorer = Path(os.environ["SystemRoot"]) / "explorer.exe"
    arg = str(path) if path.is_dir() else f"/select,{path}"
    try:
        subprocess.Popen([str(explorer), arg], shell=False)
    except OSError:
        raise HTTPException(503, "无法启动资源管理器") from None
    return {"ok": True, "resolved": str(path)}


# Only named formats are opened with their registered document viewer.
_OFFICE = {".docx": "word/document.xml", ".xlsx": "xl/workbook.xml", ".pptx": "ppt/presentation.xml"}
_SOURCE = frozenset((".py .js .jsx .ts .tsx .mjs .cjs .json .jsonl .yml .yaml .toml .ini .xml "
                    ".html .css .scss .vue .svelte .c .cpp .h .hpp .java .go .rs .cs .sql .sh "
                    ".ps1 .rb .php .swift .kt .dart .md .txt .log .csv .tsv .rst .conf .diff .patch").split())


class OpenTarget(Target):
    editor: bool = False
    line: int | None = Field(default=None, ge=1, le=10000000)


def _code_editor() -> Path | None:
    # Resolve the registered editor, never a command from the message or the project.
    import winreg
    key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\Code.exe"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            editor = Path(winreg.QueryValue(hive, key).strip('"'))
            if (re.fullmatch(r"[a-zA-Z]:", editor.drive) and editor.is_absolute()
                    and editor.name.casefold() == "code.exe" and editor.is_file()):
                return editor
        except (OSError, ValueError):
            continue
    return None


def _check_document(path: Path, ext: str) -> None:
    if ext == ".pdf":
        with path.open("rb") as src:
            if src.read(5) == b"%PDF-":
                return
    else:
        # Inspect names only; never unpack attachments or launch macro documents.
        import zipfile
        try:
            with zipfile.ZipFile(path) as package:
                names = package.namelist()
                if ("[Content_Types].xml" in names and _OFFICE[ext] in names
                        and not any(n.lower().endswith("vbaproject.bin") for n in names)):
                    return
        except (zipfile.BadZipFile, ValueError):
            pass
    raise HTTPException(415, "格式不符或包含宏，请定位文件后检查")


@router.post("/open")
def open_local(request: Request, target: OpenTarget):
    path = _checked(request, target)
    ext = path.suffix.lower()
    if os.name != "nt":
        raise HTTPException(501, "仅支持 Windows 本机打开")
    system = Path(os.environ["SystemRoot"])
    try:
        if path.is_dir():
            subprocess.Popen([str(system / "explorer.exe"), str(path)], shell=False)
        elif ext in _FORMATS:
            _read_image(path)
            os.startfile(str(path), "open")
        elif ext in _OFFICE or ext == ".pdf":
            _check_document(path, ext)
            os.startfile(str(path), "open")
        elif (target.editor and ext in _SOURCE) or ext in {".md", ".txt", ".log", ".json"}:
            editor = _code_editor() if target.editor else None
            if editor:
                args = ["--goto", f"{path}:{target.line}"] if target.line else [str(path)]
                subprocess.Popen([str(editor), "--reuse-window", *args], shell=False)
            else:
                subprocess.Popen([str(system / "System32/notepad.exe"), str(path)], shell=False)
        else:
            raise HTTPException(403, "该类型仅支持定位文件，不允许直接打开")
    except OSError:
        raise HTTPException(503, "无法打开文件或目录，请尝试定位文件") from None
    return {"ok": True, "resolved": str(path)}


def _read_image(src: Path) -> tuple[bytes, str]:
    fmt = _FORMATS.get(src.suffix.lower())
    if not fmt or not src.is_file():
        raise HTTPException(415, "仅支持 PNG、JPEG、GIF、WebP 图片")
    try:
        before = src.stat(follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode):
            _deny()
        if before.st_size > _MAX_IMAGE:
            raise HTTPException(413, "图片超过 25 MiB")
        with src.open("rb") as stream:
            if not os.path.samestat(before, os.fstat(stream.fileno())):
                _deny()
            raw = stream.read(_MAX_IMAGE + 1)
        if len(raw) > _MAX_IMAGE:
            raise HTTPException(413, "图片超过 25 MiB")
        with Image.open(io.BytesIO(raw), formats=[fmt]) as image:
            if image.width * image.height > 40_000_000:
                raise HTTPException(413, "图片尺寸过大")
            image.verify()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise HTTPException(415, "图片无效或格式不符") from None
    return raw, Image.MIME[fmt]


@router.get("/media")
def media(request: Request, path: str | None = None, att_id: str | None = None):
    raw, mime = _read_image(_checked(request, Target(path=path, att_id=att_id)))
    return Response(raw, media_type=mime, headers={
        "Content-Disposition": "inline",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
        "Cross-Origin-Resource-Policy": "same-origin", "Content-Security-Policy": "default-src 'none'; sandbox",
    })
