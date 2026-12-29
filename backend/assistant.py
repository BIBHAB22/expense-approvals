"""Turns a spoken sentence into an expense draft, with no AI service.

"I spent 450 rupees on a taxi to the airport" -> amount "450", description "Taxi to the airport".

It only fills the form: the person checks it and clicks Submit, and the server's
usual checks (at least ₹1, at most ₹1,00,000) still apply to whatever they submit.
"""

import re
from decimal import Decimal, InvalidOperation

# ----- number words ("four hundred and fifty" -> "450") -----

_ONES = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen "
    "fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_TENS = {w: 10 * i for i, w in enumerate(
    "twenty thirty forty fifty sixty seventy eighty ninety".split(), start=2)}
_SCALES = {"thousand": 1000, "lakh": 100000, "lakhs": 100000}
_WORD = "|".join(sorted([*_ONES, *_TENS, "hundred", *_SCALES], key=len, reverse=True))
_FIRST = "|".join(sorted([*_ONES, *_TENS], key=len, reverse=True))
_WORD_RUN = re.compile(  # starts with a digit word, so "1 lakh" stays for the amount pattern
    rf"\b(?:{_FIRST})(?:[\s-]+(?:and[\s-]+)?(?:{_WORD}))*\b", re.IGNORECASE)


def _words_to_number(run: str) -> str:
    total = current = 0
    prev = None
    for w in re.split(r"[\s-]+", run.lower()):
        if w == "and":
            continue
        if w in _ONES:
            current += _ONES[w]
        elif w in _TENS and prev in _ONES and 1 <= current <= 19:
            current = current * 100 + _TENS[w]   # "four fifty" is 450, "twelve fifty" is 1250
        elif w in _TENS:
            current += _TENS[w]
        elif w == "hundred":
            current = (current or 1) * 100
        else:
            total += (current or 1) * _SCALES[w]
            current = 0
        prev = w
    return str(total + current)


# Speech recognition writes "four fifty" as "4 50" or "4:50": join them into 450.
_SPLIT_AMOUNT = re.compile(r"(?<![\d.,:])([1-9]\d?)(?:\s|:)(\d{2})(?![\d.,:])")
# It also writes "for" as "4": "783 4 taxi" -> "783 for taxi".
_FOUR_AS_FOR = re.compile(r"(?<=\d)\s+4\s+(?=[^\W\d])")

# ----- amounts -----

_CURRENCY = r"(?:₹|rs\.?|inr|rupees?|bucks)"
_AMOUNT = re.compile(
    rf"(?P<before>{_CURRENCY}\s*)?"
    r"(?P<num>\d[\d,]*(?:\.\d+)?)"
    r"(?:\s*(?P<scale>k|hundred|thousand|lakhs?)\b)?"
    rf"(?P<after>\s*{_CURRENCY}(?![a-z]))?",
    re.IGNORECASE,
)
_MULTIPLIER = {"k": 1000, "hundred": 100, "thousand": 1000, "lakh": 100000, "lakhs": 100000}

# Words that start a request rather than describe the expense.
_LEAD = re.compile(
    r"^\s*(?:(?:please|hey|hi|hello|ok|okay|so|(?:can|could|would|will)\s+you)\b[\s,]*)*"
    r"(?:(?:i\s+)?(?:have\s+)?(?:spent|paid)\b|"
    r"(?:add|log|record|submit|create|enter|make)\b(?:\s+(?:a|an|new|my)\b)*(?:\s+(?:expense|claim))?|"
    r"(?:new\s+)?(?:expense|claim)\b)?",
    re.IGNORECASE,
)
_CONNECTORS = r"(?:on|for|at|to|towards|of|and|as|was|is|it|the\s+amount)"


def _tidy(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip(" ,.;:-")
    for _ in range(3):  # "of ... for" can stack up at either end
        text = re.sub(rf"^(?:{_CONNECTORS}|a|an|the)\b\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(rf"\s*\b(?:{_CONNECTORS})$", "", text, flags=re.IGNORECASE)
        text = text.strip(" ,.;:-")
    return text[:1].upper() + text[1:]


def parse_expense(text: str) -> dict:
    """Return {"amount": "450" or None, "description": str or None, "message": str or None}."""
    text = _WORD_RUN.sub(lambda m: _words_to_number(m.group()), text.strip())
    text = _SPLIT_AMOUNT.sub(r"\1\2", text)
    text = _FOUR_AS_FOR.sub(" for ", text)

    found = []
    for m in _AMOUNT.finditer(text):
        try:
            value = Decimal(m["num"].replace(",", ""))
        except InvalidOperation:
            continue
        if m["scale"]:
            value *= _MULTIPLIER[m["scale"].lower()]
        found.append((m, value, bool(m["before"] or m["after"])))

    # Prefer the number said with rupees/₹/rs; otherwise there must be only one number.
    with_currency = [f for f in found if f[2]]
    picks = with_currency or found
    if len(picks) > 1:
        return {"amount": None, "description": None,
                "message": "I heard more than one amount. Say one, like \"450 rupees for a taxi\"."}
    if not picks:
        # "Food" -> keep it as the item and ask for the amount; the chat joins the two answers.
        description = _tidy(_LEAD.sub("", text, count=1))[:200] or None
        return {"amount": None, "description": description,
                "message": "How much was it?" if description else "I couldn't find the amount."}

    m, value, _ = picks[0]
    rest = text[: m.start()] + " " + text[m.end():]
    rest = _LEAD.sub("", rest, count=1)
    rest = re.sub(rf"\b{_CURRENCY}(?![a-z])", " ", rest, flags=re.IGNORECASE)
    description = _tidy(rest)[:200] or None

    amount = format(value.quantize(Decimal("0.01")).normalize(), "f")
    message = None
    if not description:
        message = "What was it for?"
    elif value < 1 or value > 100000:
        message = "Amounts must be between ₹1 and ₹1,00,000."
    return {"amount": amount, "description": description, "message": message}
