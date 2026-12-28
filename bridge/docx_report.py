from __future__ import annotations

import re
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Inches, Pt, RGBColor

_INLINE_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_HEADING_ONLY_RE = re.compile(r"^\s*(?:#{1,4}\s*)?(?:\*\*)?\s*([A-ZА-ЯЁO‘G‘’'a-zа-яё\s/()-]+?:?)\s*(?:\*\*)?\s*$")


def _clean_md_text(text: str) -> str:
    return text.replace("**", "").replace("__", "").strip()


def _add_formatted_paragraph(doc: Document, raw_line: str, *, space_after: float = 4.0) -> None:
    line = raw_line.strip()
    if not line:
        return
    if line in ("---", "***", "___"):
        return

    # Bullet line
    is_bullet = False
    if line.startswith(("- ", "* ", "• ")):
        is_bullet = True
        line = line[2:].strip()

    # Pure section heading like **FINDINGS:** or ### XULOSA:
    stripped_no_hash = re.sub(r"^#{1,4}\s*", "", line).strip()
    plain = _clean_md_text(stripped_no_hash)
    if (
        not is_bullet
        and plain.upper() in {
            "TECHNIQUE:", "TECHNIQUE", "FINDINGS:", "FINDINGS", "IMPRESSION:", "IMPRESSION",
            "TEXNIKA:", "TEXNIKA", "TOPILMALAR:", "TOPILMALAR", "XULOSA:", "XULOSA",
            "МЕТОДИКА:", "МЕТОДИКА", "ОПИСАНИЕ:", "ОПИСАНИЕ", "ЗАКЛЮЧЕНИЕ:", "ЗАКЛЮЧЕНИЕ",
            "SKANERLASH TEXNIKASI:", "TAFSILOTLAR:",
        }
    ):
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(8)
        p.paragraph_format.space_after = Pt(2)
        run = p.add_run(plain.rstrip(":") + ":")
        run.bold = True
        run.font.size = Pt(11)
        run.font.color.rgb = RGBColor(0x0B, 0x4F, 0x71)
        return

    p = doc.add_paragraph(style="List Bullet" if is_bullet else None)
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.space_after = Pt(space_after)

    parts = _INLINE_BOLD_RE.split(stripped_no_hash)
    for idx, part in enumerate(parts):
        if not part:
            continue
        run = p.add_run(part.replace("*", ""))
        run.font.size = Pt(10)
        if idx % 2 == 1:
            run.bold = True


_TECHNIQUE_HEADS = {
    "TECHNIQUE", "TEKSHIRUV USULI", "TEXNIKA", "SKANERLASH TEXNIKASI",
    "МЕТОДИКА", "ТЕХНИКА СКАНИРОВАНИЯ", "ТЕХНИКА",
}
_TECHNIQUE_LABELS = {
    "uz": "Skanerlash texnikasi: ",
    "ru": "Техника сканирования: ",
    "en": "Technique: ",
}

_BRIDGE_ORGAN_TITLES = {
    "uz": {
        "pelvis": "KICHIK CHANOQ A’ZOLARINING MRT TEKSHIRUVI BAYONNOMASI",
        "brain": "BOSH MIYA MRT TEKSHIRUVI BAYONNOMASI",
        "abdomen": "QORIN BO‘SHLIG‘I A’ZOLARINING MRT TEKSHIRUVI BAYONNOMASI",
        "spine": "UMURTQA POG‘ONASINING MRT TEKSHIRUVI BAYONNOMASI",
        "joints": "BO‘G‘IM MRT TEKSHIRUVI BAYONNOMASI",
    },
    "ru": {
        "pelvis": "ПРОТОКОЛ МРТ-ИССЛЕДОВАНИЯ ОРГАНОВ МАЛОГО ТАЗА",
        "brain": "ПРОТОКОЛ МРТ-ИССЛЕДОВАНИЯ ГОЛОВНОГО МОЗГА",
        "abdomen": "ПРОТОКОЛ МРТ-ИССЛЕДОВАНИЯ ОРГАНОВ БРЮШНОЙ ПОЛОСТИ",
        "spine": "ПРОТОКОЛ МРТ-ИССЛЕДОВАНИЯ ПОЗВОНОЧНИКА",
        "joints": "ПРОТОКОЛ МРТ-ИССЛЕДОВАНИЯ СУСТАВА",
    },
    "en": {
        "pelvis": "PELVIC MRI RADIOLOGY REPORT",
        "brain": "BRAIN MRI RADIOLOGY REPORT",
        "abdomen": "ABDOMINAL MRI RADIOLOGY REPORT",
        "spine": "SPINE MRI RADIOLOGY REPORT",
        "joints": "JOINT MRI RADIOLOGY REPORT",
    },
}


