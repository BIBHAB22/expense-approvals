"""Receipt scanning: finding the total in receipt text, and who may attach and see the photo or PDF."""

from contextlib import closing
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
from app import create_app, create_user  # noqa: E402
from db import connect  # noqa: E402
from assistant import parse_receipt  # noqa: E402

CAFE = """CAFE COFFEE DAY
Linking Road, Bandra
GSTIN: 27AAACC1234F1Z5
Date: 29/12/2026 Time: 13:42
Cappuccino        2  380.00
Veg Sandwich      1  210.00
Sub Total            590.00
CGST 2.5%             14.75
SGST 2.5%             14.75
Grand Total          619.50"""

PHARMACY = """SHREE KRISHNA MEDICALS
Ph: 9876543210
Paracetamol 45.00
Total Items: 2
NET AMOUNT
165.50"""

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 100   # starts like a real JPEG


def test_reads_total_and_shop_from_receipt_text():
    assert parse_receipt(CAFE) == {"amount": "619.5", "description": "Cafe Coffee Day", "message": None, "note": None}
    assert parse_receipt(PHARMACY)["amount"] == "165.5"           # total on the next line; "Total Items" skipped
    assert parse_receipt("Uber\nTotal ₹ 783")["amount"] == "783"
    assert parse_receipt("Sold By / Seller\nName : Geddit Convenience\nTotal 684.00")["description"] == "Geddit Convenience"
    assert parse_receipt("HOTEL SUNRISE\nGrand Total 3,528.00")["description"] == "Hotel Sunrise"   # "tel" in HOTEL
    assert parse_receipt("Shop\nTea 25.00\nCake 40.00")["message"]  # no total line: guessed, and says so
    assert parse_receipt("blurry")["amount"] is None


def test_reads_a_phone_screenshot_of_an_invoice():
    # What the reader got from a real Blinkit invoice screenshot: the table's Total row is
    # unreadable, the browser bar is on top, and "Tax Invoice" runs into the seller's name.
    ocr = """3:48PMO Mm BB alll all 7 L87
KIt-Invoicing service.s3.ap cos
Sold By / Seller ETPTCN
y EisE
BLINK COMMERCE PRIVATE LIMITED 3h fea,
Plot No. 60/8 (Part) in Survey No. 113/1 & 2 of Gachibowl village
CGsT SGST Addition | Total
| 00 vem 0 Jefaos] Jas] [asa] [ame
Amount in Words: Rupees Three Hundred Thirty Two Only
4 MRP displayed on the platform 5 as printed on the product package Actual MRP and amount payable may be a function of offers
5 Delivery & other charges are ancillary to the principal supply of items"""
    assert parse_receipt(ocr) == {"amount": "332", "description": "Blink Commerce", "message": None, "note": None}


def test_includes_handling_fees():
    # Zepto: "Invoice Value" already includes the handling fee, so it beats "Item Total".
    zepto = """Seller Name: Geddit Convenience Private Limited
Item Total                          684.01
Handling Fee (Inclusive of Taxes)    13.00
Invoice Value                       697.01
Annexure  Handling Fee
Total     11.22    0.89    0.89    0.00"""
    assert parse_receipt(zepto) == {"amount": "697.01", "description": "Geddit Convenience", "message": None, "note": None}
    # Blinkit: the handling charge is only in the annexure, so it is added, and the note says so.
    blinkit = """Sold By / Seller
BLINK COMMERCE PRIVATE LIMITED
Amount in Words: Rupees Three Hundred Thirty Two Only
Annexure
1 Handling charge 40.00 0.00 2.186 0.437 0.437 0.000
2 Handling charge 18.00 0.00 8.424 0.758 0.758 0.000
Total 10.610 1.195 1.195 0.000"""
    r = parse_receipt(blinkit)
    assert r["amount"] == "345" and "13.00" in r["note"]


@pytest.fixture
def clients(db_target):
    db = db_target
    app = create_app(db)
    people = {"alice": "staff", "bob": "staff", "maria": "manager", "ada": "admin"}
    with closing(connect(db)) as conn:
        for name, role in people.items():
            create_user(conn, name.title(), f"{name}@example.com", role, f"test-password-{name}")
    out = {}
    for name in people:
        c = TestClient(app)
        c.post("/api/login", json={"email": f"{name}@example.com", "password": f"test-password-{name}"})
        out[name] = c
    return out


def test_receipt_photo_permissions(clients):
    alice, bob, maria, ada = clients["alice"], clients["bob"], clients["maria"], clients["ada"]
    expense = alice.post("/api/expenses", json={"amount": "619.50", "description": "Cafe"}).json()
    url = f"/api/expenses/{expense['id']}/receipt"
    put = lambda c, data=JPEG: c.put(url, content=data, headers={"Content-Type": "image/jpeg"})

    assert expense["has_receipt"] is False
    assert put(bob).status_code == 403                          # not your expense
    assert put(alice, b"<html>not a photo</html>").status_code == 415
    assert put(alice, JPEG + b"\x00" * (5 * 1024 * 1024)).status_code == 413
    assert put(alice).status_code == 204
    assert alice.get("/api/expenses").json()[0]["has_receipt"] is True

    r = maria.get(url)                                          # the manager sees it
    assert r.status_code == 200 and r.content == JPEG and r.headers["content-type"] == "image/jpeg"
    assert alice.get(url).status_code == 200                    # and so does the submitter
    assert bob.get(url).status_code == 404                      # other staff do not
    assert ada.get(url).status_code == 403                      # nor the admin

    pdf = b"%PDF-1.7\n" + b"0" * 100                           # a PDF bill replaces the photo
    assert alice.put(url, content=pdf, headers={"Content-Type": "application/pdf"}).status_code == 204
    r = maria.get(url)
    assert r.content == pdf and r.headers["content-type"] == "application/pdf"

    maria.post(f"/api/expenses/{expense['id']}/approve")
    assert put(alice).status_code == 409                        # no swapping the receipt after a decision
