#!/usr/bin/env python3
"""Generate Ajandam annual-plan template catalogs for all 61 MEB vocational areas.

Examples:
    python tool/generate_area_catalogs.py --list-areas
    python tool/generate_area_catalogs.py --area "Bilişim Teknolojileri" --dry-run
    python tool/generate_area_catalogs.py --area bilisim-teknolojileri --out build/ajandam-dersler
    python tool/generate_area_catalogs.py --all --grades 9,10,11,12 --out build/ajandam-dersler
    python tool/generate_area_catalogs.py --area "Muhasebe ve Finansman" --local-dbf-dir ./dbfs

Optional dependency for reading PDF files:
    pip install pdfplumber
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from html import unescape
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

MEB_HOST = "meslek.meb.gov.tr"
DEFAULT_AREA_NAME = "Muhasebe ve Finansman"
SCHEMA_VERSION = 1
TR_MAP = str.maketrans({
    "İ": "i",
    "I": "i",
    "ı": "i",
    "i": "i",
    "Ç": "c",
    "ç": "c",
    "Ğ": "g",
    "ğ": "g",
    "Ö": "o",
    "ö": "o",
    "Ş": "s",
    "ş": "s",
    "Ü": "u",
    "ü": "u",
})
DATE_RE = re.compile(r"\b\d{2}\.\d{2}\.\d{4}\b")
GRADE_RE = re.compile(r"^(9|10|11|12|11-12)$")
YEAR_RE = re.compile(r"^\d{4}-\d{4}$")
HASH_RE = re.compile(r"^[a-f0-9]{64}$")
ISBN_RE = re.compile(
    r"ISBN[:\s-]*((?:97[89][\s-]?)?(?:\d[\s-]?){9}[\dXx])\b",
    re.IGNORECASE,
)
CODE_RE = re.compile(r"(?:SDB|OB|D)\d+(?:\.\d+)*")


def area_slug(area: str) -> str:
    """Normalize a Turkish area name to an ASCII URL/file slug matching Dart areaSlug()."""
    folded = area.translate(TR_MAP).lower()
    slug = re.sub(r"[^a-z0-9]+", "-", folded)
    return slug.strip("-")


def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def load_area_courses(
    path: Path | None = None,
    school_type: str = "MTAL",
) -> dict[str, dict[str, list[str]]]:
    if path is not None:
        target = path
    elif school_type.upper() == "MESEM":
        target = repo_root() / "assets" / "mesem_areas.json"
    else:
        target = repo_root() / "assets" / "area_courses.json"
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {target}")
    return data


def normalize_match_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.translate(TR_MAP).lower())


def _strip_tags(fragment: str) -> str:
    text = re.sub(r"<[^>]+>", " ", fragment)
    return re.sub(r"\s+", " ", unescape(text)).strip()


def _extract_row_date(html: str, start_idx: int) -> str | None:
    snippet = html[start_idx : min(len(html), start_idx + 3000)]
    snippet = snippet.split("</ul>")[0].split("</tr>")[0]
    match = DATE_RE.search(snippet)
    return match.group(0) if match else None


@dataclass(frozen=True)
class MebLink:
    path: str
    title: str
    date: str | None
    grade: int
    kind: str  # "dbf" or "book"
    area_hint: str | None = None

    @property
    def url(self) -> str:
        clean = self.path if self.path.startswith("/") else f"/{self.path}"
        return f"https://{MEB_HOST}{urllib.parse.quote(clean, safe='/()')}"


def _normalize_meb_path(raw_href: str) -> str:
    parsed = urllib.parse.urlparse(unescape(raw_href).strip())
    path = urllib.parse.unquote(parsed.path or raw_href.strip())
    if not path.startswith("/"):
        path = f"/{path}"
    return path


def _extract_img_alt(anchor_inner: str) -> str | None:
    m = re.search(r'<img\b[^>]*\balt=["\']([^"\']+)["\']', anchor_inner, re.IGNORECASE)
    if not m:
        return None
    val = re.sub(r"\s+", " ", unescape(m.group(1))).strip()
    return val or None


def _extract_bold_title(anchor_inner: str) -> str | None:
    m = re.search(r"<b\b[^>]*>(.*?)</b>", anchor_inner, re.IGNORECASE | re.DOTALL)
    if not m:
        return None
    val = _strip_tags(m.group(1))
    return val or None


def parse_dbf_list_html(html: str, grade: int) -> list[MebLink]:
    """Extract DBF archive/PDF links and update dates from dbflistele.aspx HTML."""
    pattern = re.compile(
        r'href=["\'](?P<href>(?:https?://[^"\']*?)?/?upload/dbf\d+(?:_mem)?/[^"\']+\.(?:rar|zip|pdf))["\'][^>]*>(?P<label>.*?)</a>',
        re.IGNORECASE | re.DOTALL,
    )
    by_path: dict[str, MebLink] = {}
    order: list[str] = []
    for m in pattern.finditer(html):
        path = _normalize_meb_path(m.group("href"))
        if ".." in path or "\\" in path:
            continue
        inner = m.group("label")
        alt = _extract_img_alt(inner)
        bold = _extract_bold_title(inner)
        plain = _strip_tags(inner)
        title = bold or alt or plain or Path(path).stem
        date = _extract_row_date(html, m.start())
        if path not in by_path:
            order.append(path)
            by_path[path] = MebLink(
                path=path,
                title=title,
                date=date,
                grade=grade,
                kind="dbf",
                area_hint=alt or bold,
            )
        else:
            prev = by_path[path]
            better_title = (
                bold
                or (prev.title if prev.title != Path(path).stem else None)
                or alt
                or plain
                or prev.title
            )
            by_path[path] = MebLink(
                path=path,
                title=better_title,
                date=prev.date or date,
                grade=grade,
                kind="dbf",
                area_hint=prev.area_hint or alt or bold,
            )
    return [by_path[p] for p in order]


def parse_book_list_html(html: str, grade: int) -> list[MebLink]:
    """Extract textbook PDF links and update dates from dm_listele.aspx HTML."""
    pattern = re.compile(
        r'href=["\'](?P<href>(?:https?://[^"\']*?)?/?upload/dersmateryali/pdf/[^"\']+\.pdf)["\'][^>]*>(?P<label>.*?)</a>',
        re.IGNORECASE | re.DOTALL,
    )
    by_path: dict[str, MebLink] = {}
    order: list[str] = []
    for m in pattern.finditer(html):
        path = _normalize_meb_path(m.group("href"))
        if ".." in path or "\\" in path:
            continue
        if not path.startswith("/upload/dersmateryali/pdf/"):
            continue
        inner = m.group("label")
        alt = _extract_img_alt(inner)
        bold = _extract_bold_title(inner)
        plain = _strip_tags(inner)
        title = bold or plain or alt or Path(path).stem
        date = _extract_row_date(html, m.start())
        if path not in by_path:
            order.append(path)
            by_path[path] = MebLink(
                path=path,
                title=title,
                date=date,
                grade=grade,
                kind="book",
                area_hint=alt,
            )
        else:
            prev = by_path[path]
            better_title = bold or prev.title
            by_path[path] = MebLink(
                path=path,
                title=better_title,
                date=prev.date or date,
                grade=grade,
                kind="book",
                area_hint=prev.area_hint or alt,
            )
    return [by_path[p] for p in order]


def fetch_text(url: str, timeout: int = 60, retries: int = 3) -> str:
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (compatible; AjandamCatalogTool/1.0)"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(1.5 * attempt)
    raise last_err or RuntimeError(f"Failed to fetch {url}")


def download_file(url: str, dest: Path, timeout: int = 120, retries: int = 3) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    part = dest.with_suffix(dest.suffix + ".part")
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (compatible; AjandamCatalogTool/1.0)"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                part.write_bytes(resp.read())
            part.replace(dest)
            return dest
        except Exception as exc:
            last_err = exc
            if part.exists():
                part.unlink(missing_ok=True)
            if attempt < retries:
                time.sleep(1.5 * attempt)
    raise last_err or RuntimeError(f"Failed to download {url}")


def _head_content_length(url: str, timeout: int = 15) -> str | None:
    try:
        req = urllib.request.Request(
            url,
            method="HEAD",
            headers={"User-Agent": "Mozilla/5.0 (compatible; AjandamCatalogTool/1.0)"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.headers.get("Content-Length")
    except Exception:
        return None


def infer_grade_from_name(pdf_stem: str, fallback_grade: str) -> str:
    if re.search(r"\b11\s*[-–]\s*12\b", pdf_stem):
        return "11-12"
    m = re.search(r"(?<!\d)(9|10|11|12)(?!\d)", pdf_stem)
    return m.group(1) if m else fallback_grade


def infer_grade_from_path(file_path: Path, fallback_grade: str) -> str:
    """Infer grade from parent folder (e.g. '11.sınıf') or filename, falling back to fallback_grade."""
    for part in reversed(file_path.parts[:-1]):
        m = re.search(r"(?<!\d)(9|10|11|12)\s*\.?\s*s[ıi]n[ıi]f", part, re.IGNORECASE)
        if m:
            return m.group(1)
    return infer_grade_from_name(file_path.stem, fallback_grade)


def _is_valid_course_doc(path: Path) -> bool:
    name = path.name
    if name.startswith("._") or name.startswith("~$") or "__MACOSX" in path.parts:
        return False
    return path.suffix.lower() in (".pdf", ".docx", ".doc")


def extract_archive(archive_path: Path, out_dir: Path) -> list[Path]:
    """Extract .zip via stdlib or .rar via 7z/unrar/bsdtar/rarfile and return .pdf/.docx/.doc files."""
    out_dir.mkdir(parents=True, exist_ok=True)
    suffix = archive_path.suffix.lower()
    if suffix in (".pdf", ".docx", ".doc"):
        return [archive_path]
    if suffix == ".zip":
        with zipfile.ZipFile(archive_path) as zf:
            zf.extractall(out_dir)
    elif suffix == ".rar":
        extracted = False
        for tool in ("7z", "unrar", "tar"):
            exe = shutil.which(tool)
            if not exe:
                continue
            if tool == "7z":
                cmd = [exe, "x", "-y", f"-o{out_dir}", str(archive_path)]
            elif tool == "unrar":
                cmd = [exe, "x", "-o+", str(archive_path), str(out_dir)]
            else:
                cmd = [exe, "-xf", str(archive_path), "-C", str(out_dir)]
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode == 0:
                extracted = True
                break
        if not extracted:
            try:
                import rarfile  # type: ignore
            except ImportError as exc:
                raise RuntimeError(
                    "RAR extraction requires 7z, unrar, bsdtar, or 'pip install rarfile'."
                ) from exc
            with rarfile.RarFile(archive_path) as rf:
                rf.extractall(out_dir)
    else:
        raise ValueError(f"Unsupported archive format: {archive_path}")
    return sorted(p for p in out_dir.rglob("*") if p.is_file() and _is_valid_course_doc(p))


def convert_doc_to_docx(doc_path: Path, out_dir: Path) -> Path | None:
    """Convert legacy binary .doc to .docx via LibreOffice headless when installed."""
    exe = shutil.which("soffice") or shutil.which("libreoffice")
    if not exe:
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [exe, "--headless", "--convert-to", "docx", "--outdir", str(out_dir), str(doc_path)],
        capture_output=True,
        text=True,
        timeout=90,
    )
    if proc.returncode != 0:
        return None
    dest = out_dir / (doc_path.stem + ".docx")
    return dest if dest.exists() and dest.stat().st_size > 0 else None


def read_docx_tables(docx_path: Path) -> list[list[list[str]]]:
    """Extract tables from a .docx file using stdlib zipfile + ElementTree (paragraphs joined by '\\n')."""
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    with zipfile.ZipFile(docx_path) as zf:
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    tables: list[list[list[str]]] = []
    for tbl in root.findall(".//w:tbl", ns):
        tbl_rows: list[list[str]] = []
        for tr in tbl.findall("./w:tr", ns):
            cells: list[str] = []
            for tc in tr.findall("./w:tc", ns):
                paras: list[str] = []
                for p in tc.findall("./w:p", ns):
                    txt = "".join(t.text or "" for t in p.findall(".//w:t", ns))
                    txt = re.sub(r"\s+", " ", txt).strip()
                    if txt:
                        paras.append(txt)
                cells.append("\n".join(paras))
            if any(c for c in cells):
                tbl_rows.append(cells)
        if tbl_rows:
            tables.append(tbl_rows)
    return tables


def _parse_module_hours(cell_text: str) -> int | None:
    """Parse '40 / 36' or '40/8' or '36' -> course hour count."""
    s = re.sub(r"\s+", "", cell_text)
    m_pair = re.fullmatch(r"(\d+)/(\d+)", s)
    if m_pair:
        val = int(m_pair.group(2))
        return val if 1 <= val <= 10000 else None
    m_single = re.fullmatch(r"(\d+)", s)
    if m_single:
        val = int(m_single.group(1))
        return val if 1 <= val <= 10000 else None
    return None


def _clean_doc_course_title(raw: str, fallback: str) -> str:
    s = re.sub(r"\s+", " ", raw).strip()
    if not s:
        s = fallback.strip()
    # Strip trailing "DERSİ" / "DBF" artifacts from title rows.
    s = re.sub(r"\s+DERS[İI]\s*$", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"\s*[-_]*\s*DBF\s*$", "", s, flags=re.IGNORECASE).strip()
    # Strip leading numeric index prefixes like "1." or "4-"
    s = re.sub(r"^\d+\s*[.\-_]\s*", "", s).strip()
    return s or fallback.strip()


def _extract_mesem_module_outcomes(tables: list[list[list[str]]]) -> list[list[str]]:
    """Extract concise BİLGİ/BECERİ outcomes per KAZANIM table following the MODÜLLER table."""
    outcomes_list: list[list[str]] = []
    for tbl in tables[1:]:
        hdr = " ".join(tbl[0]).upper() if tbl else ""
        if "KAZANIM" not in hdr and "BAŞARIM" not in hdr:
            continue
        items: list[str] = []
        seen: set[str] = set()
        for r in tbl[1:]:
            if not r:
                continue
            cand = r[-1].strip()
            if not cand:
                continue
            for ln in cand.splitlines():
                cleaned = re.sub(r"^[\uf0b7•\-–*\s]*(?:\d+\s*[.)\-]\s*)?", "", ln).strip()
                if len(cleaned) < 8:
                    continue
                if cleaned.upper() in {"BİLGİ", "BECERİ", "KAZANIM", "BAŞARIM ÖLÇÜTLERİ"}:
                    continue
                key = normalize_match_key(cleaned)
                if key not in seen:
                    seen.add(key)
                    items.append(cleaned)
        outcomes_list.append(items)
    return outcomes_list


def _parse_mesem_modul_docx(
    tables: list[list[list[str]]],
    doc_name: str,
    fallback_grade: str,
) -> tuple[str, str, list[dict[str, str]]]:
    t0 = tables[0]
    raw_title = t0[0][0] if t0 and t0[0] else doc_name
    course_name = _clean_doc_course_title(raw_title, doc_name)

    start_idx = 0
    for idx, r in enumerate(t0):
        joined = " ".join(r).upper()
        if "MODÜL" in joined and "KONU" in joined:
            start_idx = idx + 1
            break
    # Skip subheader row ("Modül | Ders | Ders Saati | Ağırlık %")
    if start_idx < len(t0) and any(
        tok in " ".join(t0[start_idx]).upper()
        for tok in ("DERS SAAT", "AĞIRLIK", "MODÜL")
    ):
        start_idx += 1

    units: list[dict[str, str]] = []
    for raw_r in t0[start_idx:]:
        r = list(raw_r)
        while r and not r[-1].strip():
            r.pop()
        if not r:
            continue
        joined = " ".join(r).upper()
        if "TOPLAM" in joined:
            break
        theme = re.sub(r"\s+", " ", r[0]).strip()
        if not theme:
            # Handle continuation rows that place the previous module's topics underneath.
            if units:
                non_empty = [c.strip() for c in r if c.strip()]
                if non_empty:
                    extra_topics = [
                        re.sub(r"^[\uf0b7•\-–*\s]*(?:\d+\s*[.)]\s*)?", "", ln).strip()
                        for ln in non_empty[0].splitlines()
                        if ln.strip()
                    ]
                    if extra_topics:
                        prev_e = units[-1]["E"]
                        if prev_e == units[-1]["theme"]:
                            units[-1]["E"] = "\n".join(extra_topics)
                        else:
                            units[-1]["E"] = prev_e + "\n" + "\n".join(extra_topics)
                        if units[-1]["D"] == units[-1]["theme"]:
                            units[-1]["D"] = units[-1]["E"]
            continue
        if len(r) < 3:
            continue
        hours: int | None = None
        # Prefer explicit "40 / 36" ratio cell before falling back to trailing integers.
        for col in reversed(r[1:]):
            if "/" in col:
                parsed_h = _parse_module_hours(col)
                if parsed_h is not None:
                    hours = parsed_h
                    break
        if hours is None:
            for col in (r[-2], r[-1]):
                parsed_h = _parse_module_hours(col)
                if parsed_h is not None:
                    hours = parsed_h
                    break
        if hours is None:
            continue
        raw_topics = r[1] if len(r) >= 4 else ""
        topics = [
            re.sub(r"^[\uf0b7•\-–*\s]*(?:\d+\s*[.)]\s*)?", "", ln).strip()
            for ln in raw_topics.splitlines()
            if ln.strip()
        ]
        if not topics:
            topics = [theme]
        units.append({
            "theme": theme,
            "hours": str(hours),
            "E": "\n".join(topics),
            "D": "\n".join(topics),
        })

    if not units:
        raise ValueError(f"MESEM MODÜLLER units not found in {doc_name}")

    mod_outcomes = _extract_mesem_module_outcomes(tables)
    for idx, unit in enumerate(units):
        if idx < len(mod_outcomes) and mod_outcomes[idx]:
            unit["D"] = "\n".join(mod_outcomes[idx][:12])
    return course_name, fallback_grade, units


def _parse_classic_docx_tables(
    tables: list[list[list[str]]],
    doc_name: str,
    fallback_grade: str,
) -> tuple[str, str, list[dict[str, str]]]:
    course_name = _clean_doc_course_title(doc_name, doc_name)
    inferred_grade = fallback_grade
    units: list[dict[str, str]] = []

    t0 = tables[0]
    in_hours_table = False
    for r in t0:
        first_up = r[0].upper() if r else ""
        if "DERSİN ADI" in first_up and len(r) >= 2 and r[-1].strip():
            course_name = _clean_doc_course_title(r[-1], doc_name)
        elif "DERSİN SINIFI" in first_up and len(r) >= 2:
            if re.search(r"11\s*[-–]\s*12", r[-1]):
                inferred_grade = "11-12"
            else:
                gm = re.search(r"(?<!\d)(9|10|11|12)(?!\d)", r[-1])
                if gm:
                    inferred_grade = gm.group(1)
        joined = " ".join(r).upper()
        if "KAZANIM SAYISI VE SÜRE" in joined or ("ÖĞRENME BİRİMİ" in joined and "DERS SAATİ" in joined):
            in_hours_table = True
            continue
        if in_hours_table:
            if "TOPLAM" in joined:
                break
            if len(r) >= 4:
                # Row format: ['', theme, kaz_count, hours, weight] or [theme, kaz_count, hours, weight]
                non_empty = [c.strip() for c in r if c.strip()]
                if len(non_empty) >= 3:
                    theme = re.sub(r"\s+", " ", non_empty[0]).strip()
                    hours = _parse_module_hours(non_empty[-2])
                    if theme and hours is not None:
                        units.append({
                            "theme": theme,
                            "hours": str(hours),
                            "E": theme,
                            "D": theme,
                        })

    if not units:
        raise ValueError(f"Classic DOCX unit table not found in {doc_name}")

    # Match detail rows from table 1 (or subsequent table with ÖĞRENME BİRİMİ + KONULAR).
    detail_rows: list[list[str]] = []
    for tbl in tables[1:]:
        hdr = " ".join(tbl[0]).upper() if tbl else ""
        if "KONULAR" in hdr and ("BİRİMİ" in hdr or "KAZANIM" in hdr):
            for r in tbl[1:]:
                joined = " ".join(r).upper()
                if "UYGULAMA FAALİYETLERİ" in joined or "DERSİN UYGULANMASINA" in joined:
                    break
                if len(r) >= 3:
                    detail_rows.append(r)
            break

    for idx, unit in enumerate(units):
        d_row = detail_rows[idx] if idx < len(detail_rows) else None
        if d_row is None:
            continue
        topics = [
            re.sub(r"^[\uf0b7•\-–*\s]*(?:\d+\s*[.)]\s*)?", "", ln).strip()
            for ln in d_row[1].splitlines()
            if ln.strip()
        ]
        raw_outcomes = [
            re.sub(r"^[\uf0b7•\-–*\s]*(?:\d+\s*[.)]\s*)?", "", ln).strip()
            for ln in d_row[2].splitlines()
            if ln.strip()
        ]
        if topics:
            unit["E"] = "\n".join(topics)
        if raw_outcomes:
            unit["D"] = "\n".join(raw_outcomes[:14])
    return course_name, inferred_grade, units


def parse_docx_tables(
    tables: list[list[list[str]]],
    doc_name: str,
    source_url: str,
    grade: str,
    file_hash: str,
    form_date: str,
    year: str = "2026-2027",
    school_type: str = "MESEM",
    revision: int = 1,
    enrich_subtopics: bool = False,
) -> dict:
    """Parse tables extracted from a MEB .docx DBF file into a validated course dict."""
    if not tables:
        raise ValueError(f"No tables found in {doc_name}")
    t0_text = " ".join(c for r in tables[0] for c in r).upper()
    flat_rows = [
        [re.sub(r"\s+", " ", c).strip() for c in r if c.strip()]
        for tbl in tables
        for r in tbl
    ]
    if "İÇERİK ÇERÇEVESİ" in " ".join(c for r in flat_rows for c in r).upper():
        return parse_dbf_rows(
            rows=flat_rows,
            pdf_name=doc_name,
            source_url=source_url,
            grade=grade,
            pdf_hash=file_hash,
            form_date=form_date,
            year=year,
            school_type=school_type,
            revision=revision,
            enrich_subtopics=enrich_subtopics,
        )
    if "MODÜLLER" in t0_text and "KONULAR" in t0_text:
        course_name, inferred_grade, units = _parse_mesem_modul_docx(tables, doc_name, grade)
    elif "DERSİN ADI" in t0_text and ("KAZANIM SAYISI" in t0_text or "ÖĞRENME BİRİMİ" in t0_text):
        course_name, inferred_grade, units = _parse_classic_docx_tables(tables, doc_name, grade)
    else:
        return parse_dbf_rows(
            rows=flat_rows,
            pdf_name=doc_name,
            source_url=source_url,
            grade=grade,
            pdf_hash=file_hash,
            form_date=form_date,
            year=year,
            school_type=school_type,
            revision=revision,
            enrich_subtopics=enrich_subtopics,
        )

    if not re.search(r"\b(9|10|11|12)\b", course_name):
        course_name = f"{course_name} {inferred_grade}"
    return {
        "name": course_name,
        "model": "classic",
        "source": source_url,
        "units": units,
        "hash": file_hash,
        "formDate": form_date,
        "grade": inferred_grade,
        "schoolType": school_type,
        "year": year,
        "revision": revision,
    }


def _require_pdfplumber():
    try:
        import pdfplumber  # type: ignore
        return pdfplumber
    except ImportError:
        return None


def _require_pypdf():
    try:
        import pypdf  # type: ignore
        return pypdf
    except ImportError:
        return None


def read_pdf_tables_and_text(pdf_path: Path) -> tuple[list[list[str]], str]:
    pdfplumber = _require_pdfplumber()
    if pdfplumber is not None:
        rows: list[list[str]] = []
        chunks: list[str] = []
        with pdfplumber.open(pdf_path) as doc:
            for page in doc.pages:
                text = page.extract_text() or ""
                if text:
                    chunks.append(text)
                for table in page.extract_tables() or []:
                    for raw_row in table or []:
                        cleaned = [
                            " ".join(cell.split())
                            for cell in raw_row
                            if cell and cell.strip()
                        ]
                        if cleaned:
                            rows.append(cleaned)
        return rows, "\n".join(chunks)

    pypdf = _require_pypdf()
    if pypdf is not None:
        reader = pypdf.PdfReader(str(pdf_path))
        text = "\n".join((p.extract_text() or "") for p in reader.pages)
        return [], text

    raise RuntimeError(
        "Reading PDFs requires 'pdfplumber' (recommended) or 'pypdf'. "
        "Install with: pip install pdfplumber"
    )


def _split_numbered_items(text: str) -> list[str]:
    parts = re.split(r"(?:^|\s)(?:\d+[.)](?!\d)|[•\-–])\s*", text.strip())
    return [p.strip() for p in parts if p.strip()]


def _extract_codes(text: str) -> dict[str, str]:
    codes = CODE_RE.findall(text)
    def pick(prefix: str) -> str:
        seen: list[str] = []
        for code in codes:
            if code.startswith(prefix) and code not in seen:
                seen.append(code)
        return ", ".join(seen)

    return {
        "skills": pick("SDB"),
        "values": pick("D"),
        "literacy": pick("OB"),
    }


def _parse_maarif_rows(
    rows: list[list[str]],
    fallback_name: str,
    fallback_grade: str = "9",
) -> tuple[str, str, list[dict[str, str]]]:
    course_name = fallback_name.strip()
    inferred_grade = fallback_grade
    for r in rows:
        if r and r[0].upper() == "DERSİN ADI" and len(r) >= 2:
            course_name = r[-1].strip()
        elif r and "DERSİN SINIFI" in r[0].upper() and len(r) >= 2:
            if re.search(r"11\s*[-–]\s*12", r[-1]):
                inferred_grade = "11-12"
            else:
                gm = re.search(r"(?<!\d)(9|10|11|12)(?!\d)", r[-1])
                if gm:
                    inferred_grade = gm.group(1)

    # 1. Read authoritative (theme, hours) list from the ÖĞRENME BİRİMİ / SÜRE table.
    planned_units: list[tuple[str, int]] = []
    seen_total = False
    for r in rows:
        if not r or not re.fullmatch(r"\d+/\d+", r[-1]):
            continue
        if any("TOPLAM" in c.upper() for c in r):
            seen_total = True
            break
        if len(r) >= 2:
            t_name = r[-2].strip()
            t_hours = int(r[-1].split("/")[-1])
            if t_name and 1 <= t_hours <= 10000 and "SÜRE" not in t_name.upper():
                planned_units.append((t_name, t_hours))
    if not seen_total and len(planned_units) > 1:
        # Handle tables where TOPLAM row lacked the label: drop if last equals sum of previous.
        if sum(h for _, h in planned_units[:-1]) == planned_units[-1][1]:
            planned_units = planned_units[:-1]

    # 2. Slice ONLY the detail rows between the İÇERİK ÇERÇEVESİ header and UYGULAMA FAALİYETLERİ.
    detail_start = 0
    detail_end = len(rows)
    for idx, r in enumerate(rows):
        joined = " ".join(r).upper()
        if ("İÇERİK ÇERÇEVESİ" in joined or "ÖĞRENME ÇIKTISI GRUBU" in joined) and idx > detail_start:
            # Make sure we catch the table header after the unit/hours table.
            detail_start = idx + 1
            break
    for idx in range(detail_start, len(rows)):
        joined = " ".join(rows[idx]).upper()
        if "UYGULAMA FAALİYETLERİ" in joined or "DERSİN UYGULANMASINA" in joined:
            detail_end = idx
            break

    detail_rows: list[list[str]] = []
    for r in rows[detail_start:detail_end]:
        if len(r) < 3:
            continue
        first_up = r[0].upper()
        if first_up in {"TEMA", "ÜNİTE", "DERSİN ADI", "İÇERİK ÇERÇEVESİ", "MODÜL", "ÖĞRENME BİRİMİ /", "ÖĞRENME BİRİMİ/ MODÜL"}:
            continue
        if "TEMEL KABULLER" in " ".join(r).upper() or "KÖPRÜ KURMA" in " ".join(r).upper():
            continue
        detail_rows.append(r)

    # 3. Extract components / activities after UYGULAMA FAALİYETLERİ.
    components: list[tuple[str, str]] = []
    comp_started = False
    for r in rows[detail_end:]:
        joined = " ".join(r).upper()
        if "İLİŞKİLİ BİLEŞENLER" in joined:
            comp_started = True
            continue
        if "DERSİN UYGULANMASINA" in joined:
            break
        if comp_started and len(r) >= 2 and CODE_RE.search(r[-1]):
            step_text = r[-2].strip() if len(r) >= 3 else ""
            components.append((step_text, r[-1]))
        elif comp_started and len(r) == 1 and components and CODE_RE.search(r[0]):
            prev_step, prev_codes = components[-1]
            components[-1] = (prev_step, prev_codes + " " + r[0])

    # 4. Assemble units cleanly using planned_units as source of truth.
    units: list[dict[str, str]] = []
    if planned_units:
        for idx, (theme, hours) in enumerate(planned_units):
            d_row = detail_rows[idx] if idx < len(detail_rows) else None
            outcome = theme
            topic_text = theme
            if d_row is not None:
                if len(d_row) >= 4:
                    outcome = d_row[1].strip() or theme
                    content = d_row[3].strip()
                else:
                    outcome = d_row[0].strip() or theme
                    content = d_row[2].strip()
                topics = _split_numbered_items(content)
                topic_text = "\n".join(topics) if topics else theme
            unit: dict[str, str] = {
                "theme": theme,
                "hours": str(hours),
                "D": outcome.replace("hesaplama larını", "hesaplamalarını"),
                "E": topic_text,
            }
            if idx < len(components):
                step_text, related = components[idx]
                if step_text:
                    unit["steps"] = step_text
                for k, v in _extract_codes(related).items():
                    if v:
                        unit[k] = v
            units.append(unit)
    elif detail_rows:
        for idx, d_row in enumerate(detail_rows):
            if len(d_row) >= 4:
                theme, outcome, content = d_row[0].strip(), d_row[1].strip(), d_row[3].strip()
            else:
                theme, outcome, content = d_row[0].strip(), d_row[0].strip(), d_row[2].strip()
            if not theme or not outcome:
                continue
            topics = _split_numbered_items(content)
            unit = {
                "theme": theme,
                "hours": "4",
                "D": outcome.replace("hesaplama larını", "hesaplamalarını"),
                "E": "\n".join(topics) if topics else theme,
            }
            if idx < len(components):
                step_text, related = components[idx]
                if step_text:
                    unit["steps"] = step_text
                for k, v in _extract_codes(related).items():
                    if v:
                        unit[k] = v
            units.append(unit)
    else:
        raise ValueError(f"Maarif units not found in {fallback_name}")

    if not units:
        raise ValueError(f"No valid Maarif units extracted from {fallback_name}")
    return course_name, inferred_grade, units


BOILERPLATE_TAIL_RE = re.compile(
    r"\s+(?:kavramı(?:nı|nın)?\s+)?(?:üzerinde durulur|açıklanır|sıralanır|yapılır|alınır|anlatılır|tanımlanır|değinilir|gösterilir|ayırt edilir|kullanılır|işlenir|verilir|incelenir|belirtilir|hesaplanır|oluşturulur|uygulanır|kavranır|sayılır|örneklendirilir|özetlenir|karşılaştırılır|listelenir|gözlemlenir|fark edilir|değerlendirilir)\.?$",
    re.IGNORECASE,
)
TOC_IGNORE_RE = re.compile(
    r"(?:İÇİNDEKİLER|ICINDEKILER|ÖN\s*SÖZ|ONSOZ|TANITIMI|ÖLÇME\s+VE\s+DEĞERLENDİRME|"
    r"DEĞERLENDİRME|KAYNAKÇA|CEVAP\s+ANAHTARI|SÖZLÜK|DİZİN|GÖRSEL\s+KAYNAKÇA|EKLER|"
    r"İSTİKLAL\s+MARŞI|GENÇLİĞE\s+HİTABE|KISALTMALAR|HAZIRLAYANLAR|ÖĞRENME\s+BİRİMİ$)",
    re.IGNORECASE,
)


def _clean_bullet_phrase(text: str) -> str:
    s = re.sub(r"^[\uf0b7•\-–*\d.)\s]+", "", text).strip()
    s = re.sub(r"\s+", " ", s)
    prev = None
    while prev != s:
        prev = s
        s = BOILERPLATE_TAIL_RE.sub("", s).strip(" .,;:")
    if len(s) > 78:
        s = s[:75].rsplit(" ", 1)[0].strip(" .,;:")
    if s and s[0].islower():
        s = s[0].upper() + s[1:]
    return s


def _group_bullets(parent_topic: str, bullets: list[str], target: int) -> list[str]:
    if not bullets or target <= 1:
        return [parent_topic]
    seen_norm: set[str] = set()
    cleaned: list[str] = []
    for b in bullets:
        phrase = _clean_bullet_phrase(b)
        key = normalize_match_key(phrase)
        if not phrase or len(phrase) < 4 or key in seen_norm:
            continue
        seen_norm.add(key)
        cleaned.append(phrase)
    if len(cleaned) < 2:
        return [parent_topic]
    k = max(2, min(target, len(cleaned)))
    groups: list[str] = []
    base_len = len(parent_topic.strip())
    use_prefix = base_len > 0 and base_len <= 32
    for i in range(k):
        lo = i * len(cleaned) // k
        hi = (i + 1) * len(cleaned) // k
        chunk = cleaned[lo:hi]
        if not chunk:
            continue
        # Keep concise readable labels (at most 2 short phrases joined with " ve ").
        if len(chunk) == 1:
            label = chunk[0]
        elif len(chunk) == 2 and len(chunk[0]) + len(chunk[1]) <= 68:
            label = f"{chunk[0]}, {chunk[1]}"
        else:
            label = f"{chunk[0]} – {chunk[-1]}"
        full = f"{parent_topic} – {label}" if use_prefix else label
        if len(full) > 120:
            full = label[:117].rstrip(" ,;–-")
        groups.append(full)
    return groups or [parent_topic]


def _expand_unit_from_dbf_bullets(
    unit: dict[str, str],
    bullets_per_topic: list[list[str]],
    max_subtopics: int = 12,
) -> bool:
    topics = [t.strip() for t in unit.get("E", "").split("\n") if t.strip()]
    outcomes = [o.strip() for o in unit.get("D", "").split("\n") if o.strip()]
    hours = int(unit.get("hours", "1") or "1")
    if not topics or len(bullets_per_topic) != len(topics):
        return False
    # Only expand when topics would otherwise repeat across multiple weeks (avg >= 6h per topic).
    if hours / len(topics) < 6 and max(len(b) for b in bullets_per_topic) < 4:
        return False
    cap = max(1, min(hours, max_subtopics))
    per_topic_hours = [max(1, hours // len(topics)) for _ in topics]
    new_e: list[str] = []
    new_d: list[str] = []
    changed = False
    for idx, topic in enumerate(topics):
        parent_outcome = outcomes[idx] if idx < len(outcomes) else (outcomes[0] if outcomes else topic)
        bullets = bullets_per_topic[idx]
        remaining_budget = max(1, cap - len(new_e) - (len(topics) - idx - 1))
        if per_topic_hours[idx] >= 6 and len(bullets) >= 2 and remaining_budget >= 2:
            target = max(2, min(round(per_topic_hours[idx] / 3), 6, remaining_budget, len(bullets)))
            expanded = _group_bullets(topic, bullets, target)
            if len(expanded) > 1:
                changed = True
            for sub in expanded:
                new_e.append(sub)
                new_d.append(parent_outcome)
        else:
            new_e.append(topic)
            new_d.append(parent_outcome)
    if changed and len(new_e) <= cap:
        unit["E"] = "\n".join(new_e)
        unit["D"] = "\n".join(new_d)
        return True
    return False


def _parse_classic_rows(
    rows: list[list[str]],
    fallback_name: str,
    enrich_subtopics: bool = False,
) -> tuple[str, list[dict[str, str]], list[list[list[str]]]]:
    name = fallback_name.strip()
    units: list[dict[str, str]] = []
    total = 0
    for r in rows:
        if len(r) < 3 or not r[-2].isdigit():
            continue
        if "TOPLAM" in r[0].upper() or r[-1] == "100":
            total = int(r[-2])
            break
        if len(r) >= 4:
            theme = r[-4].strip()
        else:
            continue
        hours = int(r[-2])
        if theme and 1 <= hours <= 10000:
            units.append({"theme": theme, "hours": str(hours)})

    if not units:
        raise ValueError(f"Classic unit table not found in {fallback_name}")
    hour_sum = sum(int(u["hours"]) for u in units)
    if total and total != hour_sum:
        # Allow minor page-split discrepancies while still rejecting clearly broken tables.
        if abs(total - hour_sum) > max(6, int(total * 0.45)):
            raise ValueError(
                f"Hour mismatch for {name}: total={total}, sum={hour_sum}"
            )

    detail = [
        r for r in rows
        if len(r) >= 2
        and len(r[-1]) > 25
        and re.match(r"^(?:1[.)\-]|•)", r[-2])
        and re.match(r"^(?:1[.)\-]|•)", r[-1])
    ]
    dangling_theme_re = re.compile(
        r"\b(ve|ile|veya|için|göre|olan|sürecinin|işlemlerinin|sisteminin|"
        r"kavramının|yönetiminin|tekniklerinin|uygulamalarının|programının|"
        r"alanının|hizmetlerinin|ürünlerinin)\s*$",
        re.IGNORECASE,
    )
    all_unit_bullets: list[list[list[str]]] = []
    for unit, r in zip(units, detail):
        if len(r) >= 3:
            detail_head = re.sub(r"\s+", " ", r[0]).strip()
            dm = re.match(r"^\d+\s*\.\s*(.+)$", detail_head)
            if dm:
                detail_theme = dm.group(1).strip()
                summary_theme = unit["theme"].strip()
                if detail_theme and (
                    dangling_theme_re.search(summary_theme)
                    or (
                        len(detail_theme) > len(summary_theme)
                        and detail_theme.lower().startswith(summary_theme.lower())
                    )
                ):
                    unit["theme"] = detail_theme
        topics = _split_numbered_items(r[-2])
        raw_outcomes = _split_numbered_items(r[-1])
        outcomes: list[str] = []
        bullets_per_topic: list[list[str]] = []
        for o in raw_outcomes:
            parts = re.split(r"[\uf0b7•]", o)
            head = parts[0].strip()
            if head:
                outcomes.append(head)
                bullets_per_topic.append([p.strip() for p in parts[1:] if p.strip()])
        unit["E"] = "\n".join(topics) if topics else unit["theme"]
        unit["D"] = "\n".join(outcomes) if outcomes else unit["E"]
        if enrich_subtopics and len(bullets_per_topic) == len(topics):
            _expand_unit_from_dbf_bullets(unit, bullets_per_topic)
        all_unit_bullets.append(bullets_per_topic)
    for unit in units:
        if not unit.get("E", "").strip():
            unit["E"] = unit["theme"]
        if not unit.get("D", "").strip():
            unit["D"] = unit["E"]
    return name, units, all_unit_bullets


def download_book_pdf(book_path: str, cache_dir: Path, timeout: int = 60, retries: int = 2) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    safe_name = Path(book_path).name
    dest = cache_dir / safe_name
    if dest.exists() and dest.stat().st_size > 10_000:
        return dest
    clean = book_path if book_path.startswith("/") else f"/{book_path}"
    url = f"https://{MEB_HOST}{urllib.parse.quote(clean, safe='/()')}"
    part = dest.with_suffix(".pdf.part")
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (compatible; AjandamCatalogTool/1.0)"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp, open(part, "wb") as f:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
            part.replace(dest)
            return dest
        except Exception as exc:
            last_err = exc
            if part.exists():
                part.unlink(missing_ok=True)
            if attempt < retries:
                time.sleep(2.0 * attempt)
    raise last_err or RuntimeError(f"Failed to download textbook {url}")


def _clean_toc_title(raw: str) -> tuple[str, int | None]:
    s = re.sub(r"\s+", " ", raw).strip()
    page_num: int | None = None
    # Strip trailing dot-leaders + page numbers, e.g. "Stok Kavramı ....... 39"
    m_trail = re.search(r"(?:\.{2,}|\s+)(\d{1,4})\s*$", s)
    if m_trail:
        cand = int(m_trail.group(1))
        if 1 <= cand <= 1200:
            page_num = cand
            s = s[: m_trail.start()].strip()
    s = re.sub(r"\.{2,}", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" .·-–:")
    return s, page_num


def _title_case_tr(text: str) -> str:
    if not text.isupper() or len(text) <= 4:
        return text
    lower_map = str.maketrans({"İ": "i", "I": "ı"})
    words = text.translate(lower_map).lower().split()
    minor = {"ve", "ile", "de", "da", "veya", "için", "ya"}
    out = []
    for i, w in enumerate(words):
        if i > 0 and w in minor:
            out.append(w)
        elif w in {"erp", "kdv", "sgk", "vb.", "4p", "swot", "crm"}:
            out.append(w.upper())
        elif w.startswith("i"):
            out.append("İ" + w[1:])
        else:
            out.append(w[0].upper() + w[1:])
    return " ".join(out)


def parse_toc_structure(toc_text: str) -> list[dict]:
    """Parse hierarchical MEB textbook TOC text into units -> sections -> subtopics (no page numbers emitted)."""
    units: list[dict] = []
    pending_unit_num: str | None = None
    seen_entry_keys: set[tuple[str, str]] = set()
    lines = [ln.strip() for ln in toc_text.splitlines() if ln.strip()]
    for ln in lines:
        # Skip standalone page numbers / dots / headers.
        if re.fullmatch(r"[\d.\s·]+", ln):
            if re.fullmatch(r"\d{1,2}\.", ln):
                pending_unit_num = ln.rstrip(".")
            continue
        if TOC_IGNORE_RE.search(ln) and not re.match(r"^\d+\s*\.\s*\d+", ln):
            if units and re.search(r"ÖLÇME|OLCME", ln.upper()):
                _, end_pg = _clean_toc_title(ln)
                if isinstance(end_pg, int):
                    units[-1]["end_page"] = end_pg
            pending_unit_num = None
            continue
        # Handle split unit number line ("2." followed by "PAZARLAMA KARMASI YAKLAŞIMLARI").
        if pending_unit_num and not re.match(r"^\d", ln) and len(ln) >= 5:
            title, page_num = _clean_toc_title(ln)
            if title and not TOC_IGNORE_RE.search(title):
                units.append({"num": pending_unit_num, "title": _title_case_tr(title), "page": page_num, "items": []})
            pending_unit_num = None
            continue
        pending_unit_num = None

        # Match numbered entries like "2. STOK...", "2.1. STOK...", "2.1.6 . Paket...", "2.1.6.1. Varyant..."
        m = re.match(r"^(\d{1,2})(?:\s*\.\s*(\d{1,2}))?(?:\s*\.\s*(\d{1,2}))?(?:\s*\.\s*(\d{1,2}))?\s*\.?\s+(.+)$", ln)
        if not m:
            continue
        parts = [p for p in m.groups()[:4] if p is not None]
        raw_rest = m.group(5)
        title, page_num = _clean_toc_title(raw_rest)
        if not title or len(title) < 3 or TOC_IGNORE_RE.search(title):
            continue
        # Filter out lone year/number false positives.
        if re.fullmatch(r"\d+", title):
            continue
        code = ".".join(parts)
        norm = normalize_match_key(title)
        if (parts[0], norm) in seen_entry_keys:
            continue
        seen_entry_keys.add((parts[0], norm))
        nice_title = _title_case_tr(title)
        depth = len(parts)
        if depth == 1:
            units.append({"num": parts[0], "title": nice_title, "page": page_num, "items": []})
        else:
            if not units:
                continue
            parent_unit = next((u for u in reversed(units) if u["num"] == parts[0]), units[-1])
            parent_unit["items"].append({
                "code": code,
                "depth": depth,
                "title": nice_title,
                "page": page_num,
            })
    return units


def extract_book_toc_structure(pdf_path: Path) -> list[dict]:
    """Read pages 1..18 of a MEB textbook PDF and extract hierarchical TOC structure."""
    pdfplumber = _require_pdfplumber()
    if pdfplumber is None:
        return []
    toc_chunks: list[str] = []
    started = False
    with pdfplumber.open(pdf_path) as doc:
        limit = min(18, len(doc.pages))
        for idx in range(limit):
            txt = doc.pages[idx].extract_text() or ""
            upper = txt.upper()
            is_toc_page = (
                "İÇİNDEKİLER" in upper
                or "ICINDEKILER" in upper
                or (started and len(re.findall(r"\b\d+\.\d+\.", txt)) >= 3)
            )
            if is_toc_page:
                started = True
                toc_chunks.append(txt)
            elif started and toc_chunks:
                # Stop after leaving contiguous TOC pages.
                if "1." in txt and ("ÖĞRENME" in upper or "KONULAR" in upper or "BEKLENTİLER" in upper):
                    break
                if len(toc_chunks) >= 4:
                    break
    if not toc_chunks:
        return []
    return parse_toc_structure("\n".join(toc_chunks))


def _collapse_toc_items(
    items: list[dict],
    max_items: int,
    unit_end_page: int | None = None,
) -> tuple[list[str], list[int]]:
    """Select clean level-2/level-3/level-4 sub-headings with TOC numbers (no page numbers) and optional weights."""
    d2 = [it for it in items if it["depth"] == 2]
    d3 = [it for it in items if it["depth"] == 3]
    d4_by_d3: dict[str, list[dict]] = {}
    for it in items:
        if it["depth"] == 4:
            code = str(it.get("code", "")).strip()
            if "." in code:
                parent = code.rsplit(".", 1)[0]
                d4_by_d3.setdefault(parent, []).append(it)

    candidates: list[tuple[str, int | None]] = []
    if len(d3) >= 2 or d4_by_d3:
        current_d2_code = ""
        current_d2_title = ""
        for it in items:
            if it["depth"] == 2:
                current_d2_code = str(it.get("code", "")).strip()
                current_d2_title = str(it.get("title", "")).strip()
            elif it["depth"] == 3:
                child_code = str(it.get("code", "")).strip()
                children4 = d4_by_d3.get(child_code, [])
                # Skip duplicate/all-caps activity summaries like "STOK KARTI OLUŞTURMA ... UYGULAMASI"
                if (
                    not children4
                    and it["title"].upper().endswith("UYGULAMASI")
                    and child_code.endswith(".1")
                ):
                    if any(child_code.rsplit(".", 1)[0] in c[0] for c in candidates):
                        continue
                d3_head = f"{child_code}. {it['title']}" if child_code else it["title"]
                d2_head = (
                    f"{current_d2_code}. {current_d2_title}"
                    if current_d2_code and current_d2_title
                    else current_d2_title
                )
                prefix = f"{d2_head} – {d3_head}" if d2_head else d3_head
                if children4:
                    for ch in children4:
                        c4_code = str(ch.get("code", "")).strip()
                        c4_label = f"{c4_code}. {ch['title']}" if c4_code else ch["title"]
                        candidates.append((f"{prefix} – {c4_label}"[:260].strip(), ch.get("page")))
                else:
                    candidates.append((prefix[:260].strip(), it.get("page")))
    elif len(d2) >= 1:
        candidates = [
            (
                (f"{it['code']}. {it['title']}" if it.get("code") else it["title"])[:260].strip(),
                it.get("page"),
            )
            for it in d2
        ]

    # Deduplicate while keeping order.
    deduped: list[tuple[str, int | None]] = []
    seen: set[str] = set()
    for label, pg in candidates:
        k = normalize_match_key(label)
        if not k or k in seen:
            continue
        seen.add(k)
        deduped.append((label, pg))

    if not deduped:
        return [], []

    cap = max(1, max_items)
    if len(deduped) > cap:
        grouped: list[tuple[str, int | None]] = []
        for i in range(cap):
            lo = i * len(deduped) // cap
            hi = (i + 1) * len(deduped) // cap
            chunk = deduped[lo:hi]
            if not chunk:
                continue
            if len(chunk) == 1:
                lbl = chunk[0][0]
            else:
                split_parts = [c[0].split(" – ") for c in chunk]
                common_len = 0
                min_len = min(len(p) for p in split_parts)
                while common_len < min_len - 1 and len({p[common_len] for p in split_parts}) == 1:
                    common_len += 1
                prefix = " – ".join(split_parts[0][:common_len])
                tails = []
                for p in split_parts:
                    t = " – ".join(p[common_len:]).strip()
                    if t and t not in tails:
                        tails.append(t)
                if len(tails) <= 3:
                    candidate_body = " / ".join(tails)
                else:
                    candidate_body = f"{tails[0]} / {tails[-1]}"
                full_with_prefix = f"{prefix} – {candidate_body}" if prefix else candidate_body
                if len(full_with_prefix) <= 255:
                    lbl = full_with_prefix
                else:
                    lbl = f"{prefix} – {tails[0]}" if prefix else tails[0]
            grouped.append((lbl[:260].strip(), chunk[0][1]))
        deduped = grouped

    labels = [lbl for lbl, _ in deduped]
    pages = [pg for _, pg in deduped]
    weights: list[int] = []
    if len(labels) >= 2 and all(isinstance(pg, int) for pg in pages):
        i = 0
        while i < len(pages):
            pg = pages[i]
            j = i + 1
            while j < len(pages) and pages[j] <= pg:
                j += 1
            if j < len(pages):
                next_pg = pages[j]
            elif isinstance(unit_end_page, int) and unit_end_page > pg:
                next_pg = unit_end_page
            else:
                next_pg = pg + 1
            span = max(1, next_pg - pg)
            count = j - i
            per_item = max(2, min(200, round(10.0 * span / count)))
            weights.extend([per_item] * count)
            i = j
    return labels, weights


def enrich_course_with_book_toc(course: dict, toc_units: list[dict], max_subtopics: int = 12) -> int:
    """Enrich course units using matched textbook TOC sub-headings (NO page numbers). Returns enriched unit count."""
    if not toc_units:
        return 0
    enriched_count = 0
    course_units = course.get("units", [])
    used_toc: set[int] = set()
    for idx, unit in enumerate(course_units):
        u_key = normalize_match_key(unit.get("theme", ""))
        best_i: int | None = None
        best_score = 0.0
        for ti, tu in enumerate(toc_units):
            if ti in used_toc:
                continue
            t_key = normalize_match_key(tu.get("title", ""))
            if not u_key or not t_key:
                continue
            if u_key == t_key or u_key in t_key or t_key in u_key:
                score = 1.0
            else:
                u_words = set(re.findall(r"[a-z0-9]{4,}", unit.get("theme", "").translate(TR_MAP).lower()))
                t_words = set(re.findall(r"[a-z0-9]{4,}", tu.get("title", "").translate(TR_MAP).lower()))
                score = len(u_words & t_words) / max(1, len(u_words)) if u_words else 0.0
            if score > best_score:
                best_score = score
                best_i = ti
        if best_i is None and idx < len(toc_units) and idx not in used_toc and len(course_units) == len(toc_units):
            best_i = idx
        if best_i is None or (best_score < 0.45 and len(course_units) != len(toc_units)):
            continue
        used_toc.add(best_i)
        hours = int(unit.get("hours", "1") or "1")
        has_d4 = any(it.get("depth") == 4 for it in toc_units[best_i]["items"])
        effective_max = max(max_subtopics, 24) if has_d4 else max_subtopics
        cap = max(1, min(hours, effective_max))
        unit_end_page = toc_units[best_i].get("end_page")
        if not isinstance(unit_end_page, int) and best_i + 1 < len(toc_units):
            nxt_pg = toc_units[best_i + 1].get("page")
            if isinstance(nxt_pg, int):
                unit_end_page = nxt_pg
        labels, weights = _collapse_toc_items(
            toc_units[best_i]["items"],
            cap,
            unit_end_page=unit_end_page,
        )
        existing_topics = [t.strip() for t in unit.get("E", "").split("\n") if t.strip()]
        if len(labels) >= max(2, len(existing_topics)):
            outcomes = [o.strip() for o in unit.get("D", "").split("\n") if o.strip()]
            new_d = [
                outcomes[i * len(outcomes) // len(labels)] if outcomes else unit.get("theme", "")
                for i in range(len(labels))
            ]
            unit["E"] = "\n".join(labels)
            unit["D"] = "\n".join(new_d)
            if len(weights) == len(labels) and all(w > 0 for w in weights):
                unit["weights"] = ",".join(str(w) for w in weights)
            else:
                unit.pop("weights", None)
            enriched_count += 1
    return enriched_count


def parse_dbf_rows(
    rows: list[list[str]],
    pdf_name: str,
    source_url: str,
    grade: str,
    pdf_hash: str,
    form_date: str,
    year: str = "2026-2027",
    school_type: str = "MTAL",
    revision: int = 1,
    enrich_subtopics: bool = False,
) -> dict:
    """Parse extracted PDF table rows into a validated course template dictionary."""
    is_maarif = any(
        any(token in cell.upper() for token in ("İÇERİK ÇERÇEVESİ", "ÖĞRENME ÇIKTILARI"))
        for r in rows
        for cell in r
    )
    if is_maarif:
        course_name, grade, units = _parse_maarif_rows(rows, pdf_name, grade)
        model = "maarif"
    else:
        course_name, units, _ = _parse_classic_rows(
            rows, pdf_name, enrich_subtopics=enrich_subtopics
        )
        model = "classic"

    if not re.search(r"\b(9|10|11|12)\b", course_name):
        course_name = f"{course_name} {grade}"
    return {
        "name": course_name,
        "model": model,
        "source": source_url,
        "units": units,
        "hash": pdf_hash,
        "formDate": form_date,
        "grade": grade,
        "schoolType": school_type,
        "year": year,
        "revision": revision,
    }


def extract_isbn(text: str) -> str | None:
    m = ISBN_RE.search(text)
    if not m:
        return None
    raw = re.sub(r"[\s-]+", "-", m.group(1).strip()).strip("-")
    return raw if len(re.sub(r"[^0-9Xx]", "", raw)) in (10, 13) else None


def parse_toc_pages(toc_text: str, unit_themes: list[str]) -> dict[str, str]:
    """Match textbook TOC lines to unit themes and infer start–end page ranges."""
    entries: list[tuple[str, int]] = []
    for line in toc_text.splitlines():
        cleaned = re.sub(r"\.{2,}", " ", line).strip()
        m = re.match(r"^(?:\d+[.\s]+)?(.+?)\s+(\d{1,4})$", cleaned)
        if not m:
            continue
        title, page_str = m.group(1).strip(), m.group(2)
        page_num = int(page_str)
        if 1 <= page_num <= 2000 and len(title) >= 3:
            entries.append((normalize_match_key(title), page_num))
    if not entries:
        return {}

    matched_starts: list[tuple[str, int]] = []
    for theme in unit_themes:
        key = normalize_match_key(theme)
        hit = next(
            (page for norm_title, page in entries if key and (key in norm_title or norm_title in key)),
            None,
        )
        if hit is not None:
            matched_starts.append((theme, hit))

    ranges: dict[str, str] = {}
    for idx, (theme, start) in enumerate(matched_starts):
        if idx + 1 < len(matched_starts):
            end = max(start, matched_starts[idx + 1][1] - 1)
            ranges[theme] = f"{start}–{end}"
        else:
            ranges[theme] = str(start)
    return ranges


def validate_catalog(catalog: dict, expected_area: str | None = None) -> list[str]:
    """Validate a catalog dict against every rule in lib/services/annual_library.dart."""
    errors: list[str] = []
    if not isinstance(catalog, dict):
        return ["Catalog must be a JSON object."]
    if catalog.get("schema") != 1:
        errors.append("schema must be 1.")
    version = catalog.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        errors.append("version must be an integer >= 1.")
    area = catalog.get("area")
    if not isinstance(area, str) or not area.strip() or len(area) > 160:
        errors.append("area must be a non-empty string (<= 160 chars).")
    elif expected_area and area_slug(area) != area_slug(expected_area):
        errors.append(f"area mismatch: expected '{expected_area}', got '{area}'.")

    courses = catalog.get("courses")
    if not isinstance(courses, list) or not (1 <= len(courses) <= 400):
        errors.append("courses must be a list of 1..400 items.")
        return errors

    seen: set[str] = set()
    for idx, c in enumerate(courses):
        prefix = f"courses[{idx}]"
        if not isinstance(c, dict):
            errors.append(f"{prefix}: must be an object.")
            continue
        name = c.get("name")
        year = c.get("year")
        if not isinstance(name, str) or not name.strip():
            errors.append(f"{prefix}.name: must be a non-empty string.")
        if not isinstance(year, str) or not YEAR_RE.match(year):
            errors.append(f"{prefix}.year: must match YYYY-YYYY.")
        dedup = f"{year}/{name}"
        if dedup in seen:
            errors.append(f"{prefix}: duplicate course '{dedup}'.")
        seen.add(dedup)
        if c.get("model") not in ("classic", "maarif"):
            errors.append(f"{prefix}.model: must be 'classic' or 'maarif'.")
        if c.get("schoolType") not in ("MTAL", "MESEM"):
            errors.append(f"{prefix}.schoolType: must be 'MTAL' or 'MESEM'.")
        grade = c.get("grade")
        if not isinstance(grade, str) or not GRADE_RE.match(grade):
            errors.append(f"{prefix}.grade: invalid grade '{grade}'.")
        if not isinstance(c.get("formDate"), str):
            errors.append(f"{prefix}.formDate: must be a string.")
        if c.get("isbn") is not None and not isinstance(c.get("isbn"), str):
            errors.append(f"{prefix}.isbn: must be a string if present.")
        book = c.get("book")
        if book is not None:
            if not isinstance(c.get("bookDate"), str):
                errors.append(f"{prefix}.bookDate: required when book is set.")
            if (
                not isinstance(book, str)
                or not book.startswith("/upload/dersmateryali/pdf/")
                or not book.lower().endswith(".pdf")
                or ".." in book
                or "\\" in book
            ):
                errors.append(f"{prefix}.book: invalid MEB PDF path '{book}'.")
        h = c.get("hash")
        if not isinstance(h, str) or not HASH_RE.match(h):
            errors.append(f"{prefix}.hash: must be 64-char lowercase hex sha256.")

        units = c.get("units")
        if not isinstance(units, list) or not (1 <= len(units) <= 100):
            errors.append(f"{prefix}.units: must be a list of 1..100 items.")
            continue
        for u_idx, u in enumerate(units):
            u_prefix = f"{prefix}.units[{u_idx}]"
            if not isinstance(u, dict):
                errors.append(f"{u_prefix}: must be an object.")
                continue
            try:
                hours = int(str(u.get("hours", "")))
            except ValueError:
                hours = 0
            if not (1 <= hours <= 10000):
                errors.append(f"{u_prefix}.hours: must be integer 1..10000.")
            if not str(u.get("theme", "")).strip():
                errors.append(f"{u_prefix}.theme: required.")
            if not str(u.get("E", "")).strip():
                errors.append(f"{u_prefix}.E: required.")
            for k, v in u.items():
                if not isinstance(k, str) or not isinstance(v, str) or len(v) > 12000:
                    errors.append(f"{u_prefix}.{k}: must be string <= 12000 chars.")

    raw_size = len(json.dumps(catalog, ensure_ascii=False).encode("utf-8"))
    if raw_size > 3_000_000:
        errors.append(f"Catalog exceeds 3,000,000 bytes ({raw_size}).")
    return errors


_HTML_CACHE: dict[tuple[str, int, str], str] = {}


def _fetch_meb_index_cached(
    kind: str,
    grade: int,
    kurum_id: str,
    work_dir: Path | None = None,
) -> str:
    key = (kind, grade, kurum_id)
    if key in _HTML_CACHE:
        return _HTML_CACHE[key]
    disk_file = (
        work_dir / "_html" / f"{kind}_g{grade}_k{kurum_id}.html"
        if work_dir is not None
        else None
    )
    if disk_file is not None and disk_file.exists() and disk_file.stat().st_size > 1000:
        html = disk_file.read_text(encoding="utf-8", errors="replace")
        _HTML_CACHE[key] = html
        return html
    page = "dm_listele.aspx" if kind == "book" else "dbflistele.aspx"
    url = f"https://{MEB_HOST}/{page}?sinif_kodu={grade}&kurum_id={kurum_id}"
    html = fetch_text(url)
    _HTML_CACHE[key] = html
    if disk_file is not None:
        disk_file.parent.mkdir(parents=True, exist_ok=True)
        disk_file.write_text(html, encoding="utf-8")
    return html


def rebuild_index_from_dir(out_dir: Path, school_type: str = "MTAL") -> dict:
    """Scan catalog files under <out>, validate each, and write index.json or index_mesem.json."""
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    entries: dict[str, dict] = {}
    is_mesem = school_type.upper() == "MESEM"

    if is_mesem:
        areas_dir = out_dir / "areas" / "mesem"
        if areas_dir.exists():
            for area_file in sorted(areas_dir.glob("*.json")):
                data = json.loads(area_file.read_text(encoding="utf-8"))
                errs = validate_catalog(data)
                if errs:
                    raise ValueError(f"Invalid mesem/{area_file.name}: {'; '.join(errs)}")
                slug = area_slug(data["area"])
                entries[slug] = {
                    "area": data["area"],
                    "slug": slug,
                    "version": int(data["version"]),
                    "courseCount": len(data["courses"]),
                    "file": f"areas/mesem/{area_file.name}",
                    "updatedAt": now_iso,
                }
        index_name = "index_mesem.json"
    else:
        muhasebe_slug = area_slug(DEFAULT_AREA_NAME)
        muhasebe_path = out_dir / "muhasebe.json"
        if muhasebe_path.exists():
            m_data = json.loads(muhasebe_path.read_text(encoding="utf-8"))
            errs = validate_catalog(m_data)
            if errs:
                raise ValueError(f"Invalid muhasebe.json: {'; '.join(errs)}")
            entries[muhasebe_slug] = {
                "area": m_data.get("area") or DEFAULT_AREA_NAME,
                "slug": muhasebe_slug,
                "version": int(m_data.get("version") or 1),
                "courseCount": len(m_data["courses"]),
                "file": "muhasebe.json",
                "updatedAt": now_iso,
            }

        areas_dir = out_dir / "areas"
        if areas_dir.exists():
            for area_file in sorted(areas_dir.glob("*.json")):
                data = json.loads(area_file.read_text(encoding="utf-8"))
                errs = validate_catalog(data)
                if errs:
                    raise ValueError(f"Invalid {area_file.name}: {'; '.join(errs)}")
                slug = area_slug(data["area"])
                if slug == muhasebe_slug and muhasebe_slug in entries:
                    continue
                entries[slug] = {
                    "area": data["area"],
                    "slug": slug,
                    "version": int(data["version"]),
                    "courseCount": len(data["courses"]),
                    "file": f"areas/{area_file.name}",
                    "updatedAt": now_iso,
                }
        index_name = "index.json"

    index_payload = {
        "schema": SCHEMA_VERSION,
        "generatedAt": now_iso,
        "areas": [entries[k] for k in sorted(entries)],
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / index_name).write_text(
        json.dumps(index_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return index_payload


def apply_shard(targets: list[str], shard_spec: str) -> list[str]:
    m = re.fullmatch(r"(\d+)/(\d+)", shard_spec.strip())
    if not m:
        raise ValueError(f"Invalid --shard '{shard_spec}', expected format k/n (e.g. 0/4).")
    k, n = int(m.group(1)), int(m.group(2))
    if n < 1 or not (0 <= k < n):
        raise ValueError(f"Invalid --shard '{shard_spec}': require 0 <= k < n and n >= 1.")
    return [a for i, a in enumerate(sorted(targets)) if i % n == k]


def write_catalog_outputs(
    out_dir: Path,
    area_catalogs: list[dict],
    dry_run: bool = False,
    school_type: str = "MTAL",
) -> dict:
    """Write area catalog JSON files and merge into index.json (or index_mesem.json)."""
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    is_mesem = school_type.upper() == "MESEM"
    index_name = "index_mesem.json" if is_mesem else "index.json"
    index_path = out_dir / index_name
    existing_entries: dict[str, dict] = {}
    if index_path.exists():
        try:
            old_index = json.loads(index_path.read_text(encoding="utf-8"))
            if isinstance(old_index.get("areas"), list):
                for item in old_index["areas"]:
                    if isinstance(item, dict) and item.get("slug"):
                        existing_entries[item["slug"]] = item
        except (OSError, json.JSONDecodeError):
            pass

    muhasebe_slug = area_slug(DEFAULT_AREA_NAME)
    muhasebe_path = out_dir / "muhasebe.json"
    if not is_mesem and muhasebe_slug not in existing_entries and muhasebe_path.exists():
        try:
            m_data = json.loads(muhasebe_path.read_text(encoding="utf-8"))
            if isinstance(m_data.get("courses"), list) and m_data["courses"]:
                existing_entries[muhasebe_slug] = {
                    "area": m_data.get("area") or DEFAULT_AREA_NAME,
                    "slug": muhasebe_slug,
                    "version": int(m_data.get("version") or 1),
                    "courseCount": len(m_data["courses"]),
                    "file": "muhasebe.json",
                    "updatedAt": now_iso,
                }
        except (OSError, json.JSONDecodeError, ValueError):
            pass

    for catalog in area_catalogs:
        errors = validate_catalog(catalog)
        if errors:
            raise ValueError(
                f"Invalid catalog for '{catalog.get('area')}': " + "; ".join(errors)
            )
        slug = area_slug(catalog["area"])
        if is_mesem:
            rel_file = f"areas/mesem/{slug}.json"
            area_path = out_dir / "areas" / "mesem" / f"{slug}.json"
        else:
            rel_file = (
                "muhasebe.json"
                if slug == muhasebe_slug
                else f"areas/{slug}.json"
            )
            area_path = out_dir / "areas" / f"{slug}.json"
        encoded = json.dumps(catalog, ensure_ascii=False, indent=2)
        if not dry_run:
            area_path.parent.mkdir(parents=True, exist_ok=True)
            area_path.write_text(encoded, encoding="utf-8")
            if not is_mesem and slug == muhasebe_slug:
                muhasebe_path.write_text(encoded, encoding="utf-8")
        existing_entries[slug] = {
            "area": catalog["area"],
            "slug": slug,
            "version": catalog["version"],
            "courseCount": len(catalog["courses"]),
            "file": rel_file,
            "updatedAt": now_iso,
        }

    index_payload = {
        "schema": SCHEMA_VERSION,
        "generatedAt": now_iso,
        "areas": [existing_entries[k] for k in sorted(existing_entries)],
    }
    if not dry_run:
        out_dir.mkdir(parents=True, exist_ok=True)
        index_path.write_text(
            json.dumps(index_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return index_payload


def _resolve_target_areas(
    all_areas: list[str],
    requested: list[str],
    select_all: bool,
) -> list[str]:
    if select_all:
        return sorted(all_areas)
    by_slug = {area_slug(a): a for a in all_areas}
    selected: list[str] = []
    for item in requested:
        match = by_slug.get(area_slug(item))
        if not match:
            raise SystemExit(
                f"Unknown area '{item}'. Run with --list-areas to inspect all {len(all_areas)} areas."
            )
        if match not in selected:
            selected.append(match)
    return selected


def _match_dbf_link(area: str, links: list[MebLink]) -> MebLink | None:
    target = area_slug(area)
    # 1. Exact match on card title / img alt (most reliable on meslek.meb.gov.tr)
    for link in links:
        if area_slug(link.title) == target or (
            link.area_hint and area_slug(link.area_hint) == target
        ):
            return link
    # 2. Exact stem match
    for link in links:
        if area_slug(Path(link.path).stem) == target:
            return link
    # 3. Prefer non-"pro" substring match before falling back to *pro.rar
    non_pro = [l for l in links if not Path(l.path).stem.lower().endswith("pro")]
    for pool in (non_pro, links):
        for link in pool:
            title_slug = area_slug(link.title)
            if target in title_slug or (len(title_slug) >= 5 and title_slug in target):
                return link
    first_token = target.split("-")[0]
    if len(first_token) >= 4:
        for pool in (non_pro, links):
            for link in pool:
                stem_slug = area_slug(Path(link.path).stem)
                if stem_slug.startswith(first_token) or first_token in stem_slug.split("-"):
                    return link
    return None


def _match_book_link(course_name: str, area: str, books: list[MebLink]) -> MebLink | None:
    c_clean = re.sub(r"\([^)]*\)", "", course_name)
    c_key = normalize_match_key(re.sub(r"\b(9|10|11|12)\b", "", c_clean))
    target_area = area_slug(area)
    a_key = normalize_match_key(area.split()[0])
    # 1. Strong match: book's img alt matches area AND course name matches
    if c_key:
        for book in books:
            if book.area_hint and area_slug(book.area_hint) == target_area:
                b_key = normalize_match_key(Path(book.path).stem)
                if c_key in b_key or normalize_match_key(book.title).startswith(c_key):
                    return book
        # 2. Filename contains both course and area first word
        for book in books:
            b_key = normalize_match_key(Path(book.path).stem)
            if c_key in b_key and (not a_key or a_key in b_key):
                return book
        # 3. Filename contains course name
        for book in books:
            b_key = normalize_match_key(Path(book.path).stem)
            if len(c_key) >= 6 and c_key in b_key:
                return book
    return None


def build_area_catalog(
    area: str,
    grades: list[int],
    year: str,
    school_type: str,
    version: int,
    work_dir: Path,
    local_dbf_dir: Path | None = None,
    skip_books: bool = False,
    dry_run: bool = False,
    enrich_subtopics: bool = False,
    no_pages: bool = False,
    book_cache_dir: Path | None = None,
) -> dict | None:
    courses: list[dict] = []
    seen_keys: set[str] = set()
    kurum_id = "1" if school_type == "MTAL" else "2"
    today = datetime.now().strftime("%d.%m.%Y")

    if local_dbf_dir is not None:
        pdfs = sorted(local_dbf_dir.rglob("*.pdf"))
        for pdf in pdfs:
            rows, _ = read_pdf_tables_and_text(pdf)
            pdf_hash = hashlib.sha256(pdf.read_bytes()).hexdigest()
            grade_match = re.search(r"\b(9|10|11|12)\b", pdf.stem)
            grade = grade_match.group(1) if grade_match else str(grades[0])
            source = f"https://{MEB_HOST}/upload/dbf{grade}/{area_slug(area)}.rar"
            try:
                course = parse_dbf_rows(
                    rows=rows,
                    pdf_name=pdf.stem,
                    source_url=source,
                    grade=grade,
                    pdf_hash=pdf_hash,
                    form_date=today,
                    year=year,
                    school_type=school_type,
                )
            except ValueError as exc:
                print(f"  [skip] {pdf.name}: {exc}", file=sys.stderr)
                continue
            dedup = f"{course['year']}/{course['name']}"
            if dedup not in seen_keys:
                seen_keys.add(dedup)
                courses.append(course)
    else:
        seen_archive_sizes: set[str] = set()
        books_by_grade: dict[int, list[MebLink]] = {}
        if not skip_books:
            # Textbooks on meslek.meb.gov.tr are indexed under kurum_id=1 for both MTAL and MESEM.
            for g in (9, 10, 11, 12):
                try:
                    books_by_grade[g] = parse_book_list_html(
                        _fetch_meb_index_cached("book", g, "1", work_dir), g
                    )
                except Exception as exc:
                    print(f"  [warn] Could not read book index for grade {g}: {exc}", file=sys.stderr)
                    books_by_grade[g] = []

        # Process grade 9 first so newer Maarif 9th-grade DBFs take priority over Classic bundles.
        ordered_grades = sorted(grades)
        seen_hashes: set[str] = set()
        for grade in ordered_grades:
            try:
                dbf_html = _fetch_meb_index_cached("dbf", grade, kurum_id, work_dir)
            except Exception as exc:
                print(f"  [warn] Could not fetch DBF index for grade {grade}: {exc}", file=sys.stderr)
                continue
            dbf_links = parse_dbf_list_html(dbf_html, grade)
            matched = _match_dbf_link(area, dbf_links)
            if matched is None:
                continue
            if dry_run:
                print(f"  [dry-run] [{area}] g{grade} -> {matched.url} (title={matched.title!r}, date={matched.date})")
                continue

            slug = area_slug(area)
            archive_dest = work_dir / slug / f"dbf{grade}" / Path(matched.path).name
            # Skip identical multi-grade RAR bundles (MEB often serves the same archive for 10/11/12).
            size_sig: str | None = None
            if archive_dest.exists() and archive_dest.stat().st_size > 0:
                size_sig = str(archive_dest.stat().st_size)
            elif grade in (11, 12) and seen_archive_sizes:
                size_sig = _head_content_length(matched.url)
            if size_sig and size_sig in seen_archive_sizes and grade in (11, 12):
                continue

            extract_dir = work_dir / slug / f"dbf{grade}_extracted"
            try:
                download_file(matched.url, archive_dest)
                if archive_dest.exists():
                    seen_archive_sizes.add(str(archive_dest.stat().st_size))
                pdfs = extract_archive(archive_dest, extract_dir)
            except Exception as exc:
                print(f"  [warn] Failed archive {matched.url}: {exc}", file=sys.stderr)
                continue
            for doc_file in pdfs:
                if not _is_valid_course_doc(doc_file):
                    continue
                try:
                    file_bytes = doc_file.read_bytes()
                    file_hash = hashlib.sha256(file_bytes).hexdigest()
                    if file_hash in seen_hashes:
                        continue
                    seen_hashes.add(file_hash)
                    inferred_grade = infer_grade_from_path(doc_file, str(grade))
                    suffix = doc_file.suffix.lower()
                    if suffix == ".pdf":
                        rows, _ = read_pdf_tables_and_text(doc_file)
                        course = parse_dbf_rows(
                            rows=rows,
                            pdf_name=doc_file.stem,
                            source_url=matched.url,
                            grade=inferred_grade,
                            pdf_hash=file_hash,
                            form_date=matched.date or today,
                            year=year,
                            school_type=school_type,
                            enrich_subtopics=enrich_subtopics,
                        )
                    else:
                        docx_path = doc_file
                        if suffix == ".doc":
                            converted = convert_doc_to_docx(doc_file, extract_dir / "_converted")
                            if converted is None:
                                print(
                                    f"  [skip] [{area}] {doc_file.name}: LibreOffice required for .doc",
                                    file=sys.stderr,
                                )
                                continue
                            docx_path = converted
                        tables = read_docx_tables(docx_path)
                        course = parse_docx_tables(
                            tables=tables,
                            doc_name=doc_file.stem,
                            source_url=matched.url,
                            grade=inferred_grade,
                            file_hash=file_hash,
                            form_date=matched.date or today,
                            year=year,
                            school_type=school_type,
                            enrich_subtopics=enrich_subtopics,
                        )
                except Exception as exc:
                    print(f"  [skip] [{area}] {doc_file.name}: {exc}", file=sys.stderr)
                    continue

                # Match textbook from the inferred grade first, then fall back to archive grade.
                if not skip_books:
                    book_pool: list[MebLink] = []
                    g_key = int(inferred_grade.split("-")[0])
                    book_pool.extend(books_by_grade.get(g_key, []))
                    if "11-12" == inferred_grade:
                        book_pool.extend(books_by_grade.get(12, []))
                    if not book_pool:
                        book_pool = books_by_grade.get(grade, [])
                    book = _match_book_link(course["name"], area, book_pool)
                    if book is not None:
                        course["book"] = book.path
                        course["bookDate"] = book.date or today
                        if enrich_subtopics:
                            b_cache = book_cache_dir or (work_dir / "_books")
                            try:
                                b_pdf = download_book_pdf(book.path, b_cache)
                                toc_units = extract_book_toc_structure(b_pdf)
                                enriched_n = enrich_course_with_book_toc(course, toc_units)
                                if enriched_n:
                                    print(f"  [toc] {course['name']}: {enriched_n} birim kitap içindekilerinden zenginleştirildi", flush=True)
                            except Exception as exc:
                                print(f"  [warn] TOC skipped for {course['name']}: {exc}", file=sys.stderr, flush=True)

                if no_pages:
                    for u in course.get("units", []):
                        u.pop("pages", None)
                        u.pop("topicPages", None)

                dedup = f"{course['year']}/{course['name']}"
                if dedup in seen_keys:
                    # Keep Maarif version if already present; skip duplicate Classic course.
                    existing = next((c for c in courses if f"{c['year']}/{c['name']}" == dedup), None)
                    if existing is not None:
                        if existing["model"] == "maarif" or course["model"] == existing["model"]:
                            continue
                        if course["model"] == "maarif":
                            courses.remove(existing)
                            seen_keys.discard(dedup)
                        else:
                            continue
                seen_keys.add(dedup)
                courses.append(course)
        if courses:
            books_matched = sum(1 for c in courses if c.get("book"))
            print(f"[ok] {area}: {len(courses)} ders ({books_matched} kitaplı)", flush=True)

    if dry_run and not courses:
        return None
    if not courses:
        print(f"[warn] No courses extracted for '{area}'.", file=sys.stderr)
        return None

    return {
        "schema": SCHEMA_VERSION,
        "version": version,
        "area": area,
        "courses": courses,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate multi-area MEB DBF + textbook annual plan catalogs for Ajandam."
    )
    parser.add_argument("--list-areas", action="store_true", help="List all 61 MEB areas and exit.")
    parser.add_argument("--area", action="append", default=[], help="Area name or slug (repeatable).")
    parser.add_argument("--all", action="store_true", help="Process all 61 MEB areas.")
    parser.add_argument("--exclude-area", action="append", default=[], help="Area name or slug to skip (repeatable).")
    parser.add_argument("--preserve-muhasebe", action="store_true", help="Skip Muhasebe ve Finansman and keep existing muhasebe.json indexed.")
    parser.add_argument("--grades", default="9,10,11,12", help="Comma-separated grades (default: 9,10,11,12).")
    parser.add_argument("--year", default="2026-2027", help="Academic year YYYY-YYYY (default: 2026-2027).")
    parser.add_argument("--school-type", choices=("MTAL", "MESEM"), default="MTAL")
    parser.add_argument("--local-dbf-dir", type=Path, default=None, help="Parse local DBF PDFs instead of downloading.")
    parser.add_argument("--out", type=Path, default=Path("build/ajandam-dersler"), help="Output catalog directory.")
    parser.add_argument("--work-dir", type=Path, default=Path("build/meb_cache"), help="Download/extraction cache directory.")
    parser.add_argument("--skip-books", action="store_true", help="Skip fetching textbook PDF metadata.")
    parser.add_argument("--enrich-subtopics", action="store_true", help="Enrich units with textbook TOC sub-headings and DBF bullet subtopics.")
    parser.add_argument("--no-pages", action="store_true", help="Do not emit pages or topicPages fields on units.")
    parser.add_argument("--book-cache-dir", type=Path, default=None, help="Directory for cached textbook PDFs (default: <work-dir>/_books).")
    parser.add_argument("--skip-existing", action="store_true", help="Skip areas whose output JSON already exists.")
    parser.add_argument("--shard", default=None, help="Process only shard k/n of target areas (0-indexed, e.g. 0/4).")
    parser.add_argument("--rebuild-index-only", action="store_true", help="Validate existing JSON files under --out and rebuild index.json.")
    parser.add_argument("--workers", type=int, default=4, help="Parallel worker count for multi-area builds (default: 4).")
    parser.add_argument("--dry-run", action="store_true", help="Discover/validate without writing output files.")
    parser.add_argument("--version", type=int, default=1, help="Catalog version integer (default: 1).")
    args = parser.parse_args(argv)

    area_courses = load_area_courses(school_type=args.school_type)
    all_areas = sorted(area_courses.keys())

    if args.list_areas:
        print(f"Total {args.school_type} areas: {len(all_areas)}")
        for name in all_areas:
            grades_map = area_courses[name]
            unique_courses = {c for lst in grades_map.values() for c in lst}
            print(f"  {area_slug(name):<42} {name} ({len(unique_courses)} ders)")
        return 0

    if args.rebuild_index_only:
        idx = rebuild_index_from_dir(args.out, school_type=args.school_type)
        total_courses = sum(e["courseCount"] for e in idx["areas"])
        index_name = "index_mesem.json" if args.school_type.upper() == "MESEM" else "index.json"
        print(f"Rebuilt {index_name}: {len(idx['areas'])} area(s), {total_courses} course(s).", flush=True)
        return 0

    if not args.all and not args.area:
        parser.error("Specify --list-areas, --rebuild-index-only, --all, or at least one --area.")

    grades = [int(g.strip()) for g in args.grades.split(",") if g.strip()]
    if any(g not in (9, 10, 11, 12) for g in grades):
        parser.error("--grades must contain only 9, 10, 11, 12.")

    targets = _resolve_target_areas(all_areas, args.area, args.all)
    excluded = {area_slug(a) for a in args.exclude_area}
    if args.preserve_muhasebe:
        excluded.add(area_slug(DEFAULT_AREA_NAME))
    if excluded:
        targets = [t for t in targets if area_slug(t) not in excluded]
    if args.shard:
        try:
            targets = apply_shard(targets, args.shard)
        except ValueError as exc:
            parser.error(str(exc))
        print(f"Shard {args.shard}: {len(targets)} target area(s).", flush=True)
    if args.local_dbf_dir is not None and len(targets) != 1:
        parser.error("--local-dbf-dir requires exactly one --area.")
    if args.skip_existing:
        areas_subdir = (args.out / "areas" / "mesem") if args.school_type == "MESEM" else (args.out / "areas")
        targets = [
            t for t in targets if not (areas_subdir / f"{area_slug(t)}.json").exists()
        ]
    if not targets:
        print("All target areas already generated.", flush=True)
        return 0

    # Pre-warm HTML cache once before spawning workers.
    if args.local_dbf_dir is None:
        kurum_id = "1" if args.school_type == "MTAL" else "2"
        for g in (9, 10, 11, 12):
            try:
                _fetch_meb_index_cached("dbf", g, kurum_id, args.work_dir)
                if not args.skip_books:
                    _fetch_meb_index_cached("book", g, "1", args.work_dir)
            except Exception as exc:
                print(f"[warn] Pre-warm grade {g} failed: {exc}", file=sys.stderr, flush=True)

    write_lock = threading.Lock()
    built_count = 0
    total_targets = len(targets)

    def _run_one(area_name: str) -> bool:
        catalog = build_area_catalog(
            area=area_name,
            grades=grades,
            year=args.year,
            school_type=args.school_type,
            version=args.version,
            work_dir=args.work_dir,
            local_dbf_dir=args.local_dbf_dir,
            skip_books=args.skip_books,
            dry_run=args.dry_run,
            enrich_subtopics=args.enrich_subtopics,
            no_pages=args.no_pages,
            book_cache_dir=args.book_cache_dir,
        )
        if catalog is None:
            return False
        with write_lock:
            write_catalog_outputs(
                args.out,
                [catalog],
                dry_run=args.dry_run,
                school_type=args.school_type,
            )
        return True

    workers = max(1, min(args.workers, total_targets))
    if workers == 1:
        for area in targets:
            if _run_one(area):
                built_count += 1
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(_run_one, area): area for area in targets}
            for fut in as_completed(futures):
                area = futures[fut]
                try:
                    if fut.result():
                        built_count += 1
                except Exception as exc:
                    print(f"[error] {area}: {exc}", file=sys.stderr, flush=True)

    index_name = "index_mesem.json" if args.school_type == "MESEM" else "index.json"
    index_path = args.out / index_name
    idx_count = 0
    if index_path.exists():
        try:
            idx_count = len(json.loads(index_path.read_text(encoding="utf-8")).get("areas", []))
        except Exception:
            pass
    if built_count:
        print(f"Generated {built_count}/{total_targets} catalog(s). Index entries: {idx_count}.", flush=True)
    elif not args.dry_run:
        print("No catalogs generated.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
