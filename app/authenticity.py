"""Is a bill original, or was it changed or made up? No model here: only what the file itself proves.

Two steps:
  inspect(name, data)     the file alone: who made the PDF, what was changed in it, its signature, its QR codes
  judge(row, evidence)    the file against what was read off the bill -> the Authenticity column, with reasons

What the column says:
  Original (verified)  the government e-invoice QR matches the bill, or its digital signature is intact
  Original             no sign of a change was found. It is not a proof: a careful fake leaves no trace
  Check                something is odd but has innocent explanations too. A person should look
  Edited               the file proves that the bill was changed, or contradicts itself in a way a real one cannot
  Generated            made in Word, a design program or an AI tool while posing as something else
  Duplicate            the same bill is in this batch more than once

A signal is "strong" only when the file itself shows it. Anything that rests on characters read off
a photo is "weak", because the model can misread one: that gives Check, never Edited.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import logging
import re
import warnings
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from .engine.checks import ROUND_OFF, TAXES, gstin_valid, parse_amount, parse_date, words_amount

VERIFIED, ORIGINAL, CHECK, EDITED, GENERATED, DUPLICATE = (
    "Original (verified)", "Original", "Check", "Edited", "Generated", "Duplicate",
)
STATUSES = (VERIFIED, ORIGINAL, CHECK, EDITED, GENERATED, DUPLICATE)

logging.getLogger("pypdf").setLevel(logging.CRITICAL)


@dataclass
class Signal:
    strength: str  # "strong", "weak", "good" (speaks for the bill) or "info"
    text: str
    verdict: str = EDITED  # what a strong signal makes of the bill
    pages: tuple[int, ...] = ()  # empty: the whole file
    code: str = ""


@dataclass
class Evidence:
    kind: str = ""  # "pdf", "image" or "word"
    signals: list[Signal] = field(default_factory=list)
    texts: dict[int, str] = field(default_factory=dict)  # page -> the file's own text
    codes: dict[int, list[str]] = field(default_factory=dict)  # page -> what its QR codes say
    created: date | None = None
    modified: date | None = None
    maker: str = ""  # the program that made the file
    office: str = ""  # its name when it is one anybody can type a bill in
    background: bool = False  # its pages are printed on a full-page picture
    sha256: str = ""

    def add(self, strength: str, code: str, text: str, verdict: str = EDITED, page: int | None = None) -> None:
        self.signals.append(Signal(strength, text, verdict, (page,) if page else (), code))


# ── Programs ─────────────────────────────────────────────────────────────────

# Anyone can type or draw a bill in these. A small shop may really do so, hence only "Check" by itself.
_OFFICE = re.compile(
    r"Microsoft.{0,3} (?:Office )?(?:Word|Excel|PowerPoint|Publisher)|LibreOffice|OpenOffice|WPS (?:Office|Writer|Spreadsheets)|"
    r"Google Docs|Canva|CorelDRAW|Adobe (?:Photoshop|Illustrator|InDesign|Express)|Inkscape|GIMP|Figma|Affinity|Scribus", re.IGNORECASE)
# These change the text of a PDF that already exists. Tools that only merge or shrink (iLovePDF, Smallpdf) are not here.
_PDF_EDITOR = re.compile(
    r"Sejda|PDFescape|pdfFiller|DocHub|PhantomPDF|Foxit PDF Editor|PDFelement|PDF-XChange (?:Editor|PRO)|Nitro (?:Pro|PDF)|"
    r"Soda PDF|Master PDF Editor|Xodo|Infix|PDF Candy|Movavi|UPDF|pdfgear|Icecream", re.IGNORECASE)
_PHOTO_EDITOR = re.compile(r"Photoshop|GIMP|Canva|PicsArt|Pixlr|Figma|Affinity|paint\.net|CorelDRAW|Illustrator|Photopea|Inkscape", re.IGNORECASE)
_PHOTO_FILTER = re.compile(r"Snapseed|Lightroom|PhotoDirector|Fotor|BeFunky|Facetune|Polish", re.IGNORECASE)
# Their receipts come from their own systems, never out of an office program. Only names at the start of the
# seller's name count, and only ones that no local shop or dealer is likely to use.
_APP_ISSUER = re.compile(
    r"\s*(uber|olacabs|ola cabs|ani technologies|rapido|roppen|swiggy|bundl technologies|zomato|eternal ltd|blinkit|zepto|bigbasket|amazon|flipkart|"
    r"myntra|phonepe|google pay|paytm|one97|irctc|makemytrip|goibibo|redbus|cleartrip|interglobe|indigo airlines|air india|spicejet|starbucks|"
    r"mcdonald'?s|domino'?s|kfc|urban ?company)\b", re.IGNORECASE)
_APP_PHRASE = re.compile(r"thanks for riding|we hope you enjoyed your ride|thanks for tipping|your ride with|here'?s your receipt for your ride", re.IGNORECASE)

_AI_NAMES = re.compile(rb"(?<!With)trainedAlgorithmicMedia|Made with Google AI|ChatGPT|DALL.?E|OpenAI|Midjourney|Stable Diffusion|Adobe Firefly|Google Imagen|Ideogram|Leonardo\.Ai", re.IGNORECASE)
_AI_SIZES = {(1024, 1024), (1024, 1536), (1536, 1024), (1024, 1792), (1792, 1024), (832, 1216), (1216, 832), (896, 1152), (1152, 896), (768, 1344), (1344, 768), (848, 1264), (928, 1152)}


# ── The file alone ───────────────────────────────────────────────────────────

def inspect(name: str, data: bytes, max_pages: int = 40) -> Evidence:
    """Never raises: a check that cannot run on a file is left out."""
    evidence = Evidence(sha256=hashlib.sha256(data).hexdigest())
    steps = []
    if data[:1024].lstrip().startswith(b"%PDF-"):
        evidence.kind, steps = "pdf", [_pdf_maker, _pdf_pages, _pdf_revisions, _pdf_signature]
    elif data[:4] == b"PK\x03\x04" or data[:4] == b"\xd0\xcf\x11\xe0":
        evidence.kind, evidence.office = "word", "Microsoft Word"
        evidence.add("weak", "office", "This is a Word document: anyone can type or change it.")
    else:
        evidence.kind, steps = "image", [_image]
    for step in steps:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                step(evidence, data, max_pages)
        except Exception:  # a broken or unusual file: the reader says what is wrong with it
            logging.getLogger(__name__).debug("%s: %s", name, step.__name__, exc_info=True)
    return evidence


def _pdf_date(value: Any) -> date | None:
    found = re.match(r"D?:?(\d{4})(\d{2})(\d{2})", str(value or ""))
    try:
        return date(*map(int, found.groups())) if found else None
    except ValueError:
        return None


def _pdf_maker(evidence: Evidence, data: bytes, max_pages: int) -> None:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    info = reader.metadata or {}
    maker = " / ".join(dict.fromkeys(str(info.get(k) or "").strip() for k in ("/Creator", "/Producer") if str(info.get(k) or "").strip()))
    evidence.maker, evidence.created, evidence.modified = maker, _pdf_date(info.get("/CreationDate")), _pdf_date(info.get("/ModDate"))
    if found := _OFFICE.search(maker):
        evidence.office = re.sub(r"[®™]", "", found.group(0)).strip()
    if found := _PDF_EDITOR.search(maker):
        evidence.add("weak", "editor", f"The PDF was saved by {found.group(0)}, a program that changes the text of a PDF.")
    for number, page in enumerate(reader.pages[:max_pages], 1):
        contents = page.get_contents()
        if contents is not None and b"TouchUp_TextEdit" in contents.get_data():
            evidence.add("strong", "touchup", "Text on the page was changed with Adobe Acrobat's Edit Text tool; its mark is in the file.", page=number)
        for note in page.get("/Annots") or []:
            note = note.get_object()
            words = str(note.get("/Contents") or "")
            if note.get("/Subtype") == "/FreeText" and re.search(r"\d", words):
                evidence.add("strong", "typed-over", f"“{_short(words)}” was typed on top of the finished PDF.", page=number)


def _short(text: str, most: int = 40) -> str:
    text = " ".join(text.split())
    return text if len(text) <= most else text[: most - 1] + "…"


def _inside(point: tuple[float, float], box: tuple[float, float, float, float]) -> bool:
    return box[0] <= point[0] <= box[2] and box[1] <= point[1] <= box[3]


def _pdf_pages(evidence: Evidence, data: bytes, max_pages: int) -> None:
    """Page by page: its text, its QR codes, and text that was covered up or typed over a scan."""
    import pypdfium2 as pdfium
    import pypdfium2.raw as raw

    from .engine.reader import _pdfium

    pictures = []
    with _pdfium:
        pdf = pdfium.PdfDocument(data)
        try:
            for index in range(min(len(pdf), max_pages)):
                number, page = index + 1, pdf[index]
                text_page = page.get_textpage()
                evidence.texts[number] = text_page.get_text_range()
                _layers(evidence, raw, page, text_page, number)
                pictures.append((number, page.render(scale=2.5, grayscale=True).to_pil()))
        finally:
            pdf.close()
    if evidence.background:
        evidence.signals = [s for s in evidence.signals if (s.code, s.strength) != ("over-scan", "weak")]
    for number, picture in pictures:
        evidence.codes[number] = read_codes(picture)


def _layers(evidence: Evidence, raw, page, text_page, number: int) -> None:
    import ctypes

    width, height = page.get_size()
    texts: list[tuple[int, tuple, str]] = []  # (order drawn, box, text) of visible text
    covers: list[tuple[int, tuple]] = []  # plain white boxes
    scans: list[tuple[int, tuple]] = []  # pictures that fill most of the page
    unseen = 0
    for order, item in enumerate(page.get_objects(max_depth=3)):
        if order > 6000:
            return  # a page drawn letter by letter: too slow to compare, and not one that was typed over
        try:
            box, holder = item.get_bounds(), item.container
            while holder is not None:  # drawn inside a group: its place there -> its place on the page
                box, holder = holder.get_matrix().on_rect(*box), holder.container
        except Exception:
            continue
        if item.type == raw.FPDF_PAGEOBJ_TEXT:
            if raw.FPDFTextObj_GetTextRenderMode(item) == raw.FPDF_TEXTRENDERMODE_INVISIBLE:
                unseen += 1  # the hidden text layer of a scanner's OCR
                continue
            size = raw.FPDFTextObj_GetText(item, text_page, None, 0)
            buffer = ctypes.create_string_buffer(size * 2)
            raw.FPDFTextObj_GetText(item, text_page, ctypes.cast(buffer, ctypes.POINTER(raw.FPDF_WCHAR)), size)
            words = buffer.raw[: size * 2].decode("utf-16-le", "ignore").strip("\x00 \r\n")
            if words:
                texts.append((order, box, words))
        elif item.type == raw.FPDF_PAGEOBJ_IMAGE:
            if (box[2] - box[0]) * (box[3] - box[1]) > 0.6 * width * height:
                scans.append((order, box))
        elif item.type == raw.FPDF_PAGEOBJ_PATH:
            fill, stroke = ctypes.c_int(), ctypes.c_int()
            red, green, blue, alpha = (ctypes.c_uint() for _ in range(4))
            raw.FPDFPath_GetDrawMode(item, fill, stroke)
            if fill.value and raw.FPDFPageObj_GetFillColor(item, red, green, blue, alpha) and alpha.value > 250:
                small = (box[2] - box[0]) * (box[3] - box[1]) < 0.15 * width * height
                if small and min(red.value, green.value, blue.value) >= 245:
                    covers.append((order, box))

    if unseen > len(texts):
        evidence.texts[number] = ""  # what a scanner made of the picture: it misreads too, so it proves nothing

    middle = lambda b: ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)
    for order, cover in covers:
        under = [t for o, b, t in texts if o < order and _inside(middle(b), cover)]
        over = [t for o, b, t in texts if o > order and _inside(middle(b), cover)]
        hidden, shown = " ".join(under), " ".join(over)
        if re.search(r"\w", hidden) and hidden != shown:
            evidence.add("strong", "covered", f"“{_short(hidden)}” is hidden under a white box"
                         + (f" and “{_short(shown)}” is written over it." if shown else "."), page=number)
    # Text over a full-page picture. A bill printed on a ready-made background has that too, all over the
    # page: only a white box under the text, or a word or two by itself, tells a scan that was typed over.
    for first, scan in scans:
        typed = [(b, t) for o, b, t in texts if o > first and _inside(middle(b), scan) and re.search(r"\d", t)]
        boxed = [t for b, t in typed if any(first < o and _inside(middle(b), c) for o, c in covers)]
        if boxed:
            evidence.add("strong", "over-scan", f"“{_short(' '.join(boxed))}” was typed on a white box over the scan.", page=number)
        elif 0 < len(typed) <= 4 and len(texts) <= 8:
            evidence.add("weak", "over-scan", f"“{_short(' '.join(t for _, t in typed))}” is typed on top of a scan.", page=number)
        elif typed:
            evidence.background = True


def _pdf_revisions(evidence: Evidence, data: bytes, max_pages: int) -> None:
    """Many programs save a change at the end of the file and leave the page as it was before inside it."""
    import pypdfium2 as pdfium

    from .engine.reader import _pdfium

    ends = [found.end() for found in re.finditer(rb"%%EOF", data)][:-1]
    if not ends:
        return
    now = [evidence.texts.get(n, "") for n in sorted(evidence.texts)]
    for end in ends[-6:]:
        try:
            with _pdfium:
                pdf = pdfium.PdfDocument(data[:end])
                before = [pdf[i].get_textpage().get_text_range() for i in range(min(len(pdf), max_pages))]
                pdf.close()
        except Exception:
            continue  # not a version of its own (a file saved for fast web view has an early end mark)
        for index, (old, new) in enumerate(zip(before, now), 1):
            old_words, new_words = Counter(old.split()), Counter(new.split())
            gone, come = list((old_words - new_words).elements()), list((new_words - old_words).elements())
            if any(re.search(r"\d", word) for word in gone):
                evidence.add("strong", "revision", f"The file still holds an earlier version of this page: “{_short(' '.join(gone))}” became “{_short(' '.join(come)) or 'nothing'}”.", page=index)
                return


def _pdf_signature(evidence: Evidence, data: bytes, max_pages: int) -> None:
    """Does the digital signature still fit the bytes it signed? Who issued the certificate is not checked."""
    from asn1crypto import cms

    for found in re.finditer(rb"/ByteRange\s*\[\s*(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s*\]", data):
        start, length, second, rest = map(int, found.groups())
        digits = re.sub(rb"[^0-9A-Fa-f]", b"", data[start + length:second])
        try:
            signed = cms.ContentInfo.load(binascii.unhexlify(digits[: len(digits) // 2 * 2]))["content"]
            intact, who = _signature_fits(signed, data[start:start + length] + data[second:second + rest])
        except Exception:
            continue  # a kind of signature this does not know: say nothing
        if intact is None:
            continue
        if not intact:
            evidence.add("strong", "signature", "The digital signature no longer fits: the PDF was changed after it was signed.")
        elif not data[second + rest:].strip(b"\x00\r\n\t "):
            evidence.add("good", "signature", f"Digitally signed{f' by {who}' if who else ''}, and not changed since.")


def _signature_fits(signed, content: bytes) -> tuple[bool | None, str]:
    from cryptography import x509
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    signer = signed["signer_infos"][0]
    certificates = [c.chosen for c in signed["certificates"]]
    own = next((c for c in certificates if c.serial_number == getattr(signer["sid"].chosen, "native", {}).get("serial_number")), None) if signer["sid"].name == "issuer_and_serial_number" else None
    who = str((own.subject.native.get("common_name") if own else "") or "")
    wrapped = signed["encap_content_info"]["content"].native
    if wrapped:  # adbe.pkcs7.sha1: the signature is over the file's SHA-1
        return hashlib.sha1(content).digest() == wrapped, who
    if signer["signed_attrs"]:
        algorithm = signer["digest_algorithm"]["algorithm"].native
        digest = next(a["values"][0].native for a in signer["signed_attrs"] if a["type"].native == "message_digest")
        return hashlib.new(algorithm, content).digest() == digest, who
    if own is None:
        return None, who
    key = x509.load_der_x509_certificate(own.dump()).public_key()
    if not isinstance(key, rsa.RSAPublicKey):
        return None, who
    for method in (hashes.SHA256(), hashes.SHA1(), hashes.SHA512()):
        try:
            key.verify(signer["signature"].native, content, padding.PKCS1v15(), method)
            return True, who
        except InvalidSignature:
            continue
    return None, who  # could also be a digest this does not try: no accusation from it


def _image(evidence: Evidence, data: bytes, max_pages: int) -> None:
    from PIL import ExifTags, Image, ImageOps

    image = Image.open(io.BytesIO(data))
    exif = image.getexif()
    software = " ".join(str(exif.get(tag) or "") for tag in (ExifTags.Base.Software, ExifTags.Base.ProcessingSoftware))
    notes = " ".join(str(v) for k, v in image.info.items() if isinstance(v, str))
    head = data[:200_000] + data[-50_000:]
    xmp = " ".join(m.decode("utf-8", "ignore") for m in re.findall(rb'(?:CreatorTool|softwareAgent)[=>"\s]+([^"<]{2,80})', head))
    made = f"{software} {xmp} {notes[:2000]}"
    evidence.maker = " ".join(f"{software} {xmp}".split())
    if (ai := _AI_NAMES.search(head)) or {"parameters", "workflow", "prompt"} & set(image.info):
        said = ai.group(0).decode("latin-1") if ai else "its settings"
        evidence.add("strong", "ai", f"The picture carries the mark of an AI image tool ({said}).", GENERATED)
    elif b"compositeWithTrainedAlgorithmicMedia" in head:
        evidence.add("strong", "ai-edit", "The picture carries the mark of an AI tool that changed part of it.")
    elif found := _PHOTO_EDITOR.search(made):
        evidence.add("strong", "photo-editor", f"The picture was saved by {found.group(0)}, a picture editor.")
    elif found := _PHOTO_FILTER.search(made):
        evidence.add("weak", "photo-filter", f"The picture went through {found.group(0)}. It may only have been brightened.")
    elif image.format == "PNG" and not exif and image.size in _AI_SIZES:
        evidence.add("weak", "ai-size", f"{image.width} × {image.height} is a size AI image tools make, and not one of a phone's camera or screen.")
    if image.format == "JPEG" and image.width * image.height > 20_000_000:
        image.draft("L", (image.width // 2, image.height // 2))
    evidence.codes[1] = read_codes(ImageOps.exif_transpose(image).convert("L"))


# ── QR codes ─────────────────────────────────────────────────────────────────

def read_codes(image) -> list[str]:
    import zxingcpp
    from PIL import Image

    found: list[str] = []
    most = max(image.size)
    for scale in (1.0, 2.0 if most < 2200 else 0.5):  # a small code needs enlarging, a noisy large one the opposite
        view = image if scale == 1.0 else image.resize((round(image.width * scale), round(image.height * scale)), Image.LANCZOS)
        found += [c.text for c in zxingcpp.read_barcodes(view, formats=zxingcpp.BarcodeFormat.QRCode) if c.text not in found]
        if found:
            break
    return found


def e_invoice(code: str) -> dict[str, Any] | None:
    """The government's e-invoice QR: what the seller reported to the tax portal. It is signed by the portal."""
    parts = code.split(".")
    if len(parts) != 3 or not code.startswith("ey"):
        return None
    try:
        body = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
        inner = json.loads(body["data"]) if isinstance(body.get("data"), str) else body.get("data")
        return inner if isinstance(inner, dict) and inner.get("Irn") else None
    except (ValueError, KeyError, TypeError):
        return None


