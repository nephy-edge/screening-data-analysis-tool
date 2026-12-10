"""Document tampering checks for uploaded files (loan tape + supporting docs).

Framework-agnostic: works on raw bytes and returns plain dicts, so the
Streamlit app and the FastAPI backend can share it. Every test returns a
result of "Pass", "Fail" or "N/A" plus a short reason. These are
indicators, not proof - a legitimate file can fail one (e.g. re-saved).
"""

import hashlib
import io
import re
import zipfile
from datetime import datetime, timedelta

# Consumer editors / converters that a bank or core system would not use.
EDITING_TOOLS = (
    "ilovepdf",
    "smallpdf",
    "sejda",
    "pdfescape",
    "pdffiller",
    "canva",
    "photoshop",
    "illustrator",
    "gimp",
    "foxit phantompdf",
    "nitro",
    "pdf-xchange",
    "pdfelement",
    "inkscape",
    "libreoffice",
    "microsoft word",
    "acrobat pro",
    "pdf candy",
    "dochub",
    "formswift",
)

MAGIC = {
    ".pdf": (b"%PDF",),
    ".xlsx": (b"PK\x03\x04",),
    ".xlsm": (b"PK\x03\x04",),
    ".docx": (b"PK\x03\x04",),
}


def _result(test: str, passed: bool | None, detail: str) -> dict:
    status = "N/A" if passed is None else ("Pass" if passed else "Fail")
    return {"Test": test, "Result": status, "Detail": detail}


def _ext(name: str) -> str:
    m = re.search(r"\.[A-Za-z0-9]+$", name)
    return m.group(0).lower() if m else ""


def _pdf_date(value) -> datetime | None:
    if not value:
        return None
    m = re.match(r"(?:D:)?(\d{4})(\d{2})?(\d{2})?(\d{2})?(\d{2})?(\d{2})?", str(value))
    if not m:
        return None
    parts = [int(p) if p else d for p, d in zip(m.groups(), (0, 1, 1, 0, 0, 0))]
    try:
        return datetime(*parts)
    except ValueError:
        return None


def _iso_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _modified_check(created: datetime | None, modified: datetime | None) -> dict:
    test = "Not modified after creation"
    if not created or not modified:
        return _result(test, None, "Creation or modification date not recorded.")
    gap = modified - created
    if gap > timedelta(days=1):
        return _result(
            test,
            False,
            f"Modified {gap.days} day(s) after it was created "
            f"({created:%Y-%m-%d} -> {modified:%Y-%m-%d}).",
        )
    return _result(test, True, f"Created {created:%Y-%m-%d}; no later modification.")


def _common_checks(name: str, data: bytes) -> list[dict]:
    ext = _ext(name)
    sigs = MAGIC.get(ext)
    if sigs is None:
        type_ok = _result(
            "File content matches extension", None, f"No signature check for '{ext or 'none'}'."
        )
    elif data.startswith(sigs):
        type_ok = _result("File content matches extension", True, f"Valid {ext} file signature.")
    else:
        type_ok = _result(
            "File content matches extension",
            False,
            f"Named {ext} but the content is a different format (renamed file).",
        )
    return [type_ok]


