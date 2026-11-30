"""
Messages that need no reply at all, caught before any AI call.

A chat ends with "thanks", "dhanyavad" or a 👍 again and again. Each one used to cost a full reply call (the business
prompt plus the conversation, ~Rs 0.25-0.35) to produce "You're welcome!", or nothing. Here they are recognised by a
fixed list and left unanswered, which is what a person at the desk would do too.

Kept deliberately narrow, because a missed reply costs more than a wasted call:
  - only thanks and a few thumbs-up style emoji, whole message, nothing else in it;
  - never "ok", "haan", "yes" or "ji": those can be the answer to a question ("shall I book it?"), so they are replied to;
  - never a message carrying an image, file or voice note (it may be a payment screenshot);
  - never "?" or anything with a question in it.
"""

import re

_THANKS = {
    "thanks", "thank you", "thankyou", "thanku", "thank u", "thnx", "thx", "ty", "tysm", "thanks a lot",
    "thank you so much", "thanks so much", "many thanks", "ok thanks", "ok thank you", "okay thanks",
    "okay thank you", "ok thanku", "ok ty", "thanks sir", "thank you sir", "thanks maam", "thank you maam",
    "thanks madam", "thank you madam", "thanks ji", "thank you ji",
    "dhanyavad", "dhanyawad", "dhanyavaad", "dhanyawaad", "shukriya", "shukria", "bahut shukriya", "bahut dhanyavad",
    "धन्यवाद", "शुक्रिया", "बहुत धन्यवाद", "बहुत शुक्रिया", "थैंक यू", "थैंक्स",
}
# Thumbs up, folded hands, ok hand, smiles, hearts, check mark - with skin tones and the emoji variation marks.
_ACK_EMOJI = re.compile(r"^[\s\U0001F44D\U0001F64F\U0001F44C\U0001F642\U0001F60A❤♥\U0001F49A\U0001F499✅✔"
                        r"\U0001F3FB-\U0001F3FF️‍]+$")
_TRAILING = re.compile(r"[\s.!,\U0001F44D\U0001F64F\U0001F44C\U0001F642\U0001F60A❤️\U0001F3FB-\U0001F3FF]+$")


def needs_no_reply(text: str | None, media: dict | None = None) -> bool:
    """True only for a plain thanks or thumbs-up with nothing else in the message."""
    if media:
        return False
    raw = (text or "").strip()
    if not raw or "?" in raw:
        return False
    if _ACK_EMOJI.match(raw):
        return True
    words = " ".join(_TRAILING.sub("", raw.lower()).replace("'", "").split())
    return words in _THANKS