def irn(gstin: str, day: date, kind: str, number: str) -> str:
    """An IRN is the SHA-256 of seller GSTIN + financial year + document type + number, so it cannot be invented."""
    first = day.year - (day.month < 4)
    return hashlib.sha256(f"{gstin}{first}-{(first + 1) % 100:02d}{kind}{number}".encode()).hexdigest()


def asked_amount(code: str) -> float | None:
    """The amount a payment QR asks for: a UPI link, a bill link, or a Bharat QR (tag 54)."""
    if found := re.search(r"[?&](?:am|amt|amount)=(\d+(?:\.\d+)?)", code, re.IGNORECASE):
        return float(found.group(1))
    if not code.startswith("000201"):
        return None
    at = 0
    while at + 4 <= len(code) and code[at:at + 4].isdigit():
        tag, size = code[at:at + 2], int(code[at + 2:at + 4])
        if tag == "54":
            return parse_amount(code[at + 4:at + 4 + size])
        at += 4 + size
    return None


# ── The bill against the file ────────────────────────────────────────────────

_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_WEEKDAY = re.compile(
    r"\b(mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?,?\s+((?:[a-z]{3,9}\.?\s+\d{1,2}(?:st|nd|rd|th)?|\d{1,2}(?:st|nd|rd|th)?\s+[a-z]{3,9}\.?),?\s+\d{4})\b", re.IGNORECASE)
