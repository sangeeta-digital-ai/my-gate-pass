"""Number-plate text rules: cleaning, Indian format check, similarity."""
import re

STATES = set("AN AP AR AS BR CG CH DD DL DN GA GJ HP HR JH JK KA KL LA LD MH ML MN MP MZ "
             "NL OD OR PB PY RJ SK TG TN TR TS UA UK UP WB".split())
_STD = re.compile(r"([A-Z]{2})(\d{1,2})([A-HJ-NP-Z]{0,3})(\d{4})")   # series never uses I or O
_BH = re.compile(r"\d{2}BH\d{4}[A-HJ-NP-Z]{1,2}")                    # Bharat series


def clean(text):
    return re.sub(r"[^A-Z0-9]", "", (text or "").upper())


def is_indian(p):
    m = _STD.fullmatch(p)
    if not m:
        return bool(_BH.fullmatch(p))
    # one district digit followed by three letters (DL8CAF5030) is used only in Delhi
    return m.group(1) in STATES and (m.group(1) == "DL" or len(m.group(2)) == 2 or len(m.group(3)) < 3)


def normalise(text, indian_only=True):
    """Return a trustworthy plate string, or None when the read is not usable.

    Only confusions that cannot be genuine are repaired (O/Q/I where a digit must be, D in the
    district number). Anything more ambiguous is rejected, and the next frame is used instead.
    """
    p = clean(text)
    if not indian_only:
        return p if 4 <= len(p) <= 10 else None
    if is_indian(p):
        return p
    fixed = set()
    n = len(p)
    digit = {"O": "0", "Q": "0", "I": "1"}
    for district in (1, 2):
        series = n - 6 - district
        if not 0 <= series <= 3:
            continue
        d = "".join({**digit, "D": "0"}.get(c, c) for c in p[2:2 + district])
        q = p[:2] + d + p[2 + district:n - 4] + "".join(digit.get(c, c) for c in p[n - 4:])
        if is_indian(q):
            fixed.add(q)
    return fixed.pop() if len(fixed) == 1 else None


def distance(a, b):
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        prev, row[0] = row[0], i
        for j, y in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (x != y))
    return row[-1]
