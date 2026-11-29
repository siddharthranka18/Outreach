"""Create and verify private application documents and the review tracker."""

from io import BytesIO
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory

from startup_agent.matching.application_fit import literal_in


def resume_evidence(path):
    from docx import Document

    doc = Document(path)
    return [paragraph.text.strip() for paragraph in doc.paragraphs if paragraph.text.strip()]


def tailored_resume(path, destination, relevant_terms, controls, *, renderer=None):
    """Reorder verified bullets in their existing sections and render exactly one page."""
    from docx import Document
    from pypdf import PdfReader

    if renderer is None:
        renderer = shutil.which("libreoffice") or shutil.which("soffice")
    if not renderer:
        raise RuntimeError("LibreOffice is needed to verify the résumé page count.")
    document = Document(path)
    if document.tables or any(len(section._sectPr.xpath("./w:cols/w:col")) > 1
                              or any(int(node.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}num", "1")) > 1
                                     for node in section._sectPr.xpath("./w:cols"))
                              for section in document.sections):
        raise ValueError("Use a single-column DOCX résumé without layout tables.")
    protected = controls.get("protected_bullets") or []
    def score(paragraph):
        return sum(literal_in(term, paragraph.text) for term in relevant_terms)
    changes = []
    groups = []
    for paragraph in document.paragraphs:
        bullet = bool(paragraph._p.xpath("./w:pPr/w:numPr")) or "bullet" in paragraph.style.name.casefold()
        if (not bullet or not paragraph.text.strip() or paragraph.text in protected
                or paragraph._p.xpath(".//w:drawing|.//w:hyperlink|./w:pPr/w:pageBreakBefore|./w:pPr/w:sectPr")):
            groups.append([])
        elif groups and groups[-1] and groups[-1][0]._p.pPr.xml == paragraph._p.pPr.xml:
            groups[-1].append(paragraph)
        else:
            groups.append([paragraph])
    for group in groups:
        if len(group) < 2:
            continue
        ranked = sorted(group, key=score, reverse=True)
        following = group[-1]._p.getnext()
        for index, paragraph in enumerate(ranked):
            if paragraph is not group[index]:
                changes.append(f"Bullet position {index + 1}: {group[index].text} → {paragraph.text}")
            if following is None:
                paragraph._p.getparent().append(paragraph._p)
            else:
                following.addprevious(paragraph._p)

    def render():
        buffer = BytesIO()
        document.save(buffer)
        with TemporaryDirectory(prefix="outreach-resume-") as directory:
            work = Path(directory)
            (work / "Resume.docx").write_bytes(buffer.getvalue())
            result = subprocess.run(
                [str(renderer), "-env:UserInstallation=" + (work / "profile").as_uri(),
                 "--headless", "--convert-to", "pdf:writer_pdf_Export", "--outdir", str(work), str(work / "Resume.docx")],
                capture_output=True, timeout=40, check=False,
            )
            pdf = work / "Resume.pdf"
            if result.returncode or not pdf.is_file():
                raise RuntimeError("LibreOffice could not export the résumé PDF.")
            pdf_bytes = pdf.read_bytes()
        return buffer.getvalue(), pdf_bytes, len(PdfReader(BytesIO(pdf_bytes)).pages)

    docx_bytes, pdf_bytes, pages = render()
    if pages != 1:
        variants = controls.get("approved_shorter_bullets") or {}
        for paragraph in document.paragraphs:
            old = paragraph.text
            short = variants.get(old)
            # Text stays in the original run, preserving character and paragraph formatting.
            if (old not in protected and isinstance(short, str) and len(short) < len(old)
                    and len(paragraph.runs) == 1 and paragraph.runs[0].text == old and short.strip()):
                paragraph.runs[0].text = short
                changes.append(f"{old} → {short}")
        if variants:
            docx_bytes, pdf_bytes, pages = render()
    if pages != 1:
        raise ValueError(f"The rendered résumé has {pages} pages. A one-page template or approved shorter bullets are needed.")
    destination.with_suffix(".docx").write_bytes(docx_bytes)
    destination.with_suffix(".pdf").write_bytes(pdf_bytes)
    return changes


def update_tracker(path, rows):
    from openpyxl import Workbook, load_workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    headers = {
        "Applications": ("Posting URL", "Prepared", "Employer", "Role", "Verdict", "Review folder", "Application status"),
        "Outreach": ("Posting URL", "Prepared", "Employer", "Role", "Recipient or search", "Draft location", "Outreach status"),
        "Skipped": ("Posting URL", "Reviewed", "Employer", "Role", "Reason"),
    }
    workbook = load_workbook(path) if path.is_file() else Workbook()
    if not path.is_file():
        workbook.remove(workbook.active)
    for name, columns in headers.items():
        if name not in workbook.sheetnames:
            sheet = workbook.create_sheet(name)
            sheet.append(columns)
            sheet.freeze_panes = "B2"
            for cell in sheet[1]:
                cell.fill = PatternFill("solid", fgColor="23445E")
                cell.font = Font(bold=True, color="FFFFFF")
            for index, width in enumerate((46, 15, 25, 35, 48, 42, 22), 1):
                sheet.column_dimensions[get_column_letter(index)].width = width
        sheet = workbook[name]
        existing = {row[0].value for row in sheet.iter_rows(min_row=2)}
        for row in rows.get(name, []):
            if row[0] in existing:
                continue
            sheet.append(row)
            for cell in sheet[sheet.max_row]:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
                cell.alignment = Alignment(vertical="top", wrap_text=True)
            existing.add(row[0])
        sheet.auto_filter.ref = sheet.dimensions
    # Write alongside the live tracker so a partial save cannot corrupt the workbook.
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as directory:
        temporary = Path(directory) / path.name
        workbook.save(temporary)
        temporary.replace(path)


def safe_file_label(value):
    return (re.sub(r"[^A-Za-z0-9_-]+", "_", value).strip("_") or "Application")[:50]
