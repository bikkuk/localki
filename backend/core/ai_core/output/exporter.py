"""
Document exporter. Generates PDF or DOCX from chat content.
Uses reportlab for PDF, python-docx for DOCX.
No external services. Fully local.
"""
from __future__ import annotations
from datetime import datetime, timezone


def generate_export(payload) -> tuple[bytes, str, str]:
    """Returns (file_bytes, filename, content_type)."""
    ts = datetime.now(timezone.utc).strftime("%d.%m.%Y")
    safe_title = payload.title.replace(" ", "_")[:40]
    if payload.format == "pdf":
        return _export_pdf(payload), f"{safe_title}_{ts}.pdf", "application/pdf"
    else:
        return (
            _export_docx(payload),
            f"{safe_title}_{ts}.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )


def _export_pdf(payload) -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.lib import colors
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, HRFlowable
    import io

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        leftMargin=2.5 * cm, rightMargin=2.5 * cm,
        topMargin=2.5 * cm, bottomMargin=2.5 * cm,
    )
    styles = getSampleStyleSheet()

    title_style = ParagraphStyle("RagTitle", parent=styles["Heading1"],
        fontSize=18, textColor=colors.HexColor("#1E3A5F"), spaceAfter=6)
    meta_style = ParagraphStyle("RagMeta", parent=styles["Normal"],
        fontSize=9, textColor=colors.HexColor("#6B7280"), spaceAfter=12)
    q_style = ParagraphStyle("RagQuestion", parent=styles["Normal"],
        fontSize=11, textColor=colors.HexColor("#1E3A5F"),
        fontName="Helvetica-Bold", spaceBefore=12, spaceAfter=4)
    a_style = ParagraphStyle("RagAnswer", parent=styles["Normal"],
        fontSize=11, leading=16, spaceAfter=8)
    src_style = ParagraphStyle("RagSource", parent=styles["Normal"],
        fontSize=9, textColor=colors.HexColor("#6B7280"),
        leftIndent=20, spaceAfter=4)
    label_style = ParagraphStyle("RagLabel", parent=styles["Normal"],
        fontSize=9, textColor=colors.HexColor("#9CA3AF"), spaceAfter=4)

    story = []
    story.append(Paragraph(payload.title, title_style))

    meta = f"Projekt: {payload.project_id}"
    if payload.metadata.get("client_id"):
        meta += f"  |  Mandant: {payload.metadata['client_id']}"
    if payload.metadata.get("fiscal_year"):
        meta += f"  |  Geschäftsjahr: {payload.metadata['fiscal_year']}"
    meta += f"  |  Erstellt: {datetime.now(timezone.utc).strftime('%d.%m.%Y %H:%M')} UTC"
    story.append(Paragraph(meta, meta_style))
    story.append(Spacer(1, 0.3 * cm))

    export_type = payload.export_type

    if export_type == "deviation_report":
        label_a = payload.metadata.get("label_a", "Dokument A")
        label_b = payload.metadata.get("label_b", "Dokument B")
        story.append(Paragraph(f"Abweichungsanalyse: {label_a} vs. {label_b}", q_style))
        story.append(Spacer(1, 0.2 * cm))
        for item in payload.content:
            text = item.get("text", "")
            if text:
                story.append(Paragraph(text, a_style))
    elif export_type == "session":
        # Grouped Q&A with section breaks
        pairs: list = []
        user_msg = None
        for item in payload.content:
            role = item.get("role", "")
            if role == "user":
                user_msg = item
            elif role == "assistant" and user_msg is not None:
                pairs.append((user_msg, item))
                user_msg = None
        for i, (q, a) in enumerate(pairs):
            if i > 0:
                story.append(HRFlowable(width="100%", thickness=0.5,
                    color=colors.HexColor("#E5E7EB"), spaceAfter=8))
            story.append(Paragraph(f"Frage {i+1}: {q.get('text','')}", q_style))
            story.append(Paragraph(a.get("text", ""), a_style))
            for src in a.get("sources", []):
                page = f", S. {src['page_number']}" if src.get("page_number", -1) >= 0 else ""
                score = int(src.get("score", 0) * 100)
                story.append(Paragraph(
                    f"&#8594; {src['filename']}{page} ({score}% Relevanz)", src_style))
    else:
        # "answer" — single Q&A format (default)
        for item in payload.content:
            role = item.get("role", "")
            text = item.get("text", "")
            sources = item.get("sources", [])
            if role == "user":
                story.append(Paragraph(f"Frage: {text}", q_style))
            elif role == "assistant":
                story.append(Paragraph(text, a_style))
                for src in sources:
                    page = f", S. {src['page_number']}" if src.get("page_number", -1) >= 0 else ""
                    score = int(src.get("score", 0) * 100)
                    story.append(Paragraph(
                        f"&#8594; {src['filename']}{page} ({score}% Relevanz)", src_style))

    doc.build(story)
    return buf.getvalue()


