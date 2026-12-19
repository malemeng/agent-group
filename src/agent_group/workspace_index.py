"""Fast, bounded, read-only workspace inspector for prompt context enrichment."""

from __future__ import annotations

import os
import re
from pathlib import Path

_SKIP_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".next",
        ".turbo",
        ".tox",
        ".idea",
        ".vs",
        "target",
        "browser_profile",
        "Cache",
        "Code Cache",
        "GPUCache",
        "Crashpad",
        "ShaderCache",
        "Service Worker",
    }
)

_BINARY_EXTS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".ico",
        ".svg",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".7z",
        ".rar",
        ".exe",
        ".dll",
        ".so",
        ".dylib",
        ".pyd",
        ".whl",
        ".pyc",
        ".pyo",
        ".db",
        ".sqlite",
        ".sqlite3",
        ".db-wal",
        ".db-shm",
        ".wal",
        ".shm",
        ".mp3",
        ".wav",
        ".mp4",
        ".mov",
        ".avi",
        ".mkv",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".eot",
        ".class",
        ".jar",
        ".bin",
        ".dat",
        ".o",
        ".a",
        ".lib",
        ".obj",
    }
)

_STOP_WORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "have",
        "what",
        "when",
        "where",
        "which",
        "will",
        "into",
        "about",
        "would",
        "could",
        "should",
        "there",
        "their",
        "them",
        "then",
        "than",
        "also",
        "just",
        "like",
        "make",
        "does",
        "need",
        "look",
        "check",
        "help",
        "please",
        "true",
        "false",
        "none",
        "null",
        "def",
        "class",
        "return",
        "import",
        "async",
        "await",
        "agy",
        "dsh",
        "codex",
        "qoder",
        "all",
    }
)

_TOKEN_RE = re.compile(r"[A-Za-z0-9_./\\-]{2,}")
_MAX_TREE_DEPTH = 3
_MAX_TREE_ENTRIES = 120
_MAX_MATCH_FILES = 3
_MAX_SEARCH_FILES = 400
_MAX_FILE_BYTES = 256 * 1024
_MAX_SNIPPET_LINES = 5
_MAX_LINE_CHARS = 180


def _is_binary_ext(name: str) -> bool:
    low = name.lower()
    for ext in _BINARY_EXTS:
        if low.endswith(ext):
            return True
    return False


