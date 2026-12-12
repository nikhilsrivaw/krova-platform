"""
Reading a contact list someone uploads - CSV, Excel (.xlsx) or text pasted from a sheet - for any campaign.

Generic on purpose: a coaching centre's "Student name, Parent phone, Batch", a gym's "Member, Mobile, Plan, Expiry", a
clinic's "Patient, Contact, Test" all work the same way. Exactly one thing must be found - which column holds the
phone number; every other column is kept as a field, by its own header, so a message or a question can say any of
them as {Header} (shared/channels/voice/announce.py fill_tokens) and a WhatsApp template's {{1}} can take any of them.

What real sheets do, and what this does about each:
  - No header row, just data -> columns are named "Column 1", "Column 2"... and the phone column is found by its values.
  - Two phone-like columns (student's and parent's) -> every one is offered; a header saying parent/guardian/father/
    mother/whatsapp is preferred, else the first. The page lets the owner pick another.
  - Excel turned a number into 9.87654E+09 or 9876543210.0 -> .0 is dropped; a number Excel cut short cannot be
    recovered and is skipped with that reason, never guessed.
  - +91, 0 or 91 in front, spaces, dashes -> one number (shared.identity.normalise).
  - The same phone on two lines (two children, one parent) -> one person; each field keeps every distinct value,
    joined with ", " ("Rahul, Riya") so neither child is lost.
  - Blank lines, header repeated mid-file -> skipped silently; a line with no usable number -> skipped with its line
    number and why.
"""

import csv
import io
import re
from dataclasses import dataclass, field

from shared.identity.normalise import InvalidIdentifier, normalise_phone

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_ROWS = 200  # what one campaign's typed list takes (shared/campaigns/audience.py MAX_MANUAL_NUMBERS)
MAX_COLUMNS = 30

_PHONE_HEADER = re.compile(r"phone|mobile|contact|whats\s*app|number|\bno\b|cell|फ़ोन|फोन|मोबाइल", re.I)
_PREFERRED_PHONE = re.compile(r"parent|guardian|father|mother|whats\s*app|abhibhavak|अभिभावक|पिता|माता", re.I)
_NAME_HEADER = re.compile(r"name|naam|नाम", re.I)
_SCI = re.compile(r"^\d(\.\d+)?e\+?\d+$", re.I)


@dataclass
class ContactRow:
    phone: str  # normalised, e.g. "919876543210"
    values: dict[str, str] = field(default_factory=dict)  # header -> value, every column but the phone one


@dataclass
class ContactFile:
    columns: list[str]  # every header, in file order
    phone_column: str
    phone_columns: list[str]  # every column that could be the phone, best first
    name_column: str | None  # the column most likely to be said as {name}
    rows: list[ContactRow]
    skipped: list[dict]  # {"line", "reason"}
    total_lines: int


def field_key(header: str) -> str:
    """How a header is matched to a {token}: case, spaces and punctuation ignored - {Child Name} = {child_name}."""
    return re.sub(r"[^0-9a-zऀ-ॿ]", "", (header or "").lower())


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if hasattr(value, "strftime"):
        return value.strftime("%d %b %Y")
    text = " ".join(str(value).split())
    if re.fullmatch(r"\d{8,15}\.0+", text):  # 9876543210.0 from a sheet
        text = text.split(".")[0]
    return text


