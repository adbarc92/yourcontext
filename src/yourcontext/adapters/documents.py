"""Pure-Python Stage 1 adapter for loose documents (PDF, DOCX, HTML, MD/TXT) and code artifacts."""

from __future__ import annotations

import re
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import BinaryIO

from docx import Document as DocxDocument
from pypdf import PdfReader

from yourcontext.adapters import (
    NormalizedDoc,
    entry_display_relpath,
    entry_source_hash,
    make_doc_id,
    normalize_timestamp,
)
from yourcontext.config import PipelineConfig
from yourcontext.db import ManifestEntry

_SKIP_HTML_TAGS: frozenset[str] = frozenset({"script", "style", "noscript", "head"})
_BLOCK_HTML_TAGS: frozenset[str] = frozenset(
    {"p", "div", "br", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "section", "article"}
)
_MULTI_BLANK_RE = re.compile(r"\n{3,}")


class _CleanHtmlExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _SKIP_HTML_TAGS:
            self._skip_depth += 1
        elif t in _BLOCK_HTML_TAGS and self._skip_depth == 0:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_HTML_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t in _BLOCK_HTML_TAGS and self._skip_depth == 0:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_text(self) -> str:
        raw = "".join(self._chunks)
        lines = [line.strip() for line in raw.splitlines()]
        joined = "\n".join(lines)
        return _MULTI_BLANK_RE.sub("\n\n", joined).strip()


def _extract_pdf_text(stream: BinaryIO, max_chars: int) -> tuple[str, bool]:
    try:
        reader = PdfReader(stream)
        if reader.is_encrypted:
            return ("_Encrypted PDF; text extraction skipped._", True)
        pages_text: list[str] = []
        non_ws_chars = 0
        total_chars = 0
        truncated = False
        for idx, page in enumerate(reader.pages):
            txt = (page.extract_text() or "").strip()
            non_ws_chars += len("".join(txt.split()))
            if txt and not truncated:
                block = f"## Page {idx + 1}\n\n{txt}"
                if total_chars + len(block) > max_chars:
                    remaining = max(0, max_chars - total_chars)
                    if remaining > 0:
                        pages_text.append(block[:remaining])
                    pages_text.append("> [Truncated: original file exceeded inline text limit]")
                    truncated = True
                else:
                    pages_text.append(block)
                    total_chars += len(block)
        page_count = len(reader.pages)
        needs_ocr = page_count > 0 and (non_ws_chars < 50 or (non_ws_chars / page_count) < 40)
        body = "\n\n".join(pages_text) if pages_text else "_No extractable text layer (needs OCR)._"
        return (body, needs_ocr)
    except Exception:
        return ("_PDF extraction failed (corrupt or unsupported structure)._", True)


def _extract_docx_text(stream: BinaryIO, max_chars: int) -> str:
    try:
        doc = DocxDocument(stream)
        parts: list[str] = []
        total_chars = 0
        for para in doc.paragraphs:
            txt = para.text.strip()
            if txt:
                if total_chars + len(txt) > max_chars:
                    parts.append("> [Truncated: original file exceeded inline text limit]")
                    return "\n\n".join(parts)
                parts.append(txt)
                total_chars += len(txt)
        for table in doc.tables:
            for row in table.rows:
                cells = [c.text.strip() for c in row.cells if c.text.strip()]
                if cells:
                    row_txt = " | ".join(cells)
                    if total_chars + len(row_txt) > max_chars:
                        parts.append("> [Truncated: original file exceeded inline text limit]")
                        return "\n\n".join(parts)
                    parts.append(row_txt)
                    total_chars += len(row_txt)
        return "\n\n".join(parts)
    except Exception:
        return "_DOCX extraction failed (corrupt or unsupported structure)._"


def _extract_html_text(raw_bytes: bytes) -> str:
    parser = _CleanHtmlExtractor()
    parser.feed(raw_bytes.decode("utf-8", errors="replace"))
    parser.close()
    return parser.get_text()


class DocumentArtifactAdapter:
    """Adapter for loose documents (PDF, DOCX, HTML, MD/TXT) and code/config artifacts."""

    name = "document_artifact"

    def can_handle(self, entry: ManifestEntry, stream: BinaryIO) -> bool:
        return entry.adapter_bucket in {"document", "artifact", "anthropic_export"}

    def extract(
        self,
        entry: ManifestEntry,
        stream: BinaryIO,
        *,
        config: PipelineConfig,
        asset_ref: str | None = None,
    ) -> Iterator[NormalizedDoc]:
        rel_display = entry_display_relpath(entry)
        src_hash = entry_source_hash(entry)
        filename = PurePosixPath(entry.relpath).name
        ts = normalize_timestamp(entry.mtime_iso)
        ext = entry.extension.lower()

        is_document = entry.adapter_bucket == "document"
        source_type = "document" if is_document else "artifact"
        archive_subdir = "documents" if is_document else "artifacts"
        needs_ocr = False

        if ext == ".pdf":
            body_text, needs_ocr = _extract_pdf_text(stream, config.max_inline_text_bytes)
        elif ext == ".docx":
            body_text = _extract_docx_text(stream, config.max_inline_text_bytes)
        elif ext == ".doc":
            body_text = (
                "_Legacy binary .doc format; pure-Python extraction skipped (see raw asset)._"
            )
            needs_ocr = True
        elif ext in {".html", ".htm"}:
            raw = stream.read(config.max_inline_text_bytes + 1)
            truncated = len(raw) > config.max_inline_text_bytes
            if truncated:
                raw = raw[: config.max_inline_text_bytes]
            body_text = _extract_html_text(raw)
            if truncated:
                body_text += "\n\n> [Truncated: original file exceeded inline text limit]"
        else:
            raw = stream.read(config.max_inline_text_bytes + 1)
            truncated = len(raw) > config.max_inline_text_bytes
            if truncated:
                raw = raw[: config.max_inline_text_bytes]
            decoded = raw.decode("utf-8", errors="replace").strip()
            if not is_document and ext != ".md" and decoded:
                lang = ext.lstrip(".")
                fence = "~~~~" if "```" in decoded else "```"
                body_text = f"{fence}{lang}\n{decoded}\n{fence}"
            else:
                body_text = decoded
            if truncated:
                body_text += "\n\n> [Truncated: original file exceeded inline text limit]"

        markdown = f"# {filename}\n\n{body_text}\n" if body_text else f"# {filename}\n"
        yield NormalizedDoc(
            doc_id=make_doc_id("doc", src_hash),
            logical_id=None,
            source_type=source_type,
            archive_subdir=archive_subdir,
            title=filename,
            created_at=ts,
            updated_at=ts,
            body_markdown=markdown,
            source_hash=src_hash,
            source_relpath=rel_display,
            needs_ocr=needs_ocr,
            asset_ref=asset_ref,
            message_count=1 if body_text else 0,
            size_bytes=entry.size_bytes,
        )
