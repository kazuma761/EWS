"""Bills of made-up companies, and the ways people change them."""
import base64
import io
import json
from datetime import date

import zxingcpp
from PIL import Image

from app.authenticity import irn
from app.engine.checks import gstin_check_digit

gstin = lambda first14: first14 + gstin_check_digit(first14)
SELLER, BUYER = gstin("29ABCDE1234F1Z"), gstin("29PQRSX6789K1Z")


def lines(number="INV-101", day="12-Sep-2026", items=(("Laptop stand", "8473", "2 Nos", "1000.00", "2000.00"), ("Mouse", "8471", "1 Nos", "500.00", "500.00")),
          total=None, words=None, tax=None, seller="Kaveri Office Supplies"):
    base = sum(float(i[4]) for i in items)
    tax = round(base * 0.09, 2) if tax is None else tax
    total = total or f"{base + 2 * tax:.2f}"
    return [f"Seller: {seller}", f"Seller GSTIN: {SELLER}", f"Invoice No: {number}", f"Date: {day}", "Buyer: Nilgiri Software Pvt Ltd",
            f"Buyer GSTIN: {BUYER}", *("* " + " | ".join(i) for i in items), f"Taxable: {base:.2f}", f"CGST: {tax:.2f}", f"SGST: {tax:.2f}",
            f"Total: {total}", *([f"In words: {words}"] if words else []), "Thank you for your business with us"]


def qr(number="INV-101", day=date(2026, 9, 12), total=2950.0, broken=False) -> Image.Image:
    head = base64.urlsafe_b64encode(b'{"alg":"RS256"}').decode().rstrip("=")
    data = {"SellerGstin": SELLER, "BuyerGstin": BUYER, "DocNo": number, "DocTyp": "INV", "DocDt": f"{day:%d/%m/%Y}", "TotInvVal": total,
            "Irn": "0" * 64 if broken else irn(SELLER, day, "INV", number)}
    body = base64.urlsafe_b64encode(json.dumps({"iss": "NIC", "data": json.dumps(data)}).encode()).decode().rstrip("=")
    code = zxingcpp.create_barcode(f"{head}.{body}.c2lnbmF0dXJl", zxingcpp.BarcodeFormat.QRCode)
    return Image.fromarray(zxingcpp.write_barcode_to_image(code, scale=3)).convert("L")


def _text(rows, top=800, left=50):
    esc = lambda s: s.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
    return "\n".join(f"BT /F1 11 Tf {left} {top - 18 * n} Td ({esc(row)}) Tj ET" for n, row in enumerate(rows))


def pdf(pages, picture=None, info="", extra="") -> bytes:
    """`pages` are lists of lines. `extra` is drawn last on the first page."""
    objects = ["<< /Type /Catalog /Pages 2 0 R >>", "", "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>", f"<< {info} >>"]
    streams = {}
    if picture:
        streams[len(objects)] = (picture.tobytes(), f"/Type /XObject /Subtype /Image /Width {picture.width} /Height {picture.height} /ColorSpace /DeviceGray /BitsPerComponent 8")
        objects.append("")
    kids = []
    for number, rows in enumerate(pages):
        content = _text(rows) + (("\nq 230 0 0 230 330 60 cm /Q1 Do Q" if picture else "") + "\n" + extra if not number else "")
        streams[len(objects)] = (content.encode("cp1252"), "")
        objects.append("")
        shown = "/XObject << /Q1 5 0 R >>" if picture else ""
        kids.append(f"{len(objects) + 1} 0 R")
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 3 0 R >> {shown} >> /Contents {len(objects)} 0 R >>")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out, at = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects):
        at.append(len(out))
        out += f"{number + 1} 0 obj\n".encode()
        if number in streams:
            data, head = streams[number]
            out += f"<< {head} /Length {len(data)} >>\nstream\n".encode() + data + b"\nendstream"
        else:
            out += body.encode("cp1252")
        out += b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode() + b"".join(f"{a:010d} 00000 n \n".encode() for a in at)
    out += f"trailer << /Size {len(objects) + 1} /Root 1 0 R /Info 4 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def saved_again(original: bytes, old: str, new: str) -> bytes:
    """The way editors save a change: the new page is added at the end, the old one stays inside the file."""
    number = original[:original.index(old.encode())].rindex(b" 0 obj")
    head = original.rfind(b"\n", 0, number) + 1
    name = int(original[head:number])
    body = original[original.index(b"stream\n", number) + 7:original.index(b"\nendstream", number)].replace(old.encode(), new.encode())
    out = bytearray(original)
    at = len(out)
    out += f"{name} 0 obj\n<< /Length {len(body)} >>\nstream\n".encode() + body + b"\nendstream\nendobj\n"
    xref, first = len(out), original[:-7].rindex(b"startxref\n") + 10
    before = int(original[first:].split(b"\n")[0])
    out += f"xref\n{name} 1\n{at:010d} 00000 n \ntrailer << /Size 20 /Root 1 0 R /Info 4 0 R /Prev {before} >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def picture(software="", size=(900, 1200), kind="JPEG", **info) -> bytes:
    image = Image.effect_noise(size, 60).convert("RGB")
    out, exif = io.BytesIO(), Image.Exif()
    if software:
        exif[0x0131] = software
    extra = {}
    if info:
        from PIL.PngImagePlugin import PngInfo
        extra["pnginfo"] = PngInfo()
        for key, value in info.items():
            extra["pnginfo"].add_text(key, value)
    image.save(out, kind, **({"exif": exif} if software else {}), **extra)
    return out.getvalue()
