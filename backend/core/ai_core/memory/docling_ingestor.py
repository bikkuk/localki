from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

# Thread-local: stores the raw ConversionResult for figure extraction (S-04)
_conv_local = threading.local()


def get_last_conv_result():
    """Return the Docling ConversionResult from the most recent ingest in this thread, or None."""
    return getattr(_conv_local, "result", None)


@dataclass
class SectionNode:
    heading: str
    level: int
    content: str
    children: list[SectionNode] = field(default_factory=list)
    figures: list[str] = field(default_factory=list)


@dataclass
class TableBlock:
    section_heading: str
    headers: list[str]
    rows: list[list[str]]
    raw_text: str


@dataclass
class DoclingResult:
    markdown_text: str
    section_tree: list[SectionNode]
    tables: list[TableBlock]
    figure_paths: list[str]  # populated by S-04; empty for S-01
    doc_title: str


def _page_no(item) -> int:
    try:
        return item.prov[0].page_no if item.prov else 0
    except Exception:
        return 0


def _build_section_tree_and_tables(result) -> tuple[list[SectionNode], list[TableBlock]]:
    from docling.datamodel.document import SectionHeaderItem, TextItem, TableItem, PictureItem

    doc = result.document
    stack: list[tuple[int, SectionNode]] = []  # (heading_level, node)
    root: list[SectionNode] = []
    tables: list[TableBlock] = []
    current_section_heading = ""

    for item, _ in result.document.iterate_items(traverse_pictures=True):
        if isinstance(item, SectionHeaderItem):
            level = item.level if item.level else 1
            node = SectionNode(
                heading=item.text,
                level=level,
                content="",
                children=[],
                figures=[],
            )
            while stack and stack[-1][0] >= level:
                stack.pop()
            if stack:
                stack[-1][1].children.append(node)
            else:
                root.append(node)
            stack.append((level, node))
            current_section_heading = item.text

        elif isinstance(item, TextItem) and item.text.strip():
            if stack:
                node = stack[-1][1]
                node.content = (node.content + "\n\n" + item.text).strip() if node.content else item.text

        elif isinstance(item, TableItem):
            cells = item.data.table_cells
            headers: list[str] = []
            rows_dict: dict[int, list[tuple[int, str]]] = {}

            for cell in cells:
                col_idx = cell.start_col_offset_idx
                row_idx = cell.start_row_offset_idx
                if cell.column_header:
                    while len(headers) <= col_idx:
                        headers.append("")
                    headers[col_idx] = cell.text
                else:
                    rows_dict.setdefault(row_idx, []).append((col_idx, cell.text))

            rows: list[list[str]] = []
            for ridx in sorted(rows_dict.keys()):
                row_cells = sorted(rows_dict[ridx], key=lambda x: x[0])
                rows.append([t for _, t in row_cells])

            try:
                raw_text = item.export_to_markdown(doc)
            except Exception:
                raw_text = ""

            tables.append(TableBlock(
                section_heading=current_section_heading,
                headers=[h for h in headers if h],
                rows=rows,
                raw_text=raw_text,
            ))

        elif isinstance(item, PictureItem):
            # S-04 handles actual extraction; record page reference as placeholder
            page = _page_no(item)
            ref = f"fig_p{page}"
            if stack:
                stack[-1][1].figures.append(ref)

    return root, tables


def _ingest(file_path: str | Path) -> DoclingResult:
    from docling.document_converter import DocumentConverter, PdfFormatOption
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.datamodel.base_models import InputFormat

    fp = Path(file_path)

    # Enable page images so PictureItem.get_image() works (needed for S-04 figure extraction)
    pdf_opts = PdfPipelineOptions()
    pdf_opts.generate_page_images = True
    pdf_opts.generate_picture_images = True

    converter = DocumentConverter(
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=pdf_opts)}
    )
    result = converter.convert(str(fp))
    _conv_local.result = result  # store for extract_figures_to_disk()

    markdown_text = result.document.export_to_markdown()
    section_tree, tables = _build_section_tree_and_tables(result)

    doc_title = fp.stem
    if section_tree and section_tree[0].heading:
        doc_title = section_tree[0].heading

    return DoclingResult(
        markdown_text=markdown_text,
        section_tree=section_tree,
        tables=tables,
        figure_paths=[],
        doc_title=doc_title,
    )


def ingest_pdf(file_path: str | Path) -> DoclingResult:
    return _ingest(file_path)


def ingest_pptx(file_path: str | Path) -> DoclingResult:
    return _ingest(file_path)


def ingest_docx(file_path: str | Path) -> DoclingResult:
    return _ingest(file_path)


def extract_figures_to_disk(figures_dir: Path) -> dict[str, list[str]]:
    """Save all PictureItems from the most recently converted document to disk as PNG.

    Returns {section_heading: [filename1, filename2, ...]} using relative filenames
    (just the basename, not the full path). figures_dir is created if it doesn't exist.
    Falls back silently to {} if no ConversionResult is available or image extraction fails.
    """
    conv_result = get_last_conv_result()
    if conv_result is None:
        return {}

    from docling.datamodel.document import PictureItem, SectionHeaderItem

    figures_dir.mkdir(parents=True, exist_ok=True)
    section_figures: dict[str, list[str]] = {}
    current_section = ""
    pic_idx = 0

    try:
        for item, _ in conv_result.document.iterate_items(traverse_pictures=True):
            if isinstance(item, SectionHeaderItem):
                current_section = item.text
            elif isinstance(item, PictureItem):
                try:
                    image = item.get_image(conv_result.document)
                    if image is None:
                        continue
                    page = _page_no(item)
                    filename = f"fig_{page}_{pic_idx}.png"
                    image.save(str(figures_dir / filename), "PNG")
                    section_figures.setdefault(current_section, []).append(filename)
                    pic_idx += 1
                except Exception as _e:
                    logger.debug("Figure save failed (page=%s idx=%s): %s", page, pic_idx, _e)
                    continue
    except Exception as _e:
        logger.warning("extract_figures_to_disk failed: %s", _e)

    return section_figures
