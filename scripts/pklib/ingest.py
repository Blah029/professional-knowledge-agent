"""MIME sniffing, hashing, quarantining and the immutable archive copy.

Original bytes are never modified. The archived copy is written to a temp
file, fsynced, atomically renamed, then re-hashed and compared with the
original before the source is marked archived (spec 03 §3 step 7).
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
from datetime import datetime
from pathlib import Path

MIME_SOURCE_TYPE = {
    "image/png": "screenshot",
    "image/jpeg": "screenshot",
    "image/webp": "screenshot",
    "text/plain": "text",
    "text/markdown": "markdown",
    "application/pdf": "pdf",
}

ALLOWED_MIMES = frozenset(MIME_SOURCE_TYPE)

_SNIFF_BYTES = 65536


def sniff_mime(path: Path) -> tuple[str, list[str]]:
    """Determine the MIME type from file content, not extension alone."""
    warnings: list[str] = []
    data = Path(path).read_bytes()[:_SNIFF_BYTES]
    if data.startswith(b"%PDF-"):
        return "application/pdf", warnings
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", warnings
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg", warnings
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", warnings
    # Text heuristic: must decode as UTF-8 with very few control characters.
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return "unknown", warnings
    controls = sum(
        1 for ch in text if ord(ch) < 32 and ch not in "\t\n\r\x0c"
    )
    if controls / max(len(text), 1) < 0.01:
        ext = Path(path).suffix.lower()
        if ext == ".md":
            return "text/markdown", warnings
        return "text/plain", warnings
    return "unknown", warnings


def extension_hint(name: str) -> str | None:
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".txt": "text/plain",
        ".md": "text/markdown",
        ".pdf": "application/pdf",
    }.get(Path(name).suffix.lower())


def hash_file(path: Path) -> str:
    """Streaming SHA-256 of the file bytes."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def safe_name(name: str) -> str:
    """Sanitize an original filename for archive storage (no traversal)."""
    name = Path(name).name  # drop any directory components
    name = re.sub(r"[^\w.\-]+", "_", name, flags=re.UNICODE)
    name = name.lstrip(".") or "unnamed"
    return name[:150]


def quarantine(src: Path, rejected_dir: Path) -> Path:
    """Move an unsupported file to the rejected folder. Never delete."""
    src = Path(src)
    rejected_dir = Path(rejected_dir)
    rejected_dir.mkdir(parents=True, exist_ok=True)
    dst = rejected_dir / safe_name(src.name)
    if dst.exists():
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        dst = rejected_dir / f"{dst.stem}_{stamp}{dst.suffix}"
    os.replace(src, dst)
    return dst


def archive_copy(src: Path, dst: Path) -> None:
    """Copy bytes immutably: temp file in the same directory, fsync, rename."""
    src = Path(src)
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    with open(src, "rb") as f1, open(tmp, "wb") as f2:
        shutil.copyfileobj(f1, f2, length=1 << 20)
        f2.flush()
        os.fsync(f2.fileno())
    os.replace(tmp, dst)


def archive_target(cfg, source_id: str, original_name: str) -> Path:
    """archive/sources/YYYY/MM/<source_id>_<safe-original-name>"""
    stamp = source_id.split("-")[1]  # YYYYMMDD
    return (
        cfg.path("sources")
        / stamp[0:4]
        / stamp[4:6]
        / f"{source_id}_{safe_name(original_name)}"
    )