# ── PDF ────────────────────────────────────────────────────────────────────
def _pdf_checks(data: bytes) -> list[dict]:
    from pypdf import PdfReader

    out: list[dict] = []
    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception as e:  # noqa: BLE001 - any parse failure is itself the finding
        return [_result("PDF opens cleanly", False, f"PDF structure is damaged: {e}")]

    meta = reader.metadata or {}
    producer = str(meta.get("/Producer") or "")
    creator = str(meta.get("/Creator") or "")
    tool_text = f"{producer} {creator}".strip()

    hit = next((t for t in EDITING_TOOLS if t in tool_text.lower()), None)
    if not tool_text:
        out.append(_result("No consumer editing software", None, "Producer/Creator not recorded."))
    elif hit:
        out.append(
            _result("No consumer editing software", False, f"Made or saved with '{tool_text}'.")
        )
    else:
        out.append(_result("No consumer editing software", True, f"Generator: '{tool_text}'."))

    has_meta = bool(producer or creator or meta.get("/CreationDate"))
    out.append(
        _result(
            "Metadata present",
            has_meta,
            "Producer and dates recorded."
            if has_meta
            else "All metadata stripped - common after editing to hide the tool used.",
        )
    )

    out.append(
        _modified_check(_pdf_date(meta.get("/CreationDate")), _pdf_date(meta.get("/ModDate")))
    )

    # Each save appends a new %%EOF; linearised (web-optimised) files have 2 legitimately.
    eofs = data.count(b"%%EOF")
    allowed = 2 if b"/Linearized" in data[:2048] else 1
    out.append(
        _result(
            "No incremental edits (single save)",
            eofs <= allowed,
            f"{eofs} save section(s) found."
            if eofs > allowed
            else "Saved once; no appended edits.",
        )
    )

    annots = sum(len(p.get("/Annots") or []) for p in reader.pages)
    fields = len(reader.get_fields() or {})
    out.append(
        _result(
            "No annotations or form fields",
            annots == 0 and fields == 0,
            f"{annots} annotation(s), {fields} form field(s) - values may be overlaid."
            if annots or fields
            else "None found.",
        )
    )

    sizes = {tuple(round(float(v)) for v in p.mediabox[2:]) for p in reader.pages}
    out.append(
        _result(
            "Consistent page sizes",
            len(sizes) <= 1,
            f"{len(sizes)} different page sizes - pages may be spliced from other documents."
            if len(sizes) > 1
            else f"All {len(reader.pages)} page(s) the same size.",
        )
    )

    fonts_per_page = []
    for p in reader.pages:
        res = p.get("/Resources") or {}
        f = res.get("/Font") or {}
        fonts_per_page.append(
            {str(v.get_object().get("/BaseFont", "")).split("+")[-1] for v in f.values()}
        )
    all_fonts = (set().union(*fonts_per_page) if fonts_per_page else set()) - {""}
    out.append(
        _result(
            "Limited font set",
            len(all_fonts) <= 6 if all_fonts else None,
            f"{len(all_fonts)} fonts used: {', '.join(sorted(all_fonts)[:8])} - "
            "a stray font often marks an edited figure."
            if len(all_fonts) > 6
            else (
                f"{len(all_fonts)} font(s): {', '.join(sorted(all_fonts))}."
                if all_fonts
                else "No embedded fonts (image-only PDF)."
            ),
        )
    )

    text_chars = sum(len((p.extract_text() or "").strip()) for p in reader.pages[:5])
    out.append(
        _result(
            "Has a text layer (not a flattened image)",
            text_chars > 50,
            f"{text_chars:,} characters on the first pages."
            if text_chars > 50
            else "No extractable text - a scan or screenshot, which hides edits from these checks.",
        )
    )

    sig = any((f.get("/FT") == "/Sig") for f in (reader.get_fields() or {}).values())
    out.append(
        _result(
            "Digital signature present",
            True if sig else None,
            "Signature field found (validate in Acrobat)." if sig else "Not digitally signed.",
        )
    )
    return out


# ── Office (xlsx / xlsm / docx) ────────────────────────────────────────────
def _xml_tag(xml: str, tag: str) -> str | None:
    m = re.search(rf"<(?:\w+:)?{tag}[^>]*>([^<]*)</", xml)
    return m.group(1) if m else None


