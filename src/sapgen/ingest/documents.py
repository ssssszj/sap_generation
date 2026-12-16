from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar

from docx import Document
from pypdf import PdfReader

from sapgen.ingest.pdf_fields import FormField, form_text, pdf_pages


@dataclass(frozen=True, slots=True)
class EvidenceChunk:
    source_id: str
    document_name: str
    locator: str
    text: str
    section: str = ""
    fields: tuple[FormField, ...] = ()


@dataclass(slots=True)
class EvidenceCorpus:
    chunks: list[EvidenceChunk] = field(default_factory=list)

    requests: list[dict] = field(default_factory=list)
    document_names: list[str] = field(default_factory=list)

    def to_prompt(self, max_chars: int | None = None) -> str:
        """Serialize all indexed content, or balance files for an explicit legacy limit."""
        from sapgen.ingest.selection import render, select

        if max_chars is None:
            return "".join(render(item) for item in self.chunks)
        return select(self.chunks, (), max_chars, measure=len)[0]

    def search(self, terms: list[str], limit: int = 8) -> list[EvidenceChunk]:
        lowered = [term.lower() for term in terms]
        scored = []
        for chunk in self.chunks:
            text = chunk.text.lower()
            score = sum(text.count(term) for term in lowered)
            if score:
                scored.append((score, chunk))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [chunk for _, chunk in scored[:limit]]

    def relevant_prompt(
        self,
        terms: list[str],
        *,
        max_chars: int | None = None,
        include_first: int = 2,
    ) -> str:
        """Compatibility wrapper for callers with an explicit character limit."""
        from sapgen.ingest.selection import select

        limit = max_chars if max_chars is not None else len(self.to_prompt())
        return select(self.chunks, terms, limit, measure=len, include_first=include_first)[0]


class DocumentIngestor:
    supported_suffixes: ClassVar[set[str]] = {".docx", ".pdf", ".txt", ".md"}

    def ingest(self, paths: list[Path]) -> EvidenceCorpus:
        corpus = EvidenceCorpus()
        for path in paths:
            resolved = path.resolve()
            if not resolved.exists():
                raise FileNotFoundError(resolved)
            suffix = resolved.suffix.lower()
            if suffix not in self.supported_suffixes:
                raise ValueError(f"Unsupported input format: {resolved.suffix}")
            corpus.document_names.append(resolved.name)
            source_id = hashlib.sha256(resolved.read_bytes()).hexdigest()[:16]
            if suffix == ".docx":
                corpus.chunks.extend(self._docx_chunks(resolved, source_id))
            elif suffix == ".pdf":
                corpus.chunks.extend(self._pdf_chunks(resolved, source_id))
            else:
                corpus.chunks.extend(self._text_chunks(resolved, source_id))
        return corpus

    @staticmethod
    def _docx_chunks(path: Path, source_id: str) -> list[EvidenceChunk]:
        document = Document(path)
        chunks: list[EvidenceChunk] = []
        section = ""
        for index, paragraph in enumerate(document.paragraphs, start=1):
            text = paragraph.text.strip()
            if text:
                style = paragraph.style.name if paragraph.style else "Unknown"
                if style.lower().startswith(("heading", "标题")):
                    section = text
                chunks.append(
                    EvidenceChunk(
                        source_id=source_id,
                        document_name=path.name,
                        locator=f"paragraph {index} ({style})",
                        section=section,
                        text=text,
                    )
                )
        for table_index, table in enumerate(document.tables, start=1):
            header = ""
            for row_index, row in enumerate(table.rows, start=1):
                values = [cell.text.strip() for cell in row.cells]
                if row_index == 1:
                    header = " | ".join(values)[:180]
                if any(values):
                    chunks.append(
                        EvidenceChunk(
                            source_id=source_id,
                            document_name=path.name,
                            locator=f"table {table_index}, row {row_index}",
                            section=header,
                            text=" | ".join(values),
                        )
                    )
        return chunks

    @staticmethod
    def _pdf_chunks(path: Path, source_id: str) -> list[EvidenceChunk]:
        reader = PdfReader(path)
        chunks: list[EvidenceChunk] = []
        for page_number, text, section, fields in pdf_pages(reader):
            parts = [part.strip() for part in text.split("\n\n") if part.strip()]
            if fields and not parts:
                parts = [""]
            for index, part in enumerate(parts, 1):
                page_fields = fields if index == 1 else ()
                metadata = form_text(section, page_fields) if index == 1 else ""
                chunks.append(
                    EvidenceChunk(
                        source_id=source_id,
                        document_name=path.name,
                        locator=f"page {page_number}, block {index}",
                        text="\n".join(filter(None, (part, metadata))),
                        section=section,
                        fields=page_fields,
                    )
                )
        return chunks

    @staticmethod
    def _text_chunks(path: Path, source_id: str) -> list[EvidenceChunk]:
        text = path.read_text(encoding="utf-8-sig")
        blocks = [value.strip() for value in text.split("\n\n") if value.strip()]
        return [
            EvidenceChunk(
                source_id=source_id,
                document_name=path.name,
                locator=f"block {index}",
                text=block,
            )
            for index, block in enumerate(blocks, start=1)
        ]