_PHONEPE = re.compile(r"\bT(\d{2})(\d{2})(\d{2})\d{6}\d{4,}\b")


def wrong_weekday(text: str) -> str:
    """"Sun, March 16, 2026" when that day was a Monday. Changing a date and forgetting its weekday is easily done."""
    for day, written in _WEEKDAY.findall(text):
        when = parse_date(written)
        if when and _DAYS[when.weekday()] != day.lower()[:3]:
            return f"The bill says “{' '.join(f'{day.title()}, {written}'.split())}”, but that day was a {when:%A}."
    return ""


def _digits(value: str) -> str:
    return re.sub(r"[^0-9a-z]", "", value.lower())


def _has_amount(amount: float, text: str) -> bool:
    flat = re.sub(r"(?<=\d)[,\s](?=\d)", "", text)
    forms = {f"{amount:.2f}"} | ({str(int(amount))} if amount == int(amount) else set())
    return any(re.search(rf"(?<![\d.]){re.escape(f)}(?!\d)", flat) for f in forms)


def _against_e_invoice(row: dict[str, Any], paper: dict[str, Any], text: str) -> list[Signal]:
    """The bill against the government's QR. On a PDF its own text decides; on a photo a difference may be a misreading."""
    values, out = row["values"], []
    day = parse_date(str(paper.get("DocDt") or ""))
    if day and irn(str(paper.get("SellerGstin")), day, str(paper.get("DocTyp")), str(paper.get("DocNo"))) != str(paper.get("Irn")).lower():
        return [Signal("strong", "The e-invoice QR is not genuine: its IRN does not belong to the invoice number in it.", GENERATED, code="qr-fake")]
    # What differs, and whether the file's own text settles it. When the QR's value is printed on the bill as
    # well, the value in the sheet may only be misread or taken from another line: worth a look, not a proof.
    wrong: list[tuple[str, bool]] = []
    total, said = parse_amount(values.get("InvoiceTotal") or ""), parse_amount(str(paper.get("TotInvVal")))
    if total is not None and said is not None and abs(total - said) > ROUND_OFF:
        wrong.append((f"total {said:,.2f} (the bill says {total:,.2f})", bool(text) and _has_amount(total, text) and not _has_amount(said, text)))
    written = parse_date(values.get("InvoiceDate") or "")
    if day and written and day != written:
        wrong.append((f"date {day:%d-%b-%Y} (the bill says {written:%d-%b-%Y})", bool(text) and not _date_in(day, text)))
    for name, field_, key in (("invoice number", "InvoiceId", "DocNo"), ("seller GSTIN", "VendorGST", "SellerGstin"), ("buyer GSTIN", "CustomerGST", "BuyerGstin")):
        real, read = str(paper.get(key) or ""), values.get(field_) or ""
        if real and read and _digits(real) != _digits(read):
            printed = bool(text) and _digits(real) in _digits(text)
            if not (printed and field_ == "CustomerGST"):  # the ship-to address may have another one
                wrong.append((f"{name} {real} (the bill says {read})", bool(text) and not printed))
    if wrong:
        out.append(Signal("strong" if any(sure for _, sure in wrong) else "weak", "The government's e-invoice QR on this bill gives " + "; ".join(what for what, _ in wrong) + ".", EDITED, code="qr"))
    elif total is not None and values.get("InvoiceId"):
        out.append(Signal("good", "The bill matches the government's e-invoice QR: number, total, date and GST numbers.", code="qr"))
    if paper.get("DocTyp") in ("CRN", "DBN"):
        out.append(Signal("info", f"This is a {'credit' if paper['DocTyp'] == 'CRN' else 'debit'} note, not a bill to pay.", code="note"))
    return out


