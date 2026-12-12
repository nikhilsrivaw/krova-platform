"""
Message-only calls: a call campaign that says one fixed message and hangs up - no conversation, no AI.

A coaching centre ringing parents "Aapka bachcha Rahul aaj coaching nahi aaya", a gym's "your membership ends on
Friday", a clinic's "your report is ready": the business writes the message once on the campaign, and each call speaks
it (in KROVA's own voice, so Hindi sounds like Hindi) and ends. Nothing the person says is answered.

The message, whether to say it twice, and any per-number names live in CallCampaign.extra, so no migration:
    extra = {"message": "Namaste, aapka bachcha {name} aaj coaching nahi aaya.", "repeat": true,
             "names": {"+919876543210": "Rahul"}}

Names come from the pasted list: each line may carry a name before or after the number ("Rahul 98765 43210" or
"9876543210, Rahul"). A line with no name leaves {name} out - never the customer's own name on file, which for a parent's
number is the parent, not the child the message is about.
"""

import re

from shared.identity.normalise import InvalidIdentifier, normalise_phone

MESSAGE_KEY = "message"
REPEAT_KEY = "repeat"
NAMES_KEY = "names"
MAX_MESSAGE_CHARS = 400
NAME_TOKENS = ("{name}", "{naam}")
# A phone number inside a pasted line: digits with optional +, spaces or dashes, at least 10 digits in all.
_NUMBER = re.compile(r"\+?\d[\d\s\-]{8,}\d")


def split_entry(raw: str) -> tuple[str, str]:
    """("98765 43210", "Rahul") from "Rahul, 98765 43210". No number found: the whole line is returned as the number."""
    text = str(raw or "").strip()
    match = _NUMBER.search(text)
    if match is None:
        return text, ""
    name = (text[: match.start()] + " " + text[match.end():]).strip(" ,;:-\t|")
    return match.group(0).strip(), " ".join(name.split())


def split_numbers(entries: list) -> tuple[list[str], dict[str, str]]:
    """The bare numbers for the audience, and {normalised number: name} for the lines that carried a name."""
    numbers: list[str] = []
    names: dict[str, str] = {}
    for raw in entries or []:
        number, name = split_entry(raw)
        if not number:
            continue
        numbers.append(number)
        if name:
            try:
                names[normalise_phone(number)] = name[:60]
            except InvalidIdentifier:
                pass  # the audience reports the bad number itself
    return numbers, names


def is_message_only(extra: dict | None) -> bool:
    return bool(str((extra or {}).get(MESSAGE_KEY) or "").strip())


VALUES_KEY = "values"  # {normalised phone: {field_key(header): value}} - every column of an uploaded list
_TOKEN = re.compile(r"\{([^{}]{1,60})\}")


def values_for(rows: dict | None) -> dict[str, dict[str, str]]:
    """{raw number: {header: value}} from the page -> {normalised phone: {field key: value}} kept on the campaign."""
    from shared.campaigns.contact_file import field_key

    out: dict[str, dict[str, str]] = {}
    for raw, fields in list(dict(rows or {}).items())[:500]:
        try:
            phone = normalise_phone(str(raw))
        except InvalidIdentifier:
            continue
        out[phone] = {
            field_key(str(k)): " ".join(str(v or "").split())[:200]
            for k, v in list(dict(fields or {}).items())[:30] if field_key(str(k))
        }
    return out


def fill_tokens(text: str, extra: dict | None, phone: str | None) -> str:
    """
    `text` with every {token} filled for this number: {name} from the name written beside it, any other {Header}
    from that column of the uploaded list ({Batch}, {Teacher}, {Expiry date}...). A token with nothing for this
    number is left out, never read out as "{Batch}".
    """
    from shared.campaigns.contact_file import field_key

    extra = extra or {}
    try:
        key = normalise_phone(phone) if phone else ""
    except InvalidIdentifier:
        key = ""
    name = str((extra.get(NAMES_KEY) or {}).get(key) or "")
    values = (extra.get(VALUES_KEY) or {}).get(key) or {}

    def one(match: re.Match) -> str:
        wanted = field_key(match.group(1))
        if wanted in ("name", "naam"):
            return name
        return str(values.get(wanted, ""))

    text = _TOKEN.sub(one, text)
    return " ".join(text.split()).replace(" ,", ",").replace(" .", ".").replace(" ?", "?")


def fill_name(text: str, extra: dict | None, phone: str | None) -> str:
    return fill_tokens(text, extra, phone)


def line_for(extra: dict | None, phone: str | None) -> str | None:
    """What this call says, or None when the campaign is not message-only."""
    extra = extra or {}
    message = " ".join(str(extra.get(MESSAGE_KEY) or "").split())
    if not message:
        return None
    message = fill_tokens(message, extra, phone)
    return f"{message} ... {message}" if extra.get(REPEAT_KEY) else message
