from __future__ import annotations

import zipfile
from pathlib import Path
from xml.etree import ElementTree


# Office files are ZIP archives; cap member count and uncompressed XML size so
# a small upload cannot expand into gigabytes and exhaust the 3.8G host.
MAX_OFFICE_ARCHIVE_MEMBERS = 512
MAX_OFFICE_PART_BYTES = 8 * 1024 * 1024
MAX_OFFICE_TOTAL_BYTES = 24 * 1024 * 1024


def validate_office_archive(archive: zipfile.ZipFile) -> None:
    infos = archive.infolist()
    if len(infos) > MAX_OFFICE_ARCHIVE_MEMBERS:
        raise ValueError("Office 压缩包内文件数量过多")
    total = 0
    for info in infos:
        if info.file_size > MAX_OFFICE_PART_BYTES:
            raise ValueError("Office 压缩包单个部件解压后过大")
        total += max(0, int(info.file_size))
        if total > MAX_OFFICE_TOTAL_BYTES:
            raise ValueError("Office 压缩包解压后总体积过大")


def read_office_part(
    archive: zipfile.ZipFile,
    name: str,
    *,
    max_bytes: int = MAX_OFFICE_PART_BYTES,
) -> bytes:
    info = archive.getinfo(name)
    if info.file_size > max_bytes:
        raise ValueError("Office 部件超过解压大小限制")
    with archive.open(info) as handle:
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("Office 部件超过解压大小限制")
    return data


def _docx_text_part_names(archive: zipfile.ZipFile) -> list[str]:
    names = []
    wanted_prefixes = (
        "word/document.xml",
        "word/header",
        "word/footer",
        "word/footnotes.xml",
        "word/endnotes.xml",
        "word/comments.xml",
    )
    for name in archive.namelist():
        if not name.startswith("word/") or not name.endswith(".xml"):
            continue
        if name == "word/document.xml" or any(name.startswith(prefix) for prefix in wanted_prefixes[1:]):
            names.append(name)
    return sorted(names, key=lambda item: (item != "word/document.xml", item))

def _docx_xml_to_text(data: bytes) -> str:
    root = ElementTree.fromstring(data)
    paragraphs: list[str] = []
    for paragraph in root.iter():
        if not paragraph.tag.endswith("}p"):
            continue
        pieces = [
            node.text or ""
            for node in paragraph.iter()
            if node.tag.endswith("}t") or node.tag.endswith("}instrText")
        ]
        text = "".join(pieces).strip()
        if text:
            paragraphs.append(text)
    if paragraphs:
        return "\n".join(paragraphs)
    pieces = [node.text or "" for node in root.iter() if node.tag.endswith("}t")]
    return " ".join(piece.strip() for piece in pieces if piece.strip())

def _read_xlsx_sheet_refs(archive: zipfile.ZipFile) -> list[tuple[str, str]]:
    fallback = [
        (Path(name).stem, name)
        for name in archive.namelist()
        if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
    ]
    try:
        workbook = ElementTree.fromstring(read_office_part(archive, "xl/workbook.xml"))
        rels = ElementTree.fromstring(read_office_part(archive, "xl/_rels/workbook.xml.rels"))
    except KeyError:
        return fallback

    rel_targets: dict[str, str] = {}
    for rel in rels.iter():
        rel_id = rel.attrib.get("Id")
        target = rel.attrib.get("Target")
        if not rel_id or not target:
            continue
        target = target.replace("\\", "/")
        if target.startswith("/"):
            path = target.lstrip("/")
        elif target.startswith("xl/"):
            path = target
        else:
            path = "xl/" + target.lstrip("/")
        rel_targets[rel_id] = path

    sheets: list[tuple[str, str]] = []
    for sheet in workbook.iter():
        if not sheet.tag.endswith("}sheet"):
            continue
        name = sheet.attrib.get("name") or f"sheet{len(sheets) + 1}"
        rel_id = sheet.attrib.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
        path = rel_targets.get(rel_id or "")
        if path and path in archive.namelist():
            sheets.append((name, path))
    return sheets or fallback

def _read_xlsx_shared_strings(archive: zipfile.ZipFile) -> list[str]:
    try:
        root = ElementTree.fromstring(read_office_part(archive, "xl/sharedStrings.xml"))
    except KeyError:
        return []
    strings = []
    for item in root.iter():
        if item.tag.endswith("}si"):
            strings.append("".join(node.text or "" for node in item.iter() if node.tag.endswith("}t")))
    return strings

def _first_xlsx_sheet_name(archive: zipfile.ZipFile) -> str:
    for name in archive.namelist():
        if name.startswith("xl/worksheets/sheet") and name.endswith(".xml"):
            return name
    raise KeyError("没有找到工作表")

def _read_xlsx_sheet_rows(
    archive: zipfile.ZipFile,
    sheet_name: str,
    shared: list[str],
) -> list[list[str]]:
    root = ElementTree.fromstring(read_office_part(archive, sheet_name))
    rows: list[list[str]] = []
    for row in root.iter():
        if not row.tag.endswith("}row"):
            continue
        values: list[str] = []
        for cell in row:
            if not cell.tag.endswith("}c"):
                continue
            cell_type = cell.attrib.get("t")
            raw = ""
            for child in cell:
                if child.tag.endswith("}v") and child.text is not None:
                    raw = child.text
                    break
                if child.tag.endswith("}is"):
                    raw = "".join(node.text or "" for node in child.iter() if node.tag.endswith("}t"))
                    break
            if cell_type == "s" and raw.isdigit():
                index = int(raw)
                raw = shared[index] if index < len(shared) else raw
            values.append(raw)
        if any(value != "" for value in values):
            rows.append(values)
    return rows
