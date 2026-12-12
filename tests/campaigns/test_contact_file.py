"""Any contact list - a coaching centre's, a gym's, a clinic's - is read the same way: find the phone, keep the rest."""

import io
import os

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("JWT_SECRET", "test-secret")

import openpyxl  # noqa: E402
import pytest  # noqa: E402

from shared.campaigns import contact_file as cf  # noqa: E402
from shared.channels.voice import announce  # noqa: E402

COACHING = (
    "Student name,Parent phone,Student phone,Batch\n"
    "Rahul,9876543210,9000000001,BCA\n"
    "Riya,+91 98765 43210,9000000002,BBA\n"
    ",,,\n"
    "Aman,9.87654E+09,9000000003,BCA\n"
    "Zoya,abc,9000000004,MCA\n"
)


def test_the_parent_phone_is_chosen_and_every_other_column_kept():
    parsed = cf.parse_file("list.csv", COACHING.encode())
    assert parsed.phone_column == "Parent phone"
    assert parsed.phone_columns == ["Parent phone", "Student phone"]
    assert parsed.name_column == "Student name"
    assert parsed.columns == ["Student name", "Parent phone", "Student phone", "Batch"]


def test_one_parent_two_children_is_one_person_with_both_names():
    parsed = cf.parse_file("list.csv", COACHING.encode())
    assert len(parsed.rows) == 1
    assert parsed.rows[0].phone == "919876543210"
    assert parsed.rows[0].values["Student name"] == "Rahul, Riya"


def test_a_number_excel_shortened_or_not_a_number_is_skipped_with_why():
    parsed = cf.parse_file("list.csv", COACHING.encode())
    reasons = {s["line"]: s["reason"] for s in parsed.skipped}
    assert "Excel shortened" in reasons[5] and "Not a phone number" in reasons[6]


def test_the_owner_can_pick_another_phone_column():
    parsed = cf.parse_file("list.csv", COACHING.encode(), phone_column="Student phone")
    assert parsed.phone_column == "Student phone"
    assert {r.phone for r in parsed.rows} == {"919000000001", "919000000002", "919000000003", "919000000004"}


def test_a_list_with_no_header_row():
    parsed = cf.parse_text("Rahul\t9876543210\tBCA\nPriya\t9123456789\tBBA")
    assert parsed.phone_column == "Column 2" and parsed.name_column == "Column 1"
    assert parsed.rows[1].values == {"Column 1": "Priya", "Column 3": "BBA"}


def test_any_business_list_works():
    gym = cf.parse_text("Member;Mobile;Plan;Expiry\nRavi;98765-43210;Gold;31 Dec")
    assert gym.phone_column == "Mobile" and gym.rows[0].values == {"Member": "Ravi", "Plan": "Gold", "Expiry": "31 Dec"}


def test_an_excel_file_with_numbers_stored_as_numbers():
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["Patient", "Contact", "Test"])
    sheet.append(["Sunita", 9876543210, "Blood sugar"])
    buf = io.BytesIO()
    book.save(buf)
    parsed = cf.parse_file("list.xlsx", buf.getvalue())
    assert parsed.rows[0].phone == "919876543210" and parsed.rows[0].values["Test"] == "Blood sugar"


def test_no_phone_column_is_a_clear_error():
    with pytest.raises(ValueError, match="No phone number column"):
        cf.parse_text("Name,Batch\nRahul,BCA")


def test_any_column_fills_its_token_in_a_message_or_question():
    extra = {
        announce.NAMES_KEY: {"919876543210": "Rahul"},
        announce.VALUES_KEY: announce.values_for({"9876543210": {"Batch": "BCA", "Teacher name": "Mehta sir"}}),
    }
    text = "{name} ki {Batch} class {teacher_name} ke saath kaisi hai? {Fees}"
    assert announce.fill_tokens(text, extra, "+91 98765 43210") == "Rahul ki BCA class Mehta sir ke saath kaisi hai?"
    assert announce.line_for({**extra, announce.MESSAGE_KEY: "{name} ({Batch}) aaj nahi aaya."}, "9876543210") == (
        "Rahul (BCA) aaj nahi aaya."
    )