def _organ_title(organ: str, lang: str, fallback: str) -> str:
    raw = str(organ or "").strip().lower()
    key = ""
    if any(t in raw for t in ("pelvis", "chanoq", "таз")):
        key = "pelvis"
    elif any(t in raw for t in ("brain", "head", "miya", "мозг")):
        key = "brain"
    elif any(t in raw for t in ("abdomen", "liver", "qorin", "jigar", "брюш")):
        key = "abdomen"
    elif any(t in raw for t in ("spine", "lumbar", "cervical", "thoracic", "umurtqa", "позвон")):
        key = "spine"
    elif any(t in raw for t in ("joint", "knee", "shoulder", "bo‘g‘im", "сустав")):
        key = "joints"
    return _BRIDGE_ORGAN_TITLES.get(lang, {}).get(key, fallback)


def _add_report_section(doc: Document, title: str, body: str, lang: str = "uz") -> None:
    hdr = doc.add_paragraph()
    hdr.paragraph_format.space_before = Pt(8)
    hdr.paragraph_format.space_after = Pt(3)
    r = hdr.add_run(title)
    r.bold = True
    r.font.size = Pt(11)
    r.font.color.rgb = RGBColor(0x03, 0x69, 0xA1)

    lines = [ln.strip() for ln in str(body or "").splitlines() if ln.strip() and ln.strip() not in ("---", "***", "___")]
    i = 0
    while i < len(lines):
        cur = lines[i]
        stripped_cur = re.sub(r"^#{1,4}\s*", "", cur).strip()
        plain_cur = _clean_md_text(stripped_cur).rstrip(":").upper()
        if plain_cur in _TECHNIQUE_HEADS and (i + 1) < len(lines):
            nxt = _clean_md_text(re.sub(r"^#{1,4}\s*", "", lines[i + 1]).strip())
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(2)
            p.paragraph_format.space_after = Pt(5)
            rb = p.add_run(_TECHNIQUE_LABELS.get(lang, "Technique: "))
            rb.bold = True
            rb.font.size = Pt(10)
            rb.font.color.rgb = RGBColor(0x0F, 0x17, 0x2A)
            rr = p.add_run(nxt)
            rr.font.size = Pt(10)
            i += 2
            continue
        _add_formatted_paragraph(doc, cur)
        i += 1


_BRIDGE_PAGE_LABELS = {
    "uz": {
        "title": "RAD ASSISTANT — MRT AI XULOSASI",
        "subtitle": "rad-assistant.uz · Avtomatlashtirilgan MRT tahlil tizimi",
        "patient": "Bemor:",
        "id": "ID:",
        "date": "Tekshiruv sanasi:",
        "organ": "Organ:",
        "idx": "Anonim indeks:",
        "files": "DICOM fayllar:",
        "section": "O‘ZBEKCHA XULOSA",
        "disclaimer": (
            "Eslatma: Ushbu hujjat AI yordamchi dastlabki xulosasi hisoblanadi. "
            "Yakuniy tashxisni radiolog shifokor to‘liq tasvirlar asosida tasdiqlaydi."
        ),
    },
    "ru": {
        "title": "RAD ASSISTANT — ЗАКЛЮЧЕНИЕ МРТ (ИИ)",
        "subtitle": "rad-assistant.uz · Автоматизированная система анализа МРТ",
        "patient": "Пациент:",
        "id": "ID:",
        "date": "Дата исследования:",
        "organ": "Орган:",
        "idx": "Анонимный индекс:",
        "files": "Файлы DICOM:",
        "section": "РУССКОЕ ЗАКЛЮЧЕНИЕ",
        "disclaimer": (
            "Примечание: Данный документ является предварительным заключением ИИ. "
            "Окончательный диагноз подтверждает врач-рентгенолог по полному объёму изображений."
        ),
    },
    "en": {
        "title": "RAD ASSISTANT — MRI AI REPORT",
        "subtitle": "rad-assistant.uz · Automated MRI Analysis System",
        "patient": "Patient:",
        "id": "ID:",
        "date": "Study date:",
        "organ": "Organ:",
        "idx": "Anonymized index:",
        "files": "DICOM files:",
        "section": "ENGLISH REPORT",
        "disclaimer": (
            "Notice: This document is a preliminary AI draft report. "
            "Final diagnosis must be confirmed by a licensed radiologist on the full study."
        ),
    },
}


