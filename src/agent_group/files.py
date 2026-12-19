"""Universal file attachment ingestion, encoding detection, parsing, and slicing pipeline."""

from __future__ import annotations

import csv
import hashlib
import io
import mimetypes
import re
import shutil
import uuid
import zipfile
from pathlib import Path
from typing import Any, Protocol

from .config import AppSettings
from .models import Attachment
from .store import utc_now

TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".rst", ".log", ".ini", ".cfg", ".conf", ".env",
    ".json", ".jsonl", ".yaml", ".yml", ".toml", ".xml", ".html", ".htm", ".svg",
    ".css", ".scss", ".less", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
    ".py", ".pyi", ".go", ".rs", ".java", ".kt", ".c", ".h", ".cpp", ".hpp",
    ".cs", ".rb", ".php", ".sh", ".bash", ".zsh", ".ps1", ".psm1", ".bat", ".cmd",
    ".sql", ".graphql", ".proto", ".dockerfile", ".gitignore", ".editorconfig",
}
CSV_EXTENSIONS = {".csv", ".tsv"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
PDF_EXTENSIONS = {".pdf"}
DOCX_EXTENSIONS = {".docx"}
XLSX_EXTENSIONS = {".xlsx", ".xlsm"}
PPTX_EXTENSIONS = {".pptx"}
ZIP_EXTENSIONS = {".zip"}

# Regex to detect explicit Windows/POSIX local path references in message text.
# Supports `file:F:\a\b.pdf`, quoted `"F:\a b\c.docx"`, or bare `F:\a\b.py`.
LOCAL_PATH_PATTERNS = (
    re.compile(r'file:(?:"([^"]+)"|\'([^\']+)\'|([^\s`"<>|]+))', re.IGNORECASE),
    re.compile(r'"([A-Za-z]:\\[^"\r\n]+)"'),
    re.compile(r"'([A-Za-z]:\\[^'\r\n]+)'"),
    re.compile(r"(?<![A-Za-z0-9:/\\])([A-Za-z]:\\[^\s\"'`<>|*?,;]+)"),
)


class OCRProvider(Protocol):
    """Reserved extension point for future local OCR (scanned PDFs / screenshots)."""

    def extract_text(self, image_path: Path) -> str: ...


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _trim_utf8_boundaries(data: bytes, *, trim_head: bool, trim_tail: bool) -> bytes:
    """Trim partial UTF-8 multibyte sequences at raw slice boundaries."""
    start = 0
    end = len(data)
    if trim_head:
        while start < end and start < 3 and (data[start] & 0xC0) == 0x80:
            start += 1
    if trim_tail and end > start:
        idx = end - 1
        # Walk back past trailing continuation bytes (at most 3)
        while idx >= start and (end - 1 - idx) < 3 and (data[idx] & 0xC0) == 0x80:
            idx -= 1
        if idx >= start:
            lead = data[idx]
            if lead >= 0xC0:
                if (lead & 0xE0) == 0xC0:
                    expected = 2
                elif (lead & 0xF0) == 0xE0:
                    expected = 3
                elif (lead & 0xF8) == 0xF0:
                    expected = 4
                else:
                    expected = 1
                if (end - idx) < expected:
                    end = idx
    return data[start:end]


def _detect_bomless_utf16(data: bytes) -> str | None:
    """Detect BOM-less UTF-16LE/BE when NUL bytes cleanly alternate."""
    if len(data) < 4:
        return None
    sample = data[:1024]
    even_len = len(sample) - (len(sample) % 2)
    if even_len < 4:
        return None
    sample = sample[:even_len]
    pairs = even_len // 2
    even_nulls = sample[0::2].count(0)
    odd_nulls = sample[1::2].count(0)
    if odd_nulls / pairs >= 0.6 and even_nulls / pairs <= 0.1:
        return "utf-16-le"
    if even_nulls / pairs >= 0.6 and odd_nulls / pairs <= 0.1:
        return "utf-16-be"
    return None


def decode_text_smart(data: bytes) -> tuple[str, str]:
    """Decode bytes handling UTF-8 BOM, UTF-16 (with/without BOM), UTF-8, GB18030/GBK, Big5, Latin-1."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16"), "utf-16"
        except UnicodeDecodeError:
            pass
    if data.startswith(b"\xef\xbb\xbf"):
        try:
            return data.decode("utf-8-sig"), "utf-8-sig"
        except UnicodeDecodeError:
            pass

    utf16_enc = _detect_bomless_utf16(data)
    if utf16_enc:
        even_len = len(data) - (len(data) % 2)
        try:
            decoded = data[:even_len].decode(utf16_enc)
            if "\x00" not in decoded:
                return decoded, utf16_enc
        except UnicodeDecodeError:
            pass

    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass

    # Prefer strict gb18030 on very short CJK buffers where charset_normalizer can mis-detect cp949
    if len(data) < 256:
        try:
            decoded = data.decode("gb18030")
            if any("\u4e00" <= ch <= "\u9fff" for ch in decoded):
                return decoded, "gb18030"
        except UnicodeDecodeError:
            pass

    try:
        from charset_normalizer import from_bytes

        best = from_bytes(data[:200_000]).best()
        if best is not None and best.encoding:
            enc = str(best.encoding)
            if enc.lower() in ("cp949", "euc_kr", "euc-kr", "ks_c_5601-1987"):
                try:
                    gb = data.decode("gb18030")
                    if any("\u4e00" <= ch <= "\u9fff" for ch in gb):
                        return gb, "gb18030"
                except UnicodeDecodeError:
                    pass
            return data.decode(enc, errors="replace"), enc
    except Exception:
        pass

    for enc in ("gb18030", "gbk", "big5", "cp1252"):
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace"), "utf-8-replace"


def smart_slice_text(text: str, max_chars: int, *, add_line_numbers: bool = False) -> tuple[str, bool, int]:
    """Keep head + tail with an informative gap marker for large files."""
    lines = text.splitlines()
    total_lines = len(lines)
    if add_line_numbers:
        numbered = "\n".join(f"{i + 1:>5}: {line}" for i, line in enumerate(lines))
    else:
        numbered = text

    if len(numbered) <= max_chars:
        return numbered, False, total_lines

    if max_chars <= 0:
        return "", True, total_lines

    probe_marker = f"\n\n... [已智能省略中间约 {len(numbered)} 字符 / 原文件共 {total_lines} 行] ...\n\n"
    available = max_chars - len(probe_marker)
    if available < 20:
        return numbered[:max_chars], True, total_lines

    head_budget = int(available * 0.62)
    tail_budget = available - head_budget
    head = numbered[:head_budget]
    tail = numbered[-tail_budget:] if tail_budget > 0 else ""
    omitted_chars = len(numbered) - len(head) - len(tail)
    marker = f"\n\n... [已智能省略中间约 {omitted_chars} 字符 / 原文件共 {total_lines} 行] ...\n\n"
    sliced = f"{head}{marker}{tail}"
    return sliced, True, total_lines


def _markdown_table(rows: list[list[Any]], max_rows: int = 40, max_cols: int = 16) -> tuple[str, bool]:
    if not rows:
        return "(空表格)", False
    truncated = len(rows) > max_rows
    display_rows = rows[:max_rows]
    col_count = min(max((len(r) for r in display_rows), default=0), max_cols)
    if col_count == 0:
        return "(空表格)", False

    def _cell(val: Any) -> str:
        s = "" if val is None else str(val)
        s = s.replace("\r", " ").replace("\n", " ").replace("|", "\\|").strip()
        return s[:120]

    header = [_cell(display_rows[0][c]) if c < len(display_rows[0]) else "" for c in range(col_count)]
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join("---" for _ in range(col_count)) + " |",
    ]
    for row in display_rows[1:]:
        cells = [_cell(row[c]) if c < len(row) else "" for c in range(col_count)]
        lines.append("| " + " | ".join(cells) + " |")
    if truncated:
        lines.append(f"\n*（共 {len(rows)} 行，已显示前 {max_rows} 行）*")
    return "\n".join(lines), truncated


def _sanitize_filename(name: str) -> str:
    cleaned = Path(name).name.strip() or "attachment"
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", cleaned)
    return cleaned[:160]


def detect_local_paths_in_text(text: str) -> list[str]:
    """Extract existing local file paths referenced in message text."""
    seen: set[str] = set()
    found: list[str] = []
    for pattern in LOCAL_PATH_PATTERNS:
        for match in pattern.finditer(text):
            raw = next((g for g in match.groups() if g), "").strip()
            raw = raw.rstrip(".,;:!?)]}")
            if not raw:
                continue
            try:
                p = Path(raw)
                if p.exists() and p.is_file():
                    norm = str(p.resolve())
                    if norm not in seen:
                        seen.add(norm)
                        found.append(norm)
            except OSError:
                continue
    return found


class FilePipeline:
    """Handles upload dedup, local path attachment, rich parsing, and thumbnailing."""

    def __init__(self, settings: AppSettings, ocr_provider: OCRProvider | None = None):
        self.settings = settings
        self.ocr_provider = ocr_provider
        self.settings.ensure_dirs()

    def _parse_file(self, path: Path, original_name: str, mime_type: str, att_id: str) -> tuple[str, str, str, dict[str, Any], str | None]:
        ext = Path(original_name).suffix.lower() or path.suffix.lower()
        meta: dict[str, Any] = {"ext": ext}
        thumb_path: str | None = None

        if not path.exists() or not path.is_file():
            return "missing", "none", f"[文件不存在: {path}]", meta, None

        size_bytes = path.stat().st_size
        meta["size_bytes"] = size_bytes

        try:
            # SVG is text-based image
            if ext == ".svg":
                with path.open("rb") as fh:
                    raw_svg = fh.read(2_000_000)
                if size_bytes > 2_000_000:
                    raw_svg = _trim_utf8_boundaries(raw_svg, trim_head=False, trim_tail=True)
                text, enc = decode_text_smart(raw_svg)
                sliced, trunc, total_lines = smart_slice_text(text, self.settings.max_extract_chars, add_line_numbers=True)
                meta.update({"encoding": enc, "lines": total_lines, "truncated": trunc, "is_image": True})
                return ("partial" if trunc else "ok"), "svg-text", sliced, meta, None

            if ext in CSV_EXTENSIONS:
                with path.open("rb") as fh:
                    raw_bytes = fh.read(5_000_000)
                if size_bytes > 5_000_000:
                    raw_bytes = _trim_utf8_boundaries(raw_bytes, trim_head=False, trim_tail=True)
                text, enc = decode_text_smart(raw_bytes)
                delim = "\t" if ext == ".tsv" else None
                if delim is None:
                    try:
                        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
                        delim = dialect.delimiter
                    except csv.Error:
                        delim = ","
                reader = csv.reader(io.StringIO(text), delimiter=delim)
                rows = [r for i, r in enumerate(reader) if i < 2000]
                md, trunc = _markdown_table(rows, max_rows=50)
                meta.update({"encoding": enc, "delimiter": delim, "row_count_sampled": len(rows), "truncated": trunc})
                return ("partial" if trunc else "ok"), "csv-table", md, meta, None

            if ext in TEXT_EXTENSIONS or mime_type.startswith("text/"):
                # Read head+tail safely even for huge logs
                max_read = 4 * 1024 * 1024
                if size_bytes > max_read:
                    half = max_read // 2
                    tail_offset = max(0, size_bytes - half)
                    with path.open("rb") as fh:
                        head_b = fh.read(half)
                        fh.seek(tail_offset)
                        tail_b = fh.read(half)
                    head_is_utf16_bom = head_b.startswith((b"\xff\xfe", b"\xfe\xff"))
                    head_utf16_enc = _detect_bomless_utf16(head_b) if not head_is_utf16_bom else None
                    if head_is_utf16_bom or head_utf16_enc:
                        head_b = head_b[: len(head_b) - (len(head_b) % 2)]
                        head_t, enc = decode_text_smart(head_b)
                        aligned_offset = tail_offset - (tail_offset % 2)
                        if aligned_offset != tail_offset:
                            with path.open("rb") as fh:
                                fh.seek(aligned_offset)
                                tail_b = fh.read(half)
                        tail_b = tail_b[: len(tail_b) - (len(tail_b) % 2)]
                        tail_enc = (
                            ("utf-16-le" if head_b.startswith(b"\xff\xfe") else "utf-16-be")
                            if head_is_utf16_bom
                            else (head_utf16_enc or "utf-16-le")
                        )
                        tail_t = tail_b.decode(tail_enc, errors="replace")
                    else:
                        head_trimmed = _trim_utf8_boundaries(head_b, trim_head=False, trim_tail=True)
                        head_t, enc = decode_text_smart(head_trimmed)
                        if enc in ("utf-8", "utf-8-sig"):
                            tail_trimmed = _trim_utf8_boundaries(tail_b, trim_head=True, trim_tail=False)
                            tail_t = tail_trimmed.decode("utf-8", errors="replace")
                        else:
                            tail_t, _ = decode_text_smart(tail_b)
                    combined = f"{head_t}\n\n... [大文件 {size_bytes} 字节，已跳过中间二进制区间] ...\n\n{tail_t}"
                    sliced, _, total_lines = smart_slice_text(combined, self.settings.max_extract_chars, add_line_numbers=False)
                    meta.update({"encoding": enc, "lines_sampled": total_lines, "truncated": True})
                    return "partial", "text-large-slice", sliced, meta, None

                with path.open("rb") as fh:
                    raw_text = fh.read(max_read)
                text, enc = decode_text_smart(raw_text)
                sliced, trunc, total_lines = smart_slice_text(text, self.settings.max_extract_chars, add_line_numbers=True)
                meta.update({"encoding": enc, "lines": total_lines, "truncated": trunc})
                return ("partial" if trunc else "ok"), f"text({enc})", sliced, meta, None

            if ext in PDF_EXTENSIONS:
                from pypdf import PdfReader

                reader = PdfReader(str(path))
                page_count = len(reader.pages)
                meta["pages"] = page_count
                parts: list[str] = []
                extracted_chars = 0
                for idx, page in enumerate(reader.pages, start=1):
                    txt = (page.extract_text() or "").strip()
                    if txt:
                        block = f"### Page {idx}\n{txt}"
                        parts.append(block)
                        extracted_chars += len(block)
                    if extracted_chars >= self.settings.max_extract_chars * 2:
                        break
                if not parts:
                    meta["ocr_available"] = self.ocr_provider is not None
                    return "scanned_pdf", "pypdf", f"[PDF 共 {page_count} 页，未提取到可选中文本，可能是扫描件（已预留 OCR 接口）]", meta, None
                joined = "\n\n".join(parts)
                sliced, trunc, _ = smart_slice_text(joined, self.settings.max_extract_chars)
                meta["truncated"] = trunc or len(parts) < page_count
                return ("partial" if meta["truncated"] else "ok"), "pypdf", sliced, meta, None

            if ext in DOCX_EXTENSIONS:
                from docx import Document

                doc = Document(str(path))
                blocks: list[str] = []
                for para in doc.paragraphs:
                    text = para.text.strip()
                    if not text:
                        continue
                    style = (para.style.name if para.style else "") or ""
                    if style.lower().startswith("heading"):
                        lvl = "".join(ch for ch in style if ch.isdigit()) or "2"
                        blocks.append(f"{'#' * min(int(lvl), 6)} {text}")
                    else:
                        blocks.append(text)
                for tidx, table in enumerate(doc.tables, start=1):
                    rows = [[c.text for c in row.cells] for row in table.rows]
                    md, _ = _markdown_table(rows, max_rows=30)
                    blocks.append(f"#### Table {tidx}\n{md}")
                joined = "\n\n".join(blocks)
                sliced, trunc, _ = smart_slice_text(joined, self.settings.max_extract_chars)
                meta.update({"paragraphs": len(doc.paragraphs), "tables": len(doc.tables), "truncated": trunc})
                return ("partial" if trunc else "ok"), "python-docx", sliced, meta, None

            if ext in XLSX_EXTENSIONS:
                from openpyxl import load_workbook

                wb = load_workbook(str(path), read_only=True, data_only=True)
                try:
                    sheet_names = list(wb.sheetnames)
                    meta["sheets"] = sheet_names
                    parts = []
                    for sname in sheet_names[:10]:
                        ws = wb[sname]
                        rows: list[list[Any]] = []
                        for ridx, row in enumerate(ws.iter_rows(values_only=True)):
                            if ridx >= 60:
                                break
                            rows.append(list(row))
                        md, trunc = _markdown_table(rows, max_rows=40)
                        parts.append(f"### Sheet: {sname}\n{md}")
                        if trunc:
                            meta["truncated"] = True
                    joined = "\n\n".join(parts)
                    sliced, s_trunc, _ = smart_slice_text(joined, self.settings.max_extract_chars)
                    meta["truncated"] = bool(meta.get("truncated") or s_trunc or len(sheet_names) > 10)
                    return ("partial" if meta["truncated"] else "ok"), "openpyxl", sliced, meta, None
                finally:
                    wb.close()

            if ext in PPTX_EXTENSIONS:
                from pptx import Presentation

                prs = Presentation(str(path))
                slides_out: list[str] = []
                for idx, slide in enumerate(prs.slides, start=1):
                    texts: list[str] = []
                    for shape in slide.shapes:
                        if getattr(shape, "has_text_frame", False):
                            t = shape.text_frame.text.strip()
                            if t:
                                texts.append(t)
                    notes = ""
                    if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                        notes = slide.notes_slide.notes_text_frame.text.strip()
                    block = f"### Slide {idx}\n" + "\n".join(texts)
                    if notes:
                        block += f"\n> 备注: {notes}"
                    slides_out.append(block)
                joined = "\n\n".join(slides_out)
                sliced, trunc, _ = smart_slice_text(joined, self.settings.max_extract_chars)
                meta.update({"slides": len(prs.slides), "truncated": trunc})
                return ("partial" if trunc else "ok"), "python-pptx", sliced, meta, None

            if ext in IMAGE_EXTENSIONS or mime_type.startswith("image/"):
                from PIL import Image, ImageOps

                with Image.open(path) as img:
                    img = ImageOps.exif_transpose(img)
                    w, h = img.size
                    fmt = img.format or ext.lstrip(".").upper()
                    meta.update({"width": w, "height": h, "format": fmt, "mode": img.mode, "is_image": True})
                    thumb_file = self.settings.thumbs_dir / f"{att_id}.jpg"
                    copy = img.copy()
                    copy.thumbnail((480, 480))
                    if copy.mode in ("RGBA", "LA", "P"):
                        bg = Image.new("RGB", copy.size, (255, 255, 255))
                        bg.paste(copy.convert("RGBA"), mask=copy.convert("RGBA").split()[-1])
                        copy = bg
                    elif copy.mode != "RGB":
                        copy = copy.convert("RGB")
                    copy.save(thumb_file, format="JPEG", quality=84)
                    thumb_path = str(thumb_file)

                ocr_text = ""
                if self.ocr_provider is not None:
                    try:
                        ocr_text = self.ocr_provider.extract_text(path).strip()
                    except Exception as exc:
                        meta["ocr_error"] = str(exc)
                summary = f"[图片 {original_name}: {fmt}, {w}x{h}px, {size_bytes} bytes]"
                if ocr_text:
                    summary += f"\nOCR 文本:\n{ocr_text}"
                    meta["ocr_used"] = True
                else:
                    summary += "\n（支持原图直传的 Harness 将直接查看原图；其他成员请结合文件名与路径描述）"
                return "ok", "pillow", summary, meta, thumb_path

            if ext in ZIP_EXTENSIONS:
                with zipfile.ZipFile(path, "r") as zf:
                    infos = zf.infolist()
                    meta["entry_count"] = len(infos)
                    lines = [f"ZIP 目录清单（共 {len(infos)} 项）:"]
                    for info in infos[:120]:
                        lines.append(f"- {info.filename} ({info.file_size} B)")
                    if len(infos) > 120:
                        lines.append(f"- ... 还有 {len(infos) - 120} 项")
                    # Peek small README / md / txt files
                    snippets: list[str] = []
                    for info in infos:
                        if info.is_dir() or info.file_size > 120_000:
                            continue
                        low = info.filename.lower()
                        if low.endswith(("readme.md", "readme.txt", ".md", ".txt", ".json")) and len(snippets) < 3:
                            try:
                                with zf.open(info) as zf_in:
                                    raw = zf_in.read(120_001)
                                if len(raw) > 120_000:
                                    continue
                                txt, enc = decode_text_smart(raw)
                                part, _, _ = smart_slice_text(txt, 2500)
                                snippets.append(f"#### 包内预览: {info.filename} ({enc})\n{part}")
                            except Exception:
                                pass
                    joined = "\n".join(lines)
                    if snippets:
                        joined += "\n\n" + "\n\n".join(snippets)
                    sliced, trunc, _ = smart_slice_text(joined, self.settings.max_extract_chars)
                    meta["truncated"] = trunc or len(infos) > 120
                    return ("partial" if meta["truncated"] else "ok"), "zipfile", sliced, meta, None

            # Heuristic fallback: try sniffing if file is actually plain text
            with path.open("rb") as fh:
                sample = fh.read(4096)
                if sample and b"\x00" not in sample:
                    rest = fh.read(1_000_000 - len(sample))
                    raw_fallback = sample + rest
                    if size_bytes > 1_000_000:
                        raw_fallback = _trim_utf8_boundaries(raw_fallback, trim_head=False, trim_tail=True)
                    text, enc = decode_text_smart(raw_fallback)
                    sliced, trunc, total_lines = smart_slice_text(text, self.settings.max_extract_chars, add_line_numbers=True)
                    meta.update({"encoding": enc, "lines": total_lines, "truncated": trunc})
                    return ("partial" if trunc else "ok"), f"text-sniff({enc})", sliced, meta, None

            return (
                "metadata_only",
                "binary-meta",
                f"[二进制文件 {original_name}: MIME={mime_type}, 大小={size_bytes} bytes, 扩展名={ext or '无'}]",
                meta,
                None,
            )
        except Exception as exc:
            meta["error"] = f"{type(exc).__name__}: {exc}"
            return "error", "error", f"[解析失败: {type(exc).__name__}: {exc}]", meta, thumb_path

    def ingest_upload(self, group_id: str, original_name: str, data: bytes, mime_type: str | None = None) -> Attachment:
        if len(data) > self.settings.max_upload_bytes:
            raise ValueError(f"文件过大（{len(data)} bytes），超过上限 {self.settings.max_upload_bytes} bytes")
        sha = _sha256_bytes(data)
        safe_name = _sanitize_filename(original_name)
        target_dir = self.settings.files_dir / sha[:2] / sha
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = target_dir / safe_name
        if not target_path.exists():
            target_path.write_bytes(data)

        guessed_mime = mime_type or mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
        att_id = f"att-{uuid.uuid4().hex[:10]}"
        status, parser_used, extracted, meta, thumb = self._parse_file(target_path, safe_name, guessed_mime, att_id)
        return Attachment(
            id=att_id,
            group_id=group_id,
            source_type="upload",
            sha256=sha,
            original_name=safe_name,
            mime_type=guessed_mime,
            size_bytes=len(data),
            storage_path=str(target_path),
            thumb_path=thumb,
            parse_status=status,
            parser_used=parser_used,
            extracted_text=extracted,
            extracted_meta=meta,
            created_at=utc_now(),
        )

    def ingest_local_ref(self, group_id: str, local_path: str) -> Attachment:
        """Reference an arbitrary local file path in-place (read-only, no copy)."""
        p = Path(local_path.strip().strip('"').strip("'")).expanduser()
        resolved = p.resolve() if p.exists() else p
        name = resolved.name or str(resolved)
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        att_id = f"att-{uuid.uuid4().hex[:10]}"
        sha = _sha256_file(resolved) if resolved.is_file() and resolved.stat().st_size <= 50 * 1024 * 1024 else ""
        size = resolved.stat().st_size if resolved.is_file() else 0
        status, parser_used, extracted, meta, thumb = self._parse_file(resolved, name, mime, att_id)
        return Attachment(
            id=att_id,
            group_id=group_id,
            source_type="local_ref",
            sha256=sha,
            original_name=name,
            mime_type=mime,
            size_bytes=size,
            storage_path=str(resolved),
            thumb_path=thumb,
            parse_status=status,
            parser_used=parser_used,
            extracted_text=extracted,
            extracted_meta=meta,
            created_at=utc_now(),
        )

    def reparse(self, att: Attachment) -> tuple[str, str, str, dict[str, Any], str | None]:
        return self._parse_file(Path(att.storage_path), att.original_name, att.mime_type, att.id)

    def remove_thumb_if_exists(self, thumb_path: str | None) -> None:
        if thumb_path:
            p = Path(thumb_path)
            if p.exists() and str(p.resolve()).startswith(str(self.settings.thumbs_dir.resolve())):
                p.unlink(missing_ok=True)
