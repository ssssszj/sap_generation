"""Read form metadata locally. Never use populated widget values or annotation authors."""
from __future__ import annotations

import re
from dataclasses import dataclass

from pypdf import PdfReader
from pypdf.errors import PdfReadError


@dataclass(frozen=True, slots=True)
class FormField:
    definition: str
    nearby_label: str = ""
    kind: str = "FreeText"

    @property
    def name(self) -> str:
        match = re.match(r"([A-Za-z_][\w.-]*)(?:\s|$)", self.definition)
        return match[1] if match else ""


def _clean(value: object) -> str:
    return " ".join(str(value or "").replace("\x00", "").split())


def _bookmarks(reader: PdfReader) -> dict[int, str]:
    """Prefer the deepest bookmark starting on each physical PDF page."""
    result: dict[int, str] = {}

    def visit(items, parents: tuple[str, ...]) -> None:
        current = parents
        for item in items:
            if isinstance(item, list):
                visit(item, current)
                continue
            current = parents + (_clean(getattr(item, "title", "")),)
            try:
                idx = reader.get_destination_page_number(item)
            except (KeyError, ValueError, TypeError, PdfReadError):
                continue
            if idx is not None and idx >= 0:
                result[idx + 1] = " / ".join(filter(None, current))

    try:
        visit(reader.outline, ())
    except (KeyError, ValueError, TypeError, PdfReadError):
        # A corrupt optional outline must not suppress otherwise readable page text.
        pass
    return result


def _annotation_text(ann) -> str:
    if ann.get("/Subtype") in {"/FreeText", "/Text"}:
        return _clean(ann.get("/Contents"))
    if ann.get("/Subtype") != "/Widget":
        return ""
    # Only field names, descriptions and allowed options. Never /V, /DV, /AP or /AS.
    parent = ann.get("/Parent")
    parent = parent.get_object() if parent else {}
    keys = [ann.get(k) or parent.get(k) for k in ("/T", "/TU")]
    options = ann.get("/Opt") or parent.get("/Opt") or []
    if hasattr(options, "get_object"):
        options = options.get_object()
    values = ["=".join(map(_clean, o)) if isinstance(o, list) else _clean(o) for o in options]
    return " ".join(filter(None, [*map(_clean, keys), " | ".join(values)]))


def _nearby_label(positions, rect) -> str:
    """Conservative same-row hint, never treated as an asserted binding."""
    if not rect or len(rect) != 4:
        return ""
    left, bottom, _, top = map(float, rect)
    near = [
        (abs(y - (top + bottom) / 2), x, text) for x, y, text in positions
        if x < left - 2 and bottom - 2 <= y <= top + 2 and len(text) <= 100
    ]
    if not near:
        return ""
    near.sort()
    if len(near) > 1 and abs(near[0][0] - near[1][0]) < 1 and near[0][2] != near[1][2]:
        return ""
    return near[0][2]


def pdf_pages(reader: PdfReader):
    bookmarks = _bookmarks(reader)
    section = ""
    for page_number, page in enumerate(reader.pages, 1):
        section = bookmarks.get(page_number, section)
        positions: list[tuple[float, float, str]] = []

        def remember(text, cm, tm, _font, _size, positions=positions):
            label = _clean(text)
            if label and re.search(r"[\u3400-\u9fffA-Za-z]", label):
                x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
                y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
                positions.append((x, y, label))

        text = (page.extract_text(visitor_text=remember) or "").strip()
        fields = []
        annotations = page.get("/Annots") or []
        if hasattr(annotations, "get_object"):
            annotations = annotations.get_object()
        for ref in annotations:
            ann = ref.get_object()
            if not ann or not hasattr(ann, "get"):
                continue
            definition = _annotation_text(ann)
            if not definition:
                continue
            label = _nearby_label(positions, ann.get("/Rect"))
            fields.append(FormField(definition, label, str(ann["/Subtype"]).lstrip("/")))
        yield page_number, text, section, tuple(fields)


def form_text(section: str, fields: tuple[FormField, ...]) -> str:
    """Retain verbatim field metadata, separate from fallible layout hints."""
    lines = [f"PDF bookmark: {section}"] if section else []
    if fields:
        lines.append("PDF annotations / field definitions (nearby labels are layout hints):")
        for field in fields:
            hint = f" [nearby label: {field.nearby_label}]" if field.nearby_label else ""
            lines.append(f"- {field.definition}{hint}")
    return "\n".join(lines)
