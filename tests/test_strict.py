"""Stricter reading of photos: what nothing confirms is marked, our own company as seller is marked, Indian digits."""
import make
from app.engine.checks import clean, merge
from app.pipeline import InvoicePipeline
from app.settings import Settings

FORMAT = "%d-%b-%Y"


def bill(**fields):
    raw = {"kind": "invoice", "VendorName": "Sri Ganesh Traders", "InvoiceId": "77", "InvoiceDate": "12-09-2026",
           "CustomerName": "Nilgiri Software Pvt Ltd", "InvoiceTotal": "1,180.00", "unsure": [],
           "Items": [{"Description": "Printer paper", "Qty": "2", "UnitPrice": "500.00", "Amount": "1000.00", "HSNSAC": "", "Discount": ""}]}
    return {**raw, **fields}


def row_of(raw, text=""):
    return merge([{"pages": [1], **clean(raw, text, FORMAT)}])[0]


def test_a_figure_read_only_from_a_picture_is_marked():
    row = row_of(bill())  # 1000 of lines against 1180: nothing confirms the total
    assert row["levels"]["InvoiceTotal"] == "check" and "picture" in row["notes"]["InvoiceTotal"]
    assert "picture" not in row  # the flag never reaches the sheet or the API


def test_a_picture_figure_confirmed_by_a_sum_or_words_is_not_marked():
    by_sum = row_of(bill(TaxableValue="1000.00", CGSTAmount="90.00", SGSTAmount="90.00"))
    assert {by_sum["levels"][f] for f in ("InvoiceTotal", "TaxableValue", "CGSTAmount", "SGSTAmount")} == {"ok"}
    by_words = row_of(bill(TotalInWords="Rupees One Thousand One Hundred Eighty Only"))
    assert by_words["levels"]["InvoiceTotal"] == "ok"


def test_the_same_figure_with_the_files_own_text_is_left_as_before():
    text = "Sri Ganesh Traders Invoice 77 12-09-2026 Printer paper 2 500.00 1000.00 Total 1,180.00"
    assert row_of(bill(), text)["levels"]["InvoiceTotal"] == "ok"


def test_picture_lines_that_do_not_add_up_are_each_marked():
    two = [{"Description": d, "Qty": "", "UnitPrice": "", "Amount": a, "HSNSAC": "", "Discount": ""} for d, a in (("Paper", "400.00"), ("Ink", "300.00"))]
    on_photo = row_of(bill(Items=two))
    assert [i["levels"]["UnitAmount"] for i in on_photo["items"]] == ["check", "check"]
    text = "Paper 400.00 Ink 300.00 Total 1,180.00"
    assert [i["levels"]["UnitAmount"] for i in row_of(bill(Items=two), text)["items"]] == ["ok", "ok"]  # a PDF: as before


def test_a_picture_field_left_empty_as_unreadable_is_marked():
    row = row_of(bill(InvoiceId="", unsure=["InvoiceId"]))
    assert row["values"]["InvoiceId"] == "" and row["levels"]["InvoiceId"] == "check"
    assert "left it empty" in row["notes"]["InvoiceId"]


def test_indian_digits_become_0_to_9():
    row = row_of(bill(InvoiceDate="೧೨-೦೯-೨೦೨೬", InvoiceTotal="₹ १,१८०.००", InvoiceId="ಬಿಲ್ ೭೭"))
    assert row["values"]["InvoiceDate"] == "12-Sep-2026" and row["values"]["InvoiceTotal"] == "1180.00"
    assert row["values"]["InvoiceId"] == "ಬಿಲ್ 77"


def test_our_own_company_as_seller_is_marked():
    pipeline = InvoicePipeline(None, Settings(company_name="Nilgiri Software Pvt Ltd", gstins=[make.BUYER]))
    swapped = row_of(bill(VendorName="Nilgiri Software Pvt Ltd", VendorGST=make.BUYER, CustomerName="Sri Ganesh Traders"))
    pipeline._own_company(swapped)
    assert {swapped["levels"][f] for f in ("VendorName", "VendorGST", "CustomerName")} == {"check"}
    assert "swapped" in swapped["notes"]["VendorGST"]
    by_name = row_of(bill(VendorName="NILGIRI SOFTWARE PVT. LTD", CustomerName="Sri Ganesh Traders"))
    pipeline._own_company(by_name)
    assert by_name["levels"]["VendorName"] == "check"
    right = row_of(bill(VendorGST=make.SELLER, CustomerGST=make.BUYER))
    pipeline._own_company(right)
    assert right["levels"]["VendorGST"] == "ok" and "swapped" not in right["notes"].get("VendorName", "")