def _append_bridge_page(
    doc: Document,
    lang: str,
    body: str,
    *,
    patient_name: str,
    patient_id: str,
    study_date: str,
    organ: str,
    dicom_index_code: str,
    file_count: int,
    size_mb: float,
) -> None:
    lb = _BRIDGE_PAGE_LABELS.get(lang, _BRIDGE_PAGE_LABELS["uz"])

    # Header
    title_p = doc.add_paragraph()
    title_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    title_p.paragraph_format.space_after = Pt(2)
    tr = title_p.add_run(_organ_title(organ, lang, lb["title"]))
    tr.bold = True
    tr.font.size = Pt(13)
    tr.font.color.rgb = RGBColor(0x0B, 0x4F, 0x71)

    sub_p = doc.add_paragraph()
    sub_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    sub_p.paragraph_format.space_after = Pt(8)
    sr = sub_p.add_run(lb["subtitle"])
    sr.font.size = Pt(9)
    sr.font.color.rgb = RGBColor(0x64, 0x74, 0x8B)

    # Metadata table
    rows_meta = [
        (lb["patient"], str(patient_name or "UNKNOWN"), lb["id"], str(patient_id or "NOID")),
        (lb["date"], str(study_date or "—"), lb["organ"], str(organ or "auto")),
        (lb["idx"], str(dicom_index_code or "—"), lb["files"], f"{int(file_count or 0)} ({float(size_mb or 0):.1f} MB)" if lang != "uz" else f"{int(file_count or 0)} ta ({float(size_mb or 0):.1f} MB)"),
    ]
    tbl = doc.add_table(rows=len(rows_meta), cols=4)
    tbl.style = "Table Grid"
    for r_idx, (k1, v1, k2, v2) in enumerate(rows_meta):
        vals = [(k1, True), (v1, False), (k2, True), (v2, False)]
        for c_idx, (txt, is_bold) in enumerate(vals):
            cell = tbl.cell(r_idx, c_idx)
            cp = cell.paragraphs[0]
            cp.paragraph_format.space_before = Pt(2)
            cp.paragraph_format.space_after = Pt(2)
            cr = cp.add_run(txt)
            cr.font.size = Pt(9.5)
            cr.bold = is_bold
            if is_bold:
                cr.font.color.rgb = RGBColor(0x33, 0x41, 0x55)

    _add_report_section(doc, lb["section"], body, lang=lang)

    # Footer disclaimer
    disc = doc.add_paragraph()
    disc.paragraph_format.space_before = Pt(12)
    disc.paragraph_format.space_after = Pt(0)
    dr = disc.add_run(lb["disclaimer"])
    dr.italic = True
    dr.font.size = Pt(9)
    dr.font.color.rgb = RGBColor(0x64, 0x74, 0x8B)


def build_bridge_report_docx(
    out_path: Path | str,
    *,
    patient_name: str,
    patient_id: str,
    study_date: str,
    organ: str,
    dicom_index_code: str,
    file_count: int,
    size_mb: float,
    report_uz: str = "",
    report_ru: str = "",
    report_en: str = "",
) -> Path:
    """Generate a clean 2-page bilingual Word (.docx) report (Page 1: UZ, Page 2: RU)."""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    doc = Document()
    for section in doc.sections:
        section.top_margin = Inches(0.6)
        section.bottom_margin = Inches(0.6)
        section.left_margin = Inches(0.65)
        section.right_margin = Inches(0.65)

    uz = str(report_uz or "").strip()
    ru = str(report_ru or "").strip()
    en = str(report_en or "").strip()

    meta_kw = dict(
        patient_name=patient_name,
        patient_id=patient_id,
        study_date=study_date,
        organ=organ,
        dicom_index_code=dicom_index_code,
        file_count=file_count,
        size_mb=size_mb,
    )

    pages: list[tuple[str, str]] = []
    if uz:
        pages.append(("uz", uz))
    if ru:
        pages.append(("ru", ru))
    if not pages and en:
        pages.append(("en", en))
    if not pages:
        pages.append(("uz", "—"))

    for idx, (lang, body) in enumerate(pages):
        if idx > 0:
            doc.add_page_break()
        _append_bridge_page(doc, lang, body, **meta_kw)

    doc.save(str(out))
    return out
