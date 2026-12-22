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
_MARKER_RE = re.compile(r"^[ \t]*\[\[IMAGE:[ \t]*([^\[\]\r\n]+?)\]\]\s*$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_INVALID_NAME_CHARS = set('/\\:*?"<>|')


class RunImageError(ValueError):
    pass


@dataclass
class ProcessedRunImage:
    data: bytes
    filename: str
    mime_type: str
    source_bytes: int = 0


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _assert_trusted_chain(path: Path, *, expect_dir: bool = True) -> Path:
    """Verify every existing ancestor and the target itself has no reparse point/symlink.

    Uses lexical abspath (no resolve() before validation), then returns the trusted path.
    """
    lexical = Path(os.path.abspath(str(path)))
    parts: list[Path] = []
    cur = lexical
    while True:
        parts.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    for p in reversed(parts):
        try:
            st = os.lstat(p)
        except OSError as exc:
            if p == lexical:
                raise RunImageError("目录不存在") from exc
            continue
        if stat.S_ISLNK(st.st_mode) or (getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
            raise RunImageError("目录链包含重解析点/符号链接")
        # Only enforce directory-ness for ancestors below the filesystem root.
        if expect_dir and p != p.parent and not stat.S_ISDIR(st.st_mode):
            raise RunImageError("目录链包含非目录项")
    return lexical


def _trusted_run_dir(data_dir: Path, run_dir: Path | None = None) -> Path:
    root = _assert_trusted_chain(Path(data_dir) / "run-images")
    if run_dir is None:
        return root
    lexical = Path(os.path.abspath(str(run_dir)))
    if lexical == root or root not in lexical.parents:
        raise RunImageError("图片目录越界")
    _assert_trusted_chain(lexical)
    return lexical


def run_images_root(data_dir: Path) -> Path:
    return Path(data_dir) / "run-images"


def _safe_remove_tree(root: Path, data_dir: Path) -> bool:
    """Delete a run-image directory without following reparse points or symlinks.

    Python's shutil.rmtree has a check-then-act window and follows directory handles by
    path. This walker revalidates the trusted lexical chain before each directory/file
    removal and never descends into a symlink/Junction. Windows has no portable
    unlink-by-open-directory-handle primitive here, so an adversarial concurrent swap
    between the final lstat and the single-file unlink/rmdir remains an OS-level limit;
    the walker fails closed (leaves the entry) instead of recursing through a reparse.
    """
    try:
        root_path = _trusted_run_dir(data_dir, root)
    except RunImageError:
        return False

    def _remove_dir(path: Path) -> None:
        path = _trusted_run_dir(data_dir, path)
        if _is_reparse_or_symlink(path):
            raise RunImageError("拒绝删除重解析目录")
        with os.scandir(str(path)) as scan:
            entries = list(scan)
        for entry in entries:
            p = Path(entry.path)
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            attrs = getattr(st, "st_file_attributes", 0)
            if (
                stat.S_ISLNK(st.st_mode)
                or (attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
                or _is_reparse_or_symlink(p)
            ):
                # Never follow or recurse into a reparse entry; leave it in place.
                continue
            if stat.S_ISDIR(st.st_mode):
                _remove_dir(p)
            elif stat.S_ISREG(st.st_mode):
                _trusted_run_dir(data_dir, p.parent)
                os.unlink(str(p))
            else:
                continue
        _trusted_run_dir(data_dir, path)
        if _is_reparse_or_symlink(path):
            raise RunImageError("目录在清理前被替换为重解析点")
        os.rmdir(str(path))

    try:
        _remove_dir(root_path)
        return True
    except (OSError, RunImageError):
        return False


def prune_stale_run_images(data_dir: Path, *, now: float | None = None) -> int:
    try:
        root = _trusted_run_dir(data_dir)
    except RunImageError:
        return 0
    if not root.is_dir():
        return 0
    cutoff = (now if now is not None else time.time()) - STALE_RUN_IMAGE_AGE_SEC
    removed = 0
    try:
        for child in root.iterdir():
            try:
                if _is_reparse_or_symlink(child):
                    continue
                if child.is_dir() and child.stat().st_mtime < cutoff:
                    if _safe_remove_tree(child, data_dir):
                        removed += 1
            except (OSError, RunImageError):
                continue
    except OSError:
        return removed
    return removed


def create_run_image_dir(data_dir: Path, run_id: str) -> Path:
    """Create data/run-images/<run_id>/<random>/ and return it (server-owned)."""
    data_root = Path(os.path.abspath(str(data_dir)))
    if os.path.lexists(data_root):
        data_root = _assert_trusted_chain(data_root)
        if not data_root.is_dir():
            raise RunImageError("数据目录不是目录")
    else:
        # Validate existing ancestors before creating missing data_dir.
        for parent in reversed(data_root.parents):
            if os.path.lexists(parent):
                _assert_trusted_chain(parent, expect_dir=False)
        data_root.mkdir(parents=True, exist_ok=True)
        data_root = _assert_trusted_chain(data_root)
    root_path = data_root / "run-images"
    if os.path.lexists(root_path):
        root = _assert_trusted_chain(root_path)
        if not root.is_dir():
            raise RunImageError("图片根目录无效")
    else:
        root_path.mkdir(parents=False, exist_ok=True)
        root = _assert_trusted_chain(root_path)
    prune_stale_run_images(data_root)
    safe_run = re.sub(r"[^A-Za-z0-9_.-]", "_", str(run_id or "run"))[:80] or "run"
    parent_path = root / safe_run
    if os.path.lexists(parent_path):
        parent = _assert_trusted_chain(parent_path)
        if not parent.is_dir():
            raise RunImageError("运行图片目录无效")
    else:
        parent_path.mkdir(parents=False, exist_ok=True)
        parent = _assert_trusted_chain(parent_path)
    out_dir = parent / secrets.token_hex(6)
    out_dir.mkdir(parents=False, exist_ok=False)
    return _assert_trusted_chain(out_dir)


def cleanup_run_image_dir(out_dir: Path | None, data_dir: Path) -> None:
    if out_dir is None:
        return
    try:
        root = _trusted_run_dir(data_dir)
        target = _trusted_run_dir(data_dir, out_dir)
        if target != root and root in target.parents:
            # Re-check immediately before delete; _safe_remove_tree never descends into reparse.
            if _is_reparse_or_symlink(target):
                return
            if _safe_remove_tree(target, data_dir):
                try:
                    parent = target.parent
                    if parent != root and parent.is_dir() and not _is_reparse_or_symlink(parent) and not any(parent.iterdir()):
                        parent.rmdir()
                except OSError:
                    pass
    except (OSError, RunImageError):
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
    name = str(raw or "")
    if not name or len(name) > 160:
        raise RunImageError("文件名长度无效")
    if name != name.strip() or name in (".", "..") or name.endswith((" ", ".")):
        raise RunImageError("文件名无效（不允许首尾空白或结尾点）")
    if any(ch in _INVALID_NAME_CHARS or ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise RunImageError("仅允许单层文件名，禁止路径分隔符/ADS/设备路径")
    if name.startswith("\\\\") or name.startswith("//"):
        raise RunImageError("禁止 UNC/设备路径")
    # Windows treats superscript ¹²³ as digits in COM/LPT device names and ignores
    # trailing spaces/dots before the extension.
    stem = name.split(".", 1)[0].strip().rstrip(" .")
    stem = stem.translate({ord("¹"): "1", ord("²"): "2", ord("³"): "3"}).upper()
    if stem in _RESERVED_NAMES or stem in _RESERVED_NAMES_WITH_SUPERSCRIPTS:
        raise RunImageError("Windows 保留设备名")
    return name


_RESERVED_NAMES_WITH_SUPERSCRIPTS = {
    f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in ("1", "2", "3")
}


def extract_image_markers(text: str) -> tuple[str, list[str], list[str]]:
    """Return (content_without_markers, filenames, syntax_errors). Only outside code fences."""
    out_lines: list[str] = []
    names: list[str] = []
    errors: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for line in str(text or "").splitlines():
        fm = _FENCE_RE.match(line)
        if fm:
            marks = fm.group(1)
            rest = line[fm.end():].strip()
            if fence_char is None:
                fence_char, fence_len = marks[0], len(marks)
                out_lines.append(line)
                continue
            if marks[0] == fence_char and len(marks) >= fence_len and not rest:
                fence_char = None
                fence_len = 0
            out_lines.append(line)
            continue
        if fence_char is not None:
            out_lines.append(line)
            continue
        m = _MARKER_RE.match(line)
        if not m:
            # Marker-looking malformed lines are ignored as text; only valid exclusive lines parse.
            out_lines.append(line)
            continue
        raw_name = m.group(1)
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


def _read_validated_file(
    run_dir: Path,
    name: str,
    data_dir: Path | None = None,
    *,
    raw_budget: list[int] | None = None,
    max_total_bytes: int | None = None,
) -> bytes:
    run_dir_resolved = _trusted_run_dir(data_dir, run_dir) if data_dir is not None else _assert_trusted_chain(run_dir)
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
    if raw_budget is not None and max_total_bytes is not None:
        remaining = max_total_bytes - raw_budget[0]
        if remaining < 0 or st0.st_size > remaining:
            raise RunImageError("原始输入累计超过 20MiB 上限")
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
        if raw_budget is not None and max_total_bytes is not None:
            remaining = max_total_bytes - raw_budget[0]
            if remaining < 0 or st.st_size > remaining:
                raise RunImageError("原始输入累计超过 20MiB 上限")
        while True:
            want = 65536
            if raw_budget is not None and max_total_bytes is not None:
                remaining = max_total_bytes - raw_budget[0]
                if remaining <= 0:
                    # Exactly at the budget is allowed if the file is fully consumed (EOF).
                    if raw_budget[0] == max_total_bytes and total >= st.st_size:
                        break
                    raise RunImageError("原始输入累计超过 20MiB 上限")
                want = min(want, remaining)
            chunk = os.read(fd, want)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_IMAGE_BYTES:
                raise RunImageError("单张图片超过 10MiB 上限")
            if raw_budget is not None:
                raw_budget[0] += len(chunk)
                if max_total_bytes is not None and raw_budget[0] > max_total_bytes:
                    raise RunImageError("原始输入累计超过 20MiB 上限")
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


def validate_and_reencode_image(
    run_dir: Path,
    raw_name: str,
    data_dir: Path | None = None,
    *,
    raw_budget: list[int] | None = None,
    max_total_bytes: int | None = None,
) -> ProcessedRunImage:
    name = validate_image_filename(raw_name)
    data = _read_validated_file(
        run_dir, name, data_dir,
        raw_budget=raw_budget, max_total_bytes=max_total_bytes,
    )
    source_bytes = len(data)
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
            if fmt == "JPEG":
                if img.mode not in ("RGB", "L"):
                    img = img.convert("RGB")
            elif fmt == "PNG":
                if img.mode == "P":
                    img = img.convert("RGBA" if "transparency" in img.info else "RGB")
                elif img.mode not in ("RGB", "RGBA", "L", "LA"):
                    img = img.convert("RGBA")
            else:
                if img.mode not in ("RGB", "RGBA"):
                    img = img.convert("RGBA")
            # Fresh pixel buffer drops all ancillary metadata (EXIF/XMP/ICC/PNG text chunks).
            clean = Image.frombytes(img.mode, img.size, img.tobytes())
            out = io.BytesIO()
            if fmt == "JPEG":
                clean.save(out, format="JPEG", quality=90, optimize=True)
            elif fmt == "PNG":
                clean.save(out, format="PNG", optimize=True)
            else:
                clean.save(out, format="WEBP", quality=90, method=4)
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
        source_bytes=source_bytes,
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
    raw_budget = [0]
    data_dir = getattr(getattr(file_pipe, "settings", None), "data_dir", None)
    trusted_run_dir = _trusted_run_dir(data_dir, run_dir) if data_dir is not None else _assert_trusted_chain(run_dir)
    for name in names:
        if cancel_check is not None and cancel_check():
            return content, [], ["任务已取消，图片未入库"]
        try:
            processed = validate_and_reencode_image(
                trusted_run_dir, name, data_dir,
                raw_budget=raw_budget, max_total_bytes=MAX_TOTAL_BYTES,
            )
        except RunImageError as exc:
            warnings.append(f"图片未发送：{name}（{exc}）")
            # Even failed decodes already consumed raw read budget; stop once exhausted.
            if raw_budget[0] >= MAX_TOTAL_BYTES or "累计超过" in str(exc):
                warnings.append("后续图片未处理：已触及 20MiB 累计输入上限")
                break
            continue
        total_bytes += len(processed.data)
        if total_bytes > MAX_TOTAL_BYTES:
            warnings.append(f"图片未发送：{name}（重编码累计超过 20MiB 上限）")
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