def _office_checks(data: bytes, ext: str) -> list[dict]:
    out: list[dict] = []
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return [_result("File opens cleanly", False, "Not a valid Office file.")]
    names = set(z.namelist())
    read = lambda n: z.read(n).decode("utf-8", "replace") if n in names else ""  # noqa: E731
    core, app = read("docProps/core.xml"), read("docProps/app.xml")

    application = _xml_tag(app, "Application") or ""
    creator = _xml_tag(core, "creator") or ""
    last_by = _xml_tag(core, "lastModifiedBy") or ""
    out.append(
        _result(
            "Metadata present",
            bool(core and (creator or _xml_tag(core, "created"))),
            f"App: '{application or '?'}', author: '{creator or '?'}'."
            if core
            else "Document properties stripped.",
        )
    )
    out.append(
        _modified_check(_iso_date(_xml_tag(core, "created")), _iso_date(_xml_tag(core, "modified")))
    )
    if creator and last_by:
        out.append(
            _result(
                "Last edited by the original author",
                creator == last_by,
                f"Created by '{creator}', last modified by '{last_by}'.",
            )
        )
    else:
        out.append(
            _result("Last edited by the original author", None, "Author fields not recorded.")
        )

    if ext in (".xlsx", ".xlsm"):
        wb = read("xl/workbook.xml")
        hidden = re.findall(r'<sheet[^>]*name="([^"]+)"[^>]*state="(?:hidden|veryHidden)"', wb)
        out.append(
            _result(
                "No hidden sheets",
                not hidden,
                f"Hidden sheet(s): {', '.join(hidden)}." if hidden else "All sheets visible.",
            )
        )
        sheets = [n for n in names if n.startswith("xl/worksheets/sheet")]
        hidden_rows = sum(len(re.findall(r'<row[^>]*hidden="1"', read(s))) for s in sheets)
        hidden_cols = sum(len(re.findall(r'<col[^>]*hidden="1"', read(s))) for s in sheets)
        out.append(
            _result(
                "No hidden rows or columns",
                hidden_rows == 0 and hidden_cols == 0,
                f"{hidden_rows} hidden row(s), {hidden_cols} hidden column range(s)."
                if hidden_rows or hidden_cols
                else "None hidden.",
            )
        )
        ext_links = [n for n in names if n.startswith("xl/externalLinks/")]
        out.append(
            _result(
                "No links to external workbooks",
                not ext_links,
                f"{len(ext_links)} external link(s) - values may come from another file."
                if ext_links
                else "Self-contained.",
            )
        )
        out.append(
            _result(
                "No macros",
                ext != ".xlsm" and "xl/vbaProject.bin" not in names,
                "Contains VBA macros." if "xl/vbaProject.bin" in names else "No macros.",
            )
        )
    else:  # docx
        doc = read("word/document.xml")
        tracked = len(re.findall(r"<w:(?:ins|del) ", doc))
        out.append(
            _result(
                "No tracked changes",
                tracked == 0,
                f"{tracked} tracked insertion(s)/deletion(s) left in the document."
                if tracked
                else "None.",
            )
        )
    return out


def run_tamper_checks(name: str, data: bytes) -> list[dict]:
    """All checks that apply to one file, as [{Test, Result, Detail}]."""
    ext = _ext(name)
    checks = _common_checks(name, data)
    if ext == ".pdf":
        checks += _pdf_checks(data)
    elif ext in (".xlsx", ".xlsm", ".docx"):
        checks += _office_checks(data, ext)
    return checks


def run_batch(files: list[tuple[str, bytes]]) -> dict[str, list[dict]]:
    """Checks for several files, plus a cross-file duplicate check."""
    hashes: dict[str, str] = {}
    results: dict[str, list[dict]] = {}
    for name, data in files:
        digest = hashlib.sha256(data).hexdigest()
        dup = hashes.get(digest)
        hashes.setdefault(digest, name)
        checks = run_tamper_checks(name, data)
        checks.append(
            _result(
                "Not a duplicate of another upload",
                dup is None,
                f"Identical to '{dup}'." if dup else f"SHA-256 {digest[:12]}...",
            )
        )
        results[name] = checks
    return results