def _read_text_bounded(path: Path, max_bytes: int = _MAX_FILE_BYTES) -> str | None:
    try:
        st = path.stat()
        if st.st_size > max_bytes:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw[:4096]:
        return None
    for enc in ("utf-8", "utf-8-sig", "gb18030", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return None


def _extract_keywords(query: str) -> list[str]:
    if not query:
        return []
    # Strip @mentions so member names don't hijack file search
    cleaned = re.sub(r"(?<![A-Za-z0-9._%+-])@[A-Za-z0-9_-]+", " ", query)
    raw_tokens = _TOKEN_RE.findall(cleaned)
    scored: dict[str, tuple[int, str]] = {}
    for tok in raw_tokens:
        norm = tok.strip(".,;:!?()[]{}'\"`\\").replace("\\", "/")
        if not norm:
            continue
        low = norm.lower()
        if low in _STOP_WORDS or len(low) < 3:
            continue
        is_path_or_file = ("." in norm and not norm.startswith(".") and not norm.endswith(".")) or "/" in norm
        priority = 100 if is_path_or_file else 10
        if "_" in norm:
            priority += 20
        priority += min(len(low), 24)
        prev = scored.get(low)
        if prev is None or priority > prev[0]:
            scored[low] = (priority, norm)
    ordered = sorted(scored.values(), key=lambda x: (-x[0], -len(x[1]), x[1]))
    return [item[1] for item in ordered[:8]]


def _walk_tree(root: Path, *, max_depth: int = _MAX_TREE_DEPTH, max_entries: int = _MAX_TREE_ENTRIES) -> tuple[list[str], bool]:
    """Collect a balanced directory tree so one crowded subdir cannot hide top-level siblings."""
    lines: list[str] = []
    truncated = False
    max_per_subdir = 24

    def _visit(directory: Path, depth: int, prefix: str) -> None:
        nonlocal truncated
        if truncated or depth > max_depth:
            return
        try:
            with os.scandir(directory) as it:
                entries = list(it)
        except OSError:
            return
        entries.sort(key=lambda e: (not _safe_is_dir(e), e.name.lower()))
        shown_here = 0
        hidden_here = 0
        for entry in entries:
            if len(lines) >= max_entries:
                truncated = True
                return
            name = entry.name
            is_dir = _safe_is_dir(entry)
            if is_dir:
                if name in _SKIP_DIRS:
                    continue
                if depth >= 2 and shown_here >= max_per_subdir:
                    hidden_here += 1
                    continue
                lines.append(f"{prefix}{name}/")
                shown_here += 1
                if depth < max_depth:
                    _visit(Path(entry.path), depth + 1, prefix + "  ")
            else:
                if _is_binary_ext(name):
                    continue
                if depth >= 2 and shown_here >= max_per_subdir:
                    hidden_here += 1
                    continue
                lines.append(f"{prefix}{name}")
                shown_here += 1
        if hidden_here > 0 and len(lines) < max_entries:
            lines.append(f"{prefix}... (+{hidden_here} 项)")

    _visit(root, 1, "")
    return lines, truncated


def _safe_is_dir(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_dir(follow_symlinks=False)
    except OSError:
        return False


def _safe_is_file(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_file(follow_symlinks=False)
    except OSError:
        return False


_PREFERRED_CODE_EXTS = frozenset(
    {
        ".py",
        ".js",
        ".ts",
        ".jsx",
        ".tsx",
        ".mjs",
        ".cjs",
        ".html",
        ".css",
        ".md",
        ".yaml",
        ".yml",
        ".toml",
        ".json",
        ".sql",
        ".sh",
        ".ps1",
        ".cmd",
        ".bat",
        ".go",
        ".rs",
        ".java",
        ".c",
        ".cpp",
        ".h",
        ".hpp",
        ".txt",
        ".ini",
        ".cfg",
    }
)


def _iter_candidate_files(root: Path, *, max_files: int = _MAX_SEARCH_FILES) -> list[tuple[str, Path]]:
    results: list[tuple[str, Path]] = []
    fallback: list[tuple[str, Path]] = []
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack and len(results) < max_files:
        current, depth = stack.pop()
        if depth > 5:
            continue
        try:
            with os.scandir(current) as it:
                entries = list(it)
        except OSError:
            continue
        dirs: list[Path] = []
        files: list[Path] = []
        for entry in entries:
            if _safe_is_dir(entry):
                if entry.name not in _SKIP_DIRS:
                    dirs.append(Path(entry.path))
            elif _safe_is_file(entry):
                if not _is_binary_ext(entry.name):
                    files.append(Path(entry.path))
        files.sort(key=lambda p: p.name.lower())
        dirs.sort(key=lambda p: p.name.lower(), reverse=True)
        for fp in files:
            if len(results) >= max_files:
                break
            try:
                rel = fp.relative_to(root).as_posix()
            except ValueError:
                rel = fp.name
            if fp.suffix.lower() in _PREFERRED_CODE_EXTS:
                results.append((rel, fp))
            elif len(fallback) < max_files // 4:
                fallback.append((rel, fp))
        for dp in dirs:
            stack.append((dp, depth + 1))
    if len(results) < max_files and fallback:
        results.extend(fallback[: max_files - len(results)])
    return results


def _format_snippet(text: str, keywords: list[str], *, max_lines: int = _MAX_SNIPPET_LINES) -> str:
    lines = text.splitlines()
    if not lines:
        return ""
    kw_lows = [k.lower() for k in keywords if "/" not in k]
    if not kw_lows:
        kw_lows = [k.lower().split("/")[-1] for k in keywords]
    matched_indices: list[int] = []
    for idx, line in enumerate(lines):
        llow = line.lower()
        if any(k and k in llow for k in kw_lows):
            matched_indices.append(idx)
            if len(matched_indices) >= max_lines:
                break

    if not matched_indices:
        # Filename match with no keyword inside body -> show concise file head
        selected = list(range(min(len(lines), max_lines)))
    else:
        # Include 1 line of context around top matches while keeping output tight
        idx_set: set[int] = set()
        for mi in matched_indices[:3]:
            for cand in (mi - 1, mi, mi + 1):
                if 0 <= cand < len(lines):
                    idx_set.add(cand)
        selected = sorted(idx_set)[: max_lines + 3]

    out: list[str] = []
    prev = -2
    for idx in selected:
        if prev >= 0 and idx > prev + 1:
            out.append("  ...")
        snippet_line = lines[idx].rstrip()
        if len(snippet_line) > _MAX_LINE_CHARS:
            snippet_line = snippet_line[:_MAX_LINE_CHARS] + " ..."
        out.append(f"  L{idx + 1}: {snippet_line}")
        prev = idx
    return "\n".join(out)


def _find_matching_snippets(root: Path, keywords: list[str], *, max_files: int = _MAX_MATCH_FILES) -> list[str]:
    if not keywords:
        return []
    candidates = _iter_candidate_files(root)
    scored: list[tuple[int, str, Path]] = []

    kw_lows = [k.lower() for k in keywords]
    base_kws = [k.split("/")[-1] for k in kw_lows]

    for rel, path in candidates:
        rel_low = rel.lower()
        name_low = path.name.lower()
        score = 0
        for kw, base_kw in zip(kw_lows, base_kws):
            if name_low == kw or name_low == base_kw:
                score += 100
            elif rel_low.endswith(kw):
                score += 80
            elif base_kw and base_kw in name_low:
                score += 40
            elif kw in rel_low:
                score += 20
        if score > 0:
            scored.append((score, rel, path))

    scored.sort(key=lambda item: (-item[0], len(item[1]), item[1]))
    chosen: list[tuple[str, Path, str]] = []
    seen_rels: set[str] = set()

    for _score, rel, path in scored:
        if len(chosen) >= max_files:
            break
        text = _read_text_bounded(path)
        if text is None:
            continue
        chosen.append((rel, path, text))
        seen_rels.add(rel)

    # If filename matching found fewer than max_files, do bounded content search.
    if len(chosen) < max_files:
        content_kws = [k.split("/")[-1] for k in kw_lows if len(k.split("/")[-1]) >= 4]
        if content_kws:
            for rel, path in candidates:
                if len(chosen) >= max_files:
                    break
                if rel in seen_rels:
                    continue
                text = _read_text_bounded(path)
                if text is None:
                    continue
                tlow = text.lower()
                if any(ck in tlow for ck in content_kws):
                    chosen.append((rel, path, text))
                    seen_rels.add(rel)

    blocks: list[str] = []
    for rel, _path, text in chosen:
        snip = _format_snippet(text, keywords)
        if snip:
            blocks.append(f"- {rel}\n{snip}")
    return blocks


def build_workspace_context(workspace_path: str, query: str = "", max_chars: int = 6000) -> str:
    """Return a concise, read-only directory tree and optional matching snippets.

    Never raises on huge, missing, or unreadable directories.
    """
    if not workspace_path or max_chars <= 0:
        return ""
    try:
        root = Path(workspace_path)
        if not root.exists() or not root.is_dir():
            return ""
    except OSError:
        return ""

    # Reserve part of the budget for matching snippets when a query is present
    keywords = _extract_keywords(query)
    snippets: list[str] = []
    if keywords and max_chars >= 800:
        try:
            snippets = _find_matching_snippets(root, keywords, max_files=_MAX_MATCH_FILES)
        except OSError:
            snippets = []

    tree_budget = max_chars // 2 if snippets else max_chars
    try:
        tree_lines, truncated = _walk_tree(root, max_depth=_MAX_TREE_DEPTH, max_entries=_MAX_TREE_ENTRIES)
    except OSError:
        tree_lines, truncated = [], False

    parts: list[str] = []
    if tree_lines:
        header = f"工作区目录结构（{root}，depth<={_MAX_TREE_DEPTH}，已跳过常见构建/缓存/二进制文件）:"
        tree_text = "\n".join(tree_lines)
        if truncated:
            tree_text += f"\n... (已截断，仅展示前 {_MAX_TREE_ENTRIES} 项)"
        block = f"{header}\n{tree_text}"
        if len(block) > tree_budget:
            block = block[: max(120, tree_budget - 30)].rstrip() + "\n... (目录树已截断)"
        parts.append(block)

    if snippets:
        snip_block = "关键词匹配片段（只读预览）:\n" + "\n\n".join(snippets)
        parts.append(snip_block)

    combined = "\n\n".join(parts).strip()
    if len(combined) > max_chars:
        combined = combined[: max(0, max_chars - 24)].rstrip() + "\n... (索引内容已截断)"
    return combined
