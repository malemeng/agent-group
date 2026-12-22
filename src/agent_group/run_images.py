"""Safe per-run image output protocol: [[IMAGE: filename]] -> validated re-encoded attachment.

Security choices:
- single-level filename only (no separators/UNC/ADS/reserved device names/reparse/hardlinks)
- same-handle stat + Windows final-path check + bounded read
- actual Pillow decode, EXIF transpose, metadata-stripping re-encode
- limits: 4 images/message, 10 MiB/image, 20 MiB total, 16M pixels, single frame
"""
from __future__ import annotations

import ctypes
import io
import os
import re
import secrets
import shutil
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_IMAGES_PER_MESSAGE = 4
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024
MAX_PIXELS = 16_000_000
STALE_RUN_IMAGE_AGE_SEC = 24 * 3600
_ALLOWED_FORMATS = {"PNG", "JPEG", "WEBP"}
_FORMAT_EXT = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}
_FORMAT_MIME = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}
_MARKER_RE = re.compile(r"^\s*\[\[IMAGE:\s*([^\[\]\r\n]+?)\s*\]\]\s*$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_INVALID_NAME_CHARS = set('/\\:*?"<>|')


class RunImageError(ValueError):
    pass


@dataclass
class ProcessedRunImage:
    data: bytes
    filename: str
    mime_type: str


def run_images_root(data_dir: Path) -> Path:
    return Path(data_dir) / "run-images"


def prune_stale_run_images(data_dir: Path, *, now: float | None = None) -> int:
    root = run_images_root(data_dir)
    if not root.is_dir():
        return 0
    cutoff = (now if now is not None else time.time()) - STALE_RUN_IMAGE_AGE_SEC
    removed = 0
    try:
        for child in root.iterdir():
            try:
                if child.is_dir() and child.stat().st_mtime < cutoff:
                    shutil.rmtree(child, ignore_errors=True)
                    removed += 1
            except OSError:
                continue
    except OSError:
        return removed
    return removed


def create_run_image_dir(data_dir: Path, run_id: str) -> Path:
    """Create data/run-images/<run_id>/<random>/ and return it (server-owned)."""
    prune_stale_run_images(data_dir)
    safe_run = re.sub(r"[^A-Za-z0-9_.-]", "_", str(run_id or "run"))[:80] or "run"
    out_dir = run_images_root(data_dir) / safe_run / secrets.token_hex(6)
    out_dir.mkdir(parents=True, exist_ok=False)
    return out_dir


def cleanup_run_image_dir(out_dir: Path | None, data_dir: Path) -> None:
    if out_dir is None:
        return
    try:
        root = run_images_root(data_dir).resolve()
        target = Path(out_dir).resolve()
        if target != root and root in target.parents:
            shutil.rmtree(target, ignore_errors=True)
            # Best effort: remove the now-empty run_id parent directory.
            try:
                if target.parent != root and not any(target.parent.iterdir()):
                    target.parent.rmdir()
            except OSError:
                pass
    except OSError:
        pass


def build_image_protocol(out_dir: Path) -> str:
    """Dynamic prompt appendix for writable runs (never cached in static_system)."""
    return (
        "【发图协议】\n"
        f"如需发送图片，请把图片保存到本轮独立目录：{str(out_dir)}\n"
        "只支持单层文件名（不要子目录/特殊字符），保存后如需随回复展示，请单独占一行输出：\n"
        "[[IMAGE: 文件名]]\n"
        "规则：仅 PNG/JPEG/WebP、单帧、单张≤10MiB、最多 4 张/条、累计≤20MiB、≤1600 万像素；"
        "系统会校验、重新编码去元数据并入群附件，原文件随后清理。脚本会丢弃非法/超限标记并在正文提示原因。"
    )


def validate_image_filename(raw: str) -> str:
    name = str(raw or "").strip()
    if not name or len(name) > 160:
        raise RunImageError("文件名长度无效")
    if name in (".", "..") or name.endswith((" ", ".")):
        raise RunImageError("文件名无效")
    if any(ch in _INVALID_NAME_CHARS or ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise RunImageError("仅允许单层文件名，禁止路径分隔符/ADS/设备路径")
    if name.startswith("\\\\") or name.startswith("//"):
        raise RunImageError("禁止 UNC/设备路径")
    stem = name.split(".", 1)[0].upper()
    if stem in _RESERVED_NAMES:
        raise RunImageError("Windows 保留设备名")
    return name


def extract_image_markers(text: str) -> tuple[str, list[str], list[str]]:
    """Return (content_without_markers, filenames, syntax_errors). Only outside code fences."""
    out_lines: list[str] = []
    names: list[str] = []
    errors: list[str] = []
    fence: str | None = None
    for line in str(text or "").splitlines():
        fm = _FENCE_RE.match(line)
        if fm:
            mark = fm.group(1)[0]
            if fence is None:
                fence = mark
            elif fence == mark:
                fence = None
            out_lines.append(line)
            continue
        if fence is not None:
            out_lines.append(line)
            continue
        m = _MARKER_RE.match(line)
        if not m:
            # Marker-looking malformed lines are ignored as text; only valid exclusive lines parse.
            out_lines.append(line)
            continue
        raw_name = m.group(1).strip()
        try:
            names.append(validate_image_filename(raw_name))
        except RunImageError as exc:
            errors.append(f"{raw_name[:60]}（{exc}）")
    content = "\n".join(out_lines).strip()
    return content, names, errors


def _windows_final_path(fd: int) -> str:
    if os.name != "nt":
        return ""
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = kernel32.GetFinalPathNameByHandleW
    fn.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    fn.restype = wintypes.DWORD
    handle = msvcrt.get_osfhandle(fd)
    buf = ctypes.create_unicode_buffer(32768)
    n = fn(handle, buf, 32768, 0)
    if n == 0:
        raise RunImageError("无法校验图片最终路径")
    final = buf.value
    if final.startswith("\\\\?\\UNC\\"):
        final = "\\\\" + final[8:]
    elif final.startswith("\\\\?\\"):
        final = final[4:]
    return final


def _same_path(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


def _read_validated_file(run_dir: Path, name: str) -> bytes:
    run_dir_resolved = Path(run_dir).resolve()
    candidate = run_dir_resolved / name
    try:
        st0 = os.lstat(candidate)
    except OSError:
        raise RunImageError("图片文件不存在") from None
    if stat.S_ISLNK(st0.st_mode):
        raise RunImageError("禁止符号链接")
    if not stat.S_ISREG(st0.st_mode):
        raise RunImageError("不是普通文件")
    attrs = getattr(st0, "st_file_attributes", 0)
    if attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        raise RunImageError("禁止重解析点/Junction")
    if int(getattr(st0, "st_nlink", 1) or 1) > 1:
        raise RunImageError("禁止多硬链接文件")
    if st0.st_size > MAX_IMAGE_BYTES:
        raise RunImageError("单张图片超过 10MiB 上限")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(candidate), flags)
    except OSError:
        raise RunImageError("图片无法打开") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RunImageError("不是普通文件")
        attrs2 = getattr(st, "st_file_attributes", 0)
        if attrs2 & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            raise RunImageError("禁止重解析点/Junction")
        if int(getattr(st, "st_nlink", 1) or 1) > 1:
            raise RunImageError("禁止多硬链接文件")
        if st.st_size > MAX_IMAGE_BYTES:
            raise RunImageError("单张图片超过 10MiB 上限")
        if os.name == "nt":
            final = Path(_windows_final_path(fd))
            if not _same_path(final.parent, run_dir_resolved) or os.path.normcase(final.name) != os.path.normcase(name):
                raise RunImageError("图片最终路径越界")
        else:
            proc_fd = Path(f"/proc/self/fd/{fd}")
            if proc_fd.exists():
                final = Path(os.readlink(proc_fd))
                if not _same_path(final.parent, run_dir_resolved):
                    raise RunImageError("图片最终路径越界")
            else:
                final = candidate.resolve()
                if not _same_path(final.parent, run_dir_resolved):
                    raise RunImageError("图片最终路径越界")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_IMAGE_BYTES:
                raise RunImageError("单张图片超过 10MiB 上限")
            chunks.append(chunk)
        return b"".join(chunks)
    except RunImageError:
        raise
    except OSError:
        raise RunImageError("图片读取失败") from None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def validate_and_reencode_image(run_dir: Path, raw_name: str) -> ProcessedRunImage:
    name = validate_image_filename(raw_name)
    data = _read_validated_file(run_dir, name)
    if not data:
        raise RunImageError("图片为空")
    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = (img.format or "").upper()
            if fmt not in _ALLOWED_FORMATS:
                raise RunImageError("仅支持 PNG/JPEG/WebP")
            frames = int(getattr(img, "n_frames", 1) or 1)
            if frames != 1:
                raise RunImageError("仅支持单帧图片")
            w, h = img.size
            if w <= 0 or h <= 0 or w * h > MAX_PIXELS:
                raise RunImageError("像素总量超过 1600 万上限")
            img.load()
            img = ImageOps.exif_transpose(img)
            out = io.BytesIO()
            if fmt == "JPEG":
                if img.mode not in ("RGB", "L"):
                    img = img.convert("RGB")
                img.save(out, format="JPEG", quality=90, optimize=True)
            elif fmt == "PNG":
                if img.mode == "P":
                    img = img.convert("RGBA" if "transparency" in img.info else "RGB")
                elif img.mode not in ("RGB", "RGBA", "L", "LA"):
                    img = img.convert("RGBA")
                img.save(out, format="PNG", optimize=True)
            else:
                if img.mode not in ("RGB", "RGBA"):
                    img = img.convert("RGBA")
                img.save(out, format="WEBP", quality=90, method=4)
            encoded = out.getvalue()
    except RunImageError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise RunImageError("图片解码失败或伪装格式") from None
    if not encoded or len(encoded) > MAX_IMAGE_BYTES:
        raise RunImageError("重编码后超过 10MiB 上限")
    stem = Path(name).stem.strip() or "image"
    safe_stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", stem)[:120] or "image"
    return ProcessedRunImage(
        data=encoded,
        filename=safe_stem + _FORMAT_EXT[fmt],
        mime_type=_FORMAT_MIME[fmt],
    )


def process_run_images(
    *,
    store,
    file_pipe,
    group_id: str,
    run_dir: Path,
    reply_text: str,
    cancel_check: Callable[[], bool] | None = None,
) -> tuple[str, list, list[str]]:
    """Parse final reply markers, validate/reencode images, ingest into attachments.

    Returns (clean_content, new_attachments, warnings). Attachments are NOT inserted into
    the store here; caller binds them to the message in the same DB transaction.
    """
    content, names, syntax_errors = extract_image_markers(reply_text)
    warnings: list[str] = [f"图片标记无效：{e}" for e in syntax_errors]
    if len(names) > MAX_IMAGES_PER_MESSAGE:
        warnings.extend(f"超过单条消息 4 张上限：{n}" for n in names[MAX_IMAGES_PER_MESSAGE:])
        names = names[:MAX_IMAGES_PER_MESSAGE]
    attachments = []
    total_bytes = 0
    for name in names:
        if cancel_check is not None and cancel_check():
            return content, [], ["任务已取消，图片未入库"]
        try:
            processed = validate_and_reencode_image(run_dir, name)
        except RunImageError as exc:
            warnings.append(f"图片未发送：{name}（{exc}）")
            continue
        total_bytes += len(processed.data)
        if total_bytes > MAX_TOTAL_BYTES:
            warnings.append(f"图片未发送：{name}（累计超过 20MiB 上限）")
            break
        try:
            att = file_pipe.ingest_upload(group_id, processed.filename, processed.data, processed.mime_type)
            # Ensure metadata describes image and remains write-only (no original file copy).
            attachments.append(att)
        except Exception:
            warnings.append(f"图片未发送：{name}（入库失败）")
    if warnings:
        content = (content + ("\n\n" if content else "") + "\n".join(f"⚠️ {w}" for w in warnings)).strip()
    return content, attachments, warnings
