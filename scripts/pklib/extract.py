"""Deterministic text extraction for TXT/MD, PDF and images (spec 03 §4).

- Text files: decode chain utf-8-sig → utf-8 → utf-16 → latin-1.
- PDF: ``pdftotext -layout`` when present, else pure-Python ``pypdf``.
  Page boundaries are preserved via form feeds. A near-empty result is marked
  ``needs_ocr`` (scanned PDF); M1 does not OCR PDFs.
- Images: Tesseract (configurable engine path). OCR text is machine-extracted
  and never claimed exact. A failed or unavailable OCR records
  ``extraction_status: failed`` with a warning while the source record stays.

Extraction outputs: ``archive/extracted/<source_id>.txt`` and
``archive/extracted/<source_id>.json`` (metadata per spec 02 §3).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional

from .db import now_iso
from .ingest import hash_file

# Technical values that must never be trusted from OCR/extraction alone.
TECH_PATTERNS = [
    re.compile(
        r"\d+(?:\.\d+)?\s*(?:mm²|mm2|m²|cm|km|mm|kA|A|kV|V|kW|kVA|VA|W|Hz|kHz|MHz)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bIP[0-9]{2}\b"),
    re.compile(r"\b(?:IEC|BS|AS|NF|DIN|EN|IS)\s?-?\d{3,6}(?:\.\d+)?\b"),
    re.compile(r"\b\d+\s?x\s?\d+(?:\.\d+)?\s?(?:mm|MM|m²|mm²)\b", re.IGNORECASE),
]

EMPTY_THRESHOLD_CHARS = 40  # below this, a PDF extraction is treated as scanned


def decode_text(data: bytes) -> tuple[str, str, list[str]]:
    warnings: list[str] = []
    for enc in ("utf-8-sig", "utf-8", "utf-16", "latin-1"):
        try:
            return data.decode(enc), enc, warnings
        except (UnicodeDecodeError, UnicodeError):
            continue
    return data.decode("utf-8", "replace"), "utf-8(replace)", warnings + [
        "decode_fallback_replace"
    ]


def technical_value_flags(text: str) -> list[str]:
    found: list[str] = []
    for pattern in TECH_PATTERNS:
        for match in pattern.findall(text):
            literal = match.strip()
            if literal not in found:
                found.append(literal)
    return found


def _write_outputs(
    cfg, source_id: str, text: Optional[str], metadata: dict
) -> Optional[str]:
    extracted_dir = cfg.path("extracted")
    extracted_dir.mkdir(parents=True, exist_ok=True)
    meta_path = extracted_dir / f"{source_id}.json"
    meta_path.write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if text is None:
        return None
    txt_path = extracted_dir / f"{source_id}.txt"
    txt_path.write_text(text, encoding="utf-8")
    return cfg.rel("extracted") + f"/{source_id}.txt"


def _extract_text_file(path: Path) -> tuple[str, str, list[str]]:
    data = Path(path).read_bytes()
    text, encoding, warnings = decode_text(data)
    return text, encoding, warnings


def _extract_pdf(path: Path) -> tuple[str, str, list[str]]:
    warnings: list[str] = []
    exe = shutil.which("pdftotext")
    if exe:
        out_path = Path(path).with_suffix(".pkout.txt")
        try:
            proc = subprocess.run(
                [exe, "-layout", str(path), str(out_path)],
                capture_output=True,
                timeout=300,
            )
            if proc.returncode == 0:
                return out_path.read_text(errors="replace"), "pdftotext", warnings
            warnings.append(
                f"pdftotext_failed:{proc.stderr.decode(errors='replace').strip()[:200]}"
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            warnings.append(f"pdftotext_error:{exc}")
        finally:
            out_path.unlink(missing_ok=True)
    # Pure-Python fallback.
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        pages = [(page.extract_text() or "") for page in reader.pages]
        return "\x0c".join(pages), "pypdf", warnings
    except Exception as exc:  # noqa: BLE001 - record and preserve the source
        warnings.append(f"pypdf_failed:{exc}")
        return "", "none", warnings


def _parse_tsv(raw: str) -> tuple[str, list[int]]:
    """Rebuild lines from tesseract TSV output; return (text, confidences)."""
    lines = raw.splitlines()
    if not lines:
        return "", []
    header = lines[0].split("\t")
    idx = {name: i for i, name in enumerate(header)}
    if "text" not in idx or "conf" not in idx:
        return "", []
    words_by_line: dict[tuple, list[str]] = {}
    confs: list[int] = []
    for line in lines[1:]:
        cells = line.split("\t")
        if len(cells) != len(header):
            continue
        level = cells[idx.get("level", 0)]
        if level != "5":  # word level
            continue
        conf = cells[idx["conf"]]
        text = cells[idx["text"]].strip()
        if not text:
            continue
        key = (
            cells[idx["page_num"]],
            cells[idx["block_num"]],
            cells[idx["par_num"]],
            cells[idx["line_num"]],
        )
        words_by_line.setdefault(key, []).append(text)
        if conf.isdigit():
            confs.append(int(conf))
    text = "\n".join(" ".join(words) for _, words in sorted(words_by_line.items()))
    return text, confs


def _ocr_image(cfg, path: Path) -> tuple[Optional[str], str, list[str], Optional[float]]:
    """Return (text or None, method, warnings, avg confidence)."""
    ocr = cfg.raw["ocr"]
    if not ocr.get("enabled", True):
        return None, "disabled", ["ocr_disabled"], None
    engine = str(ocr["engine"])
    langs = str(ocr["languages"])
    exe = engine if os.path.isabs(engine) else shutil.which(engine)
    if not exe or not Path(exe).exists():
        return None, "none", [f"ocr_unavailable:{engine}"], None
    try:
        proc = subprocess.run(
            [exe, str(path), "stdout", "-l", langs, "--psm", "6", "tsv"],
            capture_output=True,
            timeout=300,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return None, "none", [f"ocr_error:{exc}"], None
    if proc.returncode != 0:
        return (
            None,
            "none",
            [f"ocr_failed:{proc.stderr.decode(errors='replace').strip()[:200]}"],
            None,
        )
    text, confs = _parse_tsv(proc.stdout.decode("utf-8", "replace"))
    warnings: list[str] = []
    avg = (sum(confs) / len(confs)) if confs else None
    threshold = float(ocr.get("low_confidence_threshold", 60))
    if avg is not None and ocr.get("flag_low_confidence", True) and avg < threshold:
        warnings.append(f"low_ocr_confidence:{avg:.1f}")
    return text, f"{engine} tsv", warnings, avg


def extract_source(cfg, row: dict, source_path: Path) -> dict:
    """Extract one archived source. Returns the updated metadata dict.

    ``row`` is the source record as inserted (dict). Never raises for
    extraction problems: failures are recorded in status and warnings so the
    source is preserved (spec Milestone 1 acceptance).
    """
    metadata: dict = dict(row.get("metadata_json") or {})
    warnings: list[str] = list(metadata.get("extraction_warnings") or [])
    status = "failed"
    text: Optional[str] = None
    method = "none"
    encoding: Optional[str] = None
    pages: Optional[int] = None
    avg_conf: Optional[float] = None
    source_type = row["source_type"]
    archived = cfg.root / row["stored_path"]

    try:
        if source_type in ("text", "markdown"):
            text, encoding, decode_warnings = _extract_text_file(archived)
            warnings.extend(decode_warnings)
            method = "decode"
        elif source_type == "pdf":
            text, method, pdf_warnings = _extract_pdf(archived)
            warnings.extend(pdf_warnings)
            if text:
                if method == "pdftotext":
                    # pdftotext emits a form feed after every page.
                    pages = text.count("\x0c") or 1
                else:  # pypdf joins pages with a single form feed.
                    pages = text.count("\x0c") + 1
            else:
                pages = None
            if text is not None and len(text.replace("\x0c", "").strip()) < EMPTY_THRESHOLD_CHARS:
                text = None
                pages = None
                warnings.append("scanned_pdf")
        elif source_type == "screenshot":
            text, method, ocr_warnings, avg_conf = _ocr_image(cfg, archived)
            warnings.extend(ocr_warnings)
        else:
            warnings.append(f"unsupported_source_type:{source_type}")
    except Exception as exc:  # noqa: BLE001 - preserve source, record failure
        warnings.append(f"extraction_error:{type(exc).__name__}:{exc}")

    # Status decision.
    if text is None:
        if "scanned_pdf" in warnings:
            status = "needs_ocr"
        elif "ocr_unavailable" in str(warnings) or "ocr_disabled" in warnings or "ocr_failed" in str(warnings) or "ocr_error" in str(warnings):
            status = "failed"
        else:
            status = "failed"
    else:
        if not text.strip():
            status = "review"
            warnings.append("empty_extraction")
        else:
            status = "complete"

    metadata.update(
        {
            "extraction_status": status,
            "extraction_method": method,
            "extraction_warnings": warnings,
            "machine_extracted": source_type != "text" and source_type != "markdown",
        }
    )
    if encoding is not None:
        metadata["encoding"] = encoding
    if pages is not None:
        metadata["pages"] = pages
    if avg_conf is not None:
        metadata["ocr_confidence_avg"] = round(avg_conf, 1)
    flags = technical_value_flags(text) if text else []
    if flags:
        metadata["technical_value_flags"] = flags
    needs_tech_review = bool(flags) and (
        source_type in ("text", "markdown", "pdf")
        or source_type == "screenshot"
        and cfg.raw["ocr"].get("technical_value_review_required", True)
    )
    if status == "review" or needs_tech_review:
        metadata["technical_value_review"] = True

    stored_rel = _write_outputs(cfg, row["id"], text, metadata)
    metadata["extracted_path"] = stored_rel
    return {"status": status, "metadata": metadata, "extracted_path": stored_rel}


def verify_archive(stored_path: Path, expected_sha256: str) -> bool:
    """Re-hash the archived copy; the archive must equal the original bytes."""
    try:
        return hash_file(stored_path) == expected_sha256
    except OSError:
        return False
