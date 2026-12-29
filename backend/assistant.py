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


# ----- receipts -----
# The browser turns the photo into text (OCR); this finds the total and the shop's name.

_MONEY = re.compile(r"(?<![\d.,])(\d{1,3}(?:,\d{2,3})+|\d+)(?:\s?[.,]\s?(\d{2}))?(?![\d,])")
# Most specific first: a receipt can say "Sub Total", "Total", then "Grand Total".
_TOTAL_LINES = [
    r"invoice\s*(?:value|total|amount)|(?:order|bill)\s*(?:total|value|amount)",   # Zepto: "Invoice Value" = items + fees
    r"grand\s*total",
    r"net\s*(?:amount|amt|payable|total)",
    r"(?:amount|amt|total)\s*(?:payable|due|paid|to\s*pay)",
    r"balance\s*due|to\s*pay",
    r"\btotal\b",
]
_NOT_TOTAL = re.compile(
    r"sub\s*-?\s*total|total\s*(?:qty|quantity|items?|tax|gst|cgst|sgst|discount|savings|saved)", re.IGNORECASE)
_NOT_SHOP = re.compile(   # whole words only: "tel" must not skip "HOTEL"
    r"\b(?:gst\w*|tin|invoice|receipt|tax|date|time|phone|ph|tel|mob\w*|cashier|table|order|customer|address)\b|"
    r"www|https?:|@|bill\s*(?:no|#)|^\W*\d|"
    r"\S+\.\S+\.\S+|\.(?:com|in|net|org|io)\b",      # web addresses, e.g. a phone's browser bar in a screenshot
    re.IGNORECASE)
_ADDRESS = re.compile(r"\b(?:plot|no|road|rd|street|st|floor|village|sector|near|opp|nagar|marg|lane)\b\.?", re.IGNORECASE)
_SELLER = re.compile(r"\b(?:sold\s*by|seller|merchant(?:\s*name)?|restaurant(?:\s*name)?)\b\W*", re.IGNORECASE)
# "Amount in Words: Rupees Three Hundred Thirty Two Only": often the clearest total on an invoice.
_IN_WORDS = re.compile(r"\b(?:rupees|rs\.?|inr)\s+([a-z\s-]+?)\s+only\b", re.IGNORECASE)
_NUMBER_WORDS = set(_ONES) | set(_TENS) | {"hundred", "and", *_SCALES}


def _money(line: str) -> list[Decimal]:
    out = []
    for whole, frac in _MONEY.findall(line):
        value = Decimal(whole.replace(",", "")) + (Decimal(f"0.{frac}") if frac else 0)
        if Decimal(1) <= value <= Decimal(100000):
            out.append(value)
    return out


def _amount_in_words(text: str) -> Decimal | None:
    for m in _IN_WORDS.finditer(text):
        said = m.group(1).lower()                     # "one thousand and fifty paise" -> rupees / paise
        rupees, paise = (re.split(r"\s+and\s+", said, maxsplit=1) + [None])[:2] if "paise" in said else (said, None)
        rupees = rupees.strip()
        words = re.split(r"[\s-]+", rupees)
        if not words or not set(words) <= _NUMBER_WORDS:
            continue
        value = Decimal(_words_to_number(rupees))
        if paise:
            p = re.sub(r"\bpaise\b", " ", paise).strip()
            if p and set(re.split(r"[\s-]+", p)) <= _NUMBER_WORDS:
                value += Decimal(_words_to_number(p)) / 100
        if Decimal(1) <= value <= Decimal(100000):
            return value
    return None


def _clean_name(raw: str) -> str | None:
    # Drop a leading label: "Name: Geddit Convenience", "Trade Name - ...".
    raw = re.sub(r"^\W*(?:(?:legal|trade|business|registered|store|shop|seller)\s+)?name\b\W*", "", raw, flags=re.IGNORECASE)
    name = re.sub(r"[^A-Za-z0-9&'. -]", " ", raw)
    name = re.split(r"\b(?:tax|invoice|bill|receipt|gstin)\b", name, maxsplit=1, flags=re.IGNORECASE)[0]
    name = re.sub(r"\s+", " ", name).strip(" .-")
    # "BLINK COMMERCE PRIVATE LIMITED 3h fea": stop at the company suffix (and drop it).
    name = re.split(r"\b(?:private\s+limited|pvt\.?\s*ltd\.?|limited|ltd\.?|llp)\b", name, maxsplit=1,
                    flags=re.IGNORECASE)[0].strip(" .,-")
    if len(re.findall(r"[A-Za-z]", name)) < 3 or len(re.findall(r"\d", name)) >= 2 or _ADDRESS.search(name) \
            or _NOT_SHOP.search(name):
        return None
    return name.title() if name.isupper() else name