def _date_in(day: date, text: str) -> bool:
    flat = re.sub(r"\s+", " ", text)
    return any(form in flat for form in (f"{day:%d/%m/%Y}", f"{day:%d-%m-%Y}", f"{day:%d.%m.%Y}", f"{day:%d-%b-%Y}", f"{day.day}-{day:%b-%y}", f"{day:%d-%b-%y}", f"{day.day}/{day.month}/{day.year}", f"{day.day}-{day:%b-%Y}"))


def _figures(row: dict[str, Any], words: str) -> dict[str, float]:
    """What the total should be, by each other part of the bill that says so."""
    value = lambda f: parse_amount(row["values"].get(f) or "")
    base, tax, off = value("TaxableValue"), value("TotalTaxAmount") or 0.0, value("Discount") or 0.0
    out: dict[str, float] = {}
    if (said := words_amount(words)) is not None:
        out["the amount in words"] = said
    if base is not None and (tax or any(row["values"].get(f) for f in TAXES)):
        out["taxable value + tax"] = round(base + tax, 2)
    lines = [parse_amount(i["values"].get("UnitAmount") or "") for i in row.get("items") or [] if any(i["values"].values())]
    if lines and all(n is not None for n in lines):
        total = value("InvoiceTotal") or 0.0  # the amounts of the lines may have the discount taken off already
        out["the lines"] = min((round(sum(lines) + tax - o, 2) for o in (off, 0.0)), key=lambda n: abs(n - total))
    return out