def _export_docx(payload) -> bytes:
    from docx import Document
    from docx.shared import Pt, RGBColor
    import io

    doc = Document()

    title_para = doc.add_paragraph()
    title_run = title_para.add_run(payload.title)
    title_run.bold = True
    title_run.font.size = Pt(18)
    title_run.font.color.rgb = RGBColor(0x1E, 0x3A, 0x5F)

    meta_parts = [f"Projekt: {payload.project_id}"]
    if payload.metadata.get("client_id"):
        meta_parts.append(f"Mandant: {payload.metadata['client_id']}")
    if payload.metadata.get("fiscal_year"):
        meta_parts.append(f"Geschäftsjahr: {payload.metadata['fiscal_year']}")
    meta_parts.append(
        f"Erstellt: {datetime.now(timezone.utc).strftime('%d.%m.%Y %H:%M')} UTC"
    )
    meta_para = doc.add_paragraph("  |  ".join(meta_parts))
    meta_para.runs[0].font.size = Pt(9)
    meta_para.runs[0].font.color.rgb = RGBColor(0x6B, 0x72, 0x80)
    doc.add_paragraph()

    export_type = payload.export_type

    def _add_answer_block(q_text: str, a_text: str, sources: list, q_prefix: str = "Frage"):
        q_para = doc.add_paragraph()
        q_run = q_para.add_run(f"{q_prefix}: {q_text}")
        q_run.bold = True
        q_run.font.color.rgb = RGBColor(0x1E, 0x3A, 0x5F)
        doc.add_paragraph(a_text)
        for src in sources:
            page = f", S. {src['page_number']}" if src.get("page_number", -1) >= 0 else ""
            score = int(src.get("score", 0) * 100)
            src_para = doc.add_paragraph(style="List Bullet")
            src_run = src_para.add_run(f"{src['filename']}{page} ({score}% Relevanz)")
            src_run.font.size = Pt(9)
            src_run.font.color.rgb = RGBColor(0x6B, 0x72, 0x80)

    if export_type == "deviation_report":
        label_a = payload.metadata.get("label_a", "Dokument A")
        label_b = payload.metadata.get("label_b", "Dokument B")
        hdr = doc.add_paragraph()
        hdr_run = hdr.add_run(f"Abweichungsanalyse: {label_a} vs. {label_b}")
        hdr_run.bold = True
        hdr_run.font.color.rgb = RGBColor(0x1E, 0x3A, 0x5F)
        for item in payload.content:
            text = item.get("text", "")
            if text:
                doc.add_paragraph(text)
    elif export_type == "session":
        pairs: list = []
        user_msg = None
        for item in payload.content:
            role = item.get("role", "")
            if role == "user":
                user_msg = item
            elif role == "assistant" and user_msg is not None:
                pairs.append((user_msg, item))
                user_msg = None
        for i, (q, a) in enumerate(pairs):
            if i > 0:
                doc.add_paragraph("─" * 40)
            _add_answer_block(
                q.get("text", ""), a.get("text", ""), a.get("sources", []),
                q_prefix=f"Frage {i+1}"
            )
    else:
        # "answer" — single Q&A
        user_msg = None
        for item in payload.content:
            role = item.get("role", "")
            if role == "user":
                user_msg = item
            elif role == "assistant":
                _add_answer_block(
                    user_msg.get("text", "") if user_msg else "",
                    item.get("text", ""), item.get("sources", [])
                )
                user_msg = None

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