def _shop_name(lines: list[str]) -> str | None:
    for i, line in enumerate(lines):                  # "Sold By / Seller: BLINK COMMERCE ..." (same line or just below)
        m = _SELLER.search(line)
        if not m:
            continue
        for candidate in [_SELLER.sub(" ", line[m.end():])] + lines[i + 1:i + 4]:
            name = _clean_name(candidate)       # cut at "Tax Invoice" etc. first, then judge what's left
            # OCR leaves junk near labels, so here a name needs two real words ("Blink Commerce").
            if name and len([w for w in name.split() if len(re.sub(r"[^A-Za-z]", "", w)) >= 3]) >= 2:
                return name
    for line in lines[:6]:                            # otherwise: the first name-like line at the top
        if not _NOT_SHOP.search(line):
            name = _clean_name(line)
            if name:
                return name
    return None


def _annexure_fees(lines: list[str]) -> Decimal | None:
    """Fees listed only in an annexure (taxable value + CGST + SGST + cess on its Total row)."""
    start = next((i for i, l in enumerate(lines) if re.search(r"\bannexure\b", l, re.IGNORECASE)), None)
    if start is None:
        return None
    section = lines[start:start + 12]
    if not any(re.search(r"handling|delivery|platform|packaging|convenience\s*fee", l, re.IGNORECASE) for l in section):
        return None
    for line in section:
        if re.match(r"^\W*total\b", line, re.IGNORECASE):
            numbers = [Decimal(x) for x in re.findall(r"(?<![\d.])\d+\.\d+(?![\d.])", line)]
            fees = sum(numbers, Decimal(0)).quantize(Decimal("0.01"))
            return fees if len(numbers) >= 2 and Decimal(0) < fees < Decimal(10000) else None
    return None


def _total_line(lines: list[str], pattern: str) -> Decimal | None:
    for i in reversed(range(len(lines))):             # totals sit near the bottom
        line = lines[i]
        if not re.search(pattern, line, re.IGNORECASE) or _NOT_TOTAL.search(line):
            continue
        if len(re.findall(r"[A-Za-z]{2,}", line)) > 8:   # a sentence ("...amount payable may be..."), not a total line
            continue
        values = _money(line) or (_money(lines[i + 1]) if i + 1 < len(lines) else [])
        if values:
            return values[-1]
    return None


def parse_receipt(text: str) -> dict:
    """Return {"amount", "description", "message"} for the form, like parse_expense."""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    amount = None
    # Invoice value, grand total, net amount, the amount in words, amount payable, balance due, plain "Total".
    finders = [lambda p=p: _total_line(lines, p) for p in _TOTAL_LINES[:3]] + [lambda: _amount_in_words(text)] \
        + [lambda p=p: _total_line(lines, p) for p in _TOTAL_LINES[3:]]
    note = None
    for n, find in enumerate(finders):
        amount = find()
        if amount is not None:
            break
    # Those first three already include every fee. A total found any other way may not: Blinkit lists
    # its handling charge only in an annexure, so add that and say so.
    if amount is not None and n >= 3:
        fees = _annexure_fees(lines)
        if fees and amount + fees <= 100000:
            amount += fees
            note = f"Included {fees:.2f} in handling and other charges from the annexure."
    guessed = amount is None
    if guessed:                                          # no "total" line: take the largest price
        prices = [v for l in lines if not _NOT_SHOP.search(l) for v in _money(l) if v != v.to_integral() or "." in l]
        amount = max(prices) if prices else None

    shop = _shop_name(lines)
    return {
        "amount": format(amount.quantize(Decimal("0.01")).normalize(), "f") if amount is not None else None,
        "description": shop,
        "message": "I couldn't find the total on this receipt. Please type it." if amount is None else
                   "I couldn't see a total, so I used the largest price. Please check it." if guessed else None,
        "note": note,
    }