def judge(row: dict[str, Any], evidence: Evidence, raw: dict[str, str], today: date | None = None) -> dict[str, Any]:
    """-> {"status", "reasons"}. `raw` holds what the model copied before it was cleaned: the date and the amount in words."""
    today = today or date.today()
    pages = set(row.get("pages") or [1])
    text = "\n".join(evidence.texts.get(p, "") for p in sorted(pages)).strip()
    text = text if len(re.sub(r"\s+", "", text)) >= 40 else ""  # the print header of a scan is not the bill's text
    values = row["values"]
    signals = [s for s in evidence.signals if not s.pages or pages & set(s.pages)]
    add = lambda strength, code, said, verdict=EDITED: signals.append(Signal(strength, said, verdict, code=code))
    total, written = parse_amount(values.get("InvoiceTotal") or ""), parse_date(values.get("InvoiceDate") or "")

    codes = [c for p in sorted(pages) for c in evidence.codes.get(p, [])]
    papers = [paper for c in codes if (paper := e_invoice(c))]
    mine = [p for p in papers if _digits(str(p.get("DocNo"))) == _digits(values.get("InvoiceId") or "")] or papers
    if mine:
        signals += _against_e_invoice(row, mine[0], text)
    elif total is not None:
        asked = [a for c in codes if (a := asked_amount(c))]
        if asked and all(abs(a - total) > ROUND_OFF for a in asked):
            add("weak", "pay-qr", f"The payment QR asks for {asked[0]:,.2f}, but the total is {total:,.2f}.")
        elif asked:
            add("info", "pay-qr", "The payment QR asks for the same amount.")

    if evidence.office and evidence.kind == "pdf" and text:  # with no text of its own the page is only a wrapper round a picture
        issuer = _APP_ISSUER.match(values.get("VendorName") or "") or _APP_PHRASE.search(text)
        if issuer:
            who = values.get("VendorName") or "an app"
            add("strong", "office", f"This is a receipt from {who}, but the file was typed in {evidence.office}. A real one comes from {who}'s own system.", GENERATED)
        else:
            add("weak", "office", f"The bill was made in {evidence.office}, where anyone can type or change one.")

    if said := wrong_weekday(text or raw.get("InvoiceDate") or ""):
        add("strong" if text else "weak", "weekday", said)
    for y, m, d in _PHONEPE.findall(text + " " + (values.get("InvoiceId") or "")):
        try:
            paid = date(2000 + int(y), int(m), int(d))
        except ValueError:
            continue
        if written and paid != written:
            add("strong" if text else "weak", "phonepe", f"The PhonePe transaction number was made on {paid:%d-%b-%Y}, but the date shown is {written:%d-%b-%Y}.")
        break

    if written and evidence.created and evidence.kind == "pdf":
        early, reworked = (written - evidence.created).days, ((evidence.modified or evidence.created) - evidence.created).days
        if early > 31:
            add("strong" if early > 90 and reworked > 31 else "weak", "older-file",
                f"The PDF was first made on {evidence.created:%d-%b-%Y}, long before the bill's date ({written:%d-%b-%Y})"
                + (f", and changed on {evidence.modified:%d-%b-%Y}: an older bill was reworked." if reworked > 31 else "."))
    if written and written > today + timedelta(days=1):
        add("weak", "future", f"The bill is dated {written:%d-%b-%Y}, which has not come yet.")

    if total is not None:
        figures = _figures(row, raw.get("TotalInWords") or "")
        spoken = figures.pop("the amount in words", None)
        if spoken is not None and abs(spoken - total) >= 1.0:
            backing = next((k for k, v in figures.items() if abs(v - spoken) < ROUND_OFF), "")
            printed = bool(text) and _has_amount(total, text)
            if backing:  # two separate parts of the bill agree with each other and not with the total
                add("strong" if printed else "weak", "total", f"The amount in words and {backing} both give {spoken:,.2f}, but the total is {total:,.2f}.")
            else:
                add("weak", "words", f"The amount in words is {spoken:,.2f}, but the total is {total:,.2f}.")
        elif spoken is None and len(figures) == 2:
            first, second = figures.values()
            if abs(first - second) < ROUND_OFF and total > first * 1.1 + ROUND_OFF:  # a delivery or service charge is usually less
                add("weak", "sums", f"The items and the tax come to {first:,.2f}, but the total is {total:,.2f}. Another charge may explain it.")

    for number in dict.fromkeys(re.findall(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][0-9A-Z]{3}\b", text)):
        if not gstin_valid(number):
            add("weak", "gstin", f"{number} is not a valid GST number: its check digit is wrong.")

    return settle(signals, evidence, bool(text))


def settle(signals: list[Signal], evidence: Evidence, has_text: bool) -> dict[str, Any]:
    strong, weak = [s for s in signals if s.strength == "strong"], [s for s in signals if s.strength == "weak"]
    good, info = [s for s in signals if s.strength == "good"], [s for s in signals if s.strength == "info"]
    if strong:
        status = GENERATED if any(s.verdict == GENERATED for s in strong) else EDITED
    elif any(s.code == "qr" for s in good):
        status = VERIFIED  # the tax portal's own record agrees: that settles the small doubts
    elif weak:
        status = CHECK
    else:
        status = VERIFIED if good else ORIGINAL
    reasons = list(dict.fromkeys(s.text for s in (*strong, *weak, *good, *info)))
    if status == ORIGINAL:
        reasons.insert(0, "No sign of a change was found." if has_text else
                       "No sign of a change was found. A photo or scan keeps little history, so compare it with the original if the amount matters.")
    return {"status": status, "reasons": reasons}


# ── The bills of one batch against each other ────────────────────────────────

def across(rows: list[dict[str, Any]]) -> None:
    """The same bill twice, and the same bill number with two different totals. Changes the rows' `authenticity`;
    can be run again when bills were added or removed."""
    seen: dict[tuple, dict[str, Any]] = {}
    for row in rows:
        verdict = row.setdefault("authenticity", {"status": "", "reasons": []})
        alone = verdict.setdefault("alone", {"status": verdict["status"], "reasons": list(verdict["reasons"])})
        if not verdict.get("by_hand"):
            verdict.update(status=alone["status"], reasons=list(alone["reasons"]))
    for row in rows:
        values = row["values"]
        number, vendor = _digits(values.get("InvoiceId") or ""), _digits(values.get("VendorGST") or "") or _digits(values.get("VendorName") or "")
        total = parse_amount(values.get("InvoiceTotal") or "")
        keys = [("file", row.get("sha256"), tuple(row.get("pages") or []), number, total)] if row.get("sha256") else []
        if len(number) >= 3 and vendor:
            keys.append(("bill", vendor, number))
        first = next((seen[k] for k in keys if k in seen), None)
        for key in keys:
            seen.setdefault(key, row)
        if first is None or first is row:
            continue
        days = [parse_date(r["values"].get("InvoiceDate") or "") for r in (first, row)]
        if all(days) and abs((days[0] - days[1]).days) > 300:
            continue  # bill numbers start again each year
        verdict, before = row["authenticity"], parse_amount(first["values"].get("InvoiceTotal") or "")
        name = first.get("file") or "another file"
        if verdict.get("by_hand"):
            continue
        if total is not None and before is not None and abs(total - before) > ROUND_OFF:
            for one, other, amount in ((row, name, before), (first, row.get("file") or "another file", total)):
                said = f"{other} has the same bill number from this seller with another total ({amount:,.2f}): one of the two was changed or misread."
                if one["authenticity"].get("by_hand"):
                    continue
                one["authenticity"]["reasons"].insert(0, said)
                if one["authenticity"]["status"] in (ORIGINAL, DUPLICATE):
                    one["authenticity"]["status"] = CHECK
        else:
            verdict["reasons"].insert(0, f"The same bill is already in {name}.")
            if verdict["status"] not in (EDITED, GENERATED):
                verdict["status"] = DUPLICATE