def _decode(content: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            text = content.decode(encoding)
        except UnicodeDecodeError:
            continue
        if encoding == "utf-16" and not content.startswith((b"\xff\xfe", b"\xfe\xff")):
            continue
        return text
    raise ValueError("Could not read this file as text. Save it as CSV (UTF-8) or Excel .xlsx.")


def _split_text(text: str) -> list[list[str]]:
    lines = [line for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n") if line.strip()]
    if not lines:
        return []
    sample = "\n".join(lines[:10])
    delimiter = "\t" if "\t" in sample else max((",", ";", "|"), key=sample.count)
    return [[_cell(c) for c in row] for row in csv.reader(lines, delimiter=delimiter)]


def _read_table(filename: str, content: bytes) -> list[list[str]]:
    name = (filename or "").lower()
    if len(content) > MAX_FILE_BYTES:
        raise ValueError("The file is over 2 MB. Split it into smaller files.")
    if name.endswith(".xls"):
        raise ValueError("Old Excel files (.xls) can't be read. Open it and save it as .xlsx or CSV.")
    if name.endswith(".xlsx") or content[:2] == b"PK":
        import openpyxl

        try:
            workbook = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        except Exception as exc:
            raise ValueError("This is not a readable Excel file. Save it again as .xlsx.") from exc
        table = [[_cell(v) for v in row] for row in workbook.worksheets[0].iter_rows(values_only=True)]
        workbook.close()
        return [row for row in table if any(row)]
    return _split_text(_decode(content))


def _phone_like(value: str) -> bool:
    digits = re.sub(r"\D", "", value or "")
    return 10 <= len(digits) <= 13 and not _SCI.match(value or "")


def parse_text(text: str, phone_column: str | None = None) -> ContactFile:
    return _parse(_split_text(text or ""), phone_column)


def parse_file(filename: str, content: bytes, phone_column: str | None = None) -> ContactFile:
    """`phone_column` is the owner's own pick when the guess was wrong (the page offers every candidate)."""
    return _parse(_read_table(filename, content), phone_column)


def _parse(table: list[list[str]], phone_column: str | None = None) -> ContactFile:
    if not table:
        raise ValueError("The file is empty.")
    width = min(max(len(r) for r in table), MAX_COLUMNS)
    table = [(r + [""] * width)[:width] for r in table]

    first = table[0]
    has_header = not any(_phone_like(c) for c in first) and any(c and not c.replace(" ", "").isdigit() for c in first)
    if has_header:
        columns = [c or f"Column {i + 1}" for i, c in enumerate(first)]
        data, first_line = table[1:], 2
    else:
        columns = [f"Column {i + 1}" for i in range(width)]
        data, first_line = table, 1
    # Two columns with the same header stay apart.
    seen: dict[str, int] = {}
    for i, c in enumerate(columns):
        seen[c] = seen.get(c, 0) + 1
        if seen[c] > 1:
            columns[i] = f"{c} ({seen[c]})"

    def phone_share(i: int) -> float:
        filled = [r[i] for r in data if r[i]]
        return sum(_phone_like(v) for v in filled) / len(filled) if filled else 0.0

    candidates = [i for i in range(width) if phone_share(i) >= 0.5]
    if not candidates:
        candidates = [i for i in range(width) if _PHONE_HEADER.search(columns[i])]
    if not candidates:
        raise ValueError(
            "No phone number column found. Put the phone numbers in one column (10 digits, with or without +91)."
        )
    candidates.sort(key=lambda i: (
        not _PREFERRED_PHONE.search(columns[i]), not _PHONE_HEADER.search(columns[i]), -phone_share(i), i,
    ))
    phone_i = candidates[0]
    if phone_column in columns:
        phone_i = columns.index(phone_column)
        if phone_i not in candidates:
            candidates.insert(0, phone_i)
    return _build(columns, data, first_line, phone_i, [columns[i] for i in candidates])


def _build(columns: list[str], data: list[list[str]], first_line: int, phone_i: int, phone_columns: list[str]) -> ContactFile:
    others = [i for i in range(len(columns)) if i != phone_i]
    name_i = next((i for i in others if _NAME_HEADER.search(columns[i])), None)
    if name_i is None:  # no "name" header: the first column that is mostly words
        name_i = next(
            (i for i in others if sum(bool(re.search(r"[A-Za-zऀ-ॿ]{2}", r[i])) for r in data) > len(data) / 2),
            None,
        )

    by_phone: dict[str, ContactRow] = {}
    skipped: list[dict] = []
    header_again = [c.lower() for c in columns]
    for offset, row in enumerate(data):
        line = first_line + offset
        if not any(row) or [c.lower() for c in row] == header_again:
            continue
        raw = row[phone_i]
        if _SCI.match(raw):
            skipped.append({"line": line, "reason": f"Excel shortened the number to {raw} - format that column as Text and save again"})
            continue
        try:
            phone = normalise_phone(raw)
        except InvalidIdentifier:
            skipped.append({"line": line, "reason": f"Not a phone number: {raw or '(empty)'}"})
            continue
        values = {columns[i]: row[i] for i in others if row[i]}
        if phone in by_phone:
            merged = by_phone[phone].values
            for k, v in values.items():
                parts = [p for p in merged.get(k, "").split(", ") if p]
                if v not in parts:
                    merged[k] = ", ".join([*parts, v])
            continue
        if len(by_phone) >= MAX_ROWS:
            skipped.append({"line": line, "reason": f"Over {MAX_ROWS} people - split the file and run it in parts"})
            continue
        by_phone[phone] = ContactRow(phone=phone, values=values)

    return ContactFile(
        columns=columns, phone_column=columns[phone_i], phone_columns=phone_columns,
        name_column=columns[name_i] if name_i is not None else None,
        rows=list(by_phone.values()), skipped=skipped, total_lines=len(data),
    )


SAMPLE_CSV = (
    "Student name,Parent phone,Batch,Teacher\n"
    "Rahul Sharma,9876543210,BCA 1st year,Mehta sir\n"
    "Priya Singh,+91 91234 56789,BBA 2nd year,Gupta madam\n"
)
