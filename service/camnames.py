"""Display names for cameras. One helper for the map (/api/state), /cams, region pages, the snapshot and MCP tools.
worker/src/camnames.ts is a line-by-line port: keep the two in step (both test suites run the cases in
worker/test/fixtures/camnames.json).

Provider names are cleaned for people, never for matching: catalog rows keep the raw name (direction parsing in
_cam_scope reads it). The cleaner is idempotent: clean_name(clean_name(x)) == clean_name(x).

  "I-80 TV986 -- I-80 : AT AT LINCOLN HWY IC"  -> "I-80 at Lincoln Hwy Interchange"
  "I-580 TV102 -- I-580 : West of SR-24"       -> "I-580 west of SR-24"
  "I-78 I-78 @ EXIT 60 (PA 309)"               -> "I-78 at Exit 60 (PA 309)"
"""
from __future__ import annotations

import re

# Caltrans: "<route> <camera code> -- <route> : <place>", or just "<route> : <place>"
_CALTRANS = re.compile(r"^\S+(?: \S+)?\s+(?:TV|CCTV|CAM ?)[A-Z0-9]{1,6}\s+--\s+([^:]+?)\s*:\s*(.+)$", re.I)
_ROUTE_COLON = re.compile(r"^((?:I|SR|US|CA|NV|OR|WA|ID|UT|AZ)-\d{1,4}[A-Z]?)\s*:\s*(.+)$", re.I)
_RELATIVE = re.compile(r"^(?:(?:north|south|east|west)\s+of|near|before|after|between)\b", re.I)
_LEAD_AT = re.compile(r"^(?:at\s+)+", re.I)
_DUP_ROUTE = re.compile(r"^([A-Z]{1,4}[- ]?\d{1,4}[A-Z]?)\s+\1\b")
_DUP_WORD = re.compile(r"\b(at|of|and|the|to|on|in|near|by)(?:\s+\1\b)+", re.I)  # "AT AT"; never "Walla Walla"
_ABBR_RE = re.compile(r"\b(IC|OC|UC|JCT|AV)\b")
ABBREV = {"IC": "Interchange", "OC": "Overcrossing", "UC": "Undercrossing", "JCT": "Junction", "AV": "Ave", "AVE": "Ave"}
SMALL = {"at", "of", "and", "the", "to", "on", "in", "near", "by", "for", "or", "from"}
# Short words that are words, not acronyms: title-cased. Any other all-caps word of 1-3 letters (SLC, MP, QEW) is kept.
SHORT_WORDS = {"RD", "ST", "DR", "LN", "CT", "PL", "HWY", "AVE", "WAY", "CIR", "TRL", "MT", "FT", "OLD", "NEW", "BAY",
               "OAK", "ELK", "LAKE", "END", "TOP", "GAP", "RUN", "BR", "CR"}
UPPER = {"NB", "SB", "EB", "WB", "US", "SR", "NE", "NW", "SE", "SW"}
STATES = set("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND "
             "OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split())


def _mostly_upper(s: str) -> bool:
    letters = [ch for w in s.split() if not any(c.isdigit() for c in w) and w.lower() not in SMALL for ch in w if ch.isalpha()]
    return len(letters) >= 2 and sum(ch.isupper() for ch in letters) >= 0.8 * len(letters)


def _title(s: str) -> str:
    toks = s.split(" ")
    out = []
    for i, tok in enumerate(toks):
        if any(c.isdigit() for c in tok):
            out.append(tok)
            continue
        nxt = toks[i + 1] if i + 1 < len(toks) else ""
        first = i == 0

        def word(m):
            up = m[0].upper()
            if up in ABBREV:
                return ABBREV[up]
            if up in UPPER or (up in STATES and nxt[:1].isdigit()):
                return up
            if up.lower() in SMALL and not first:
                return up.lower()
            if len(up) <= 3 and up not in SHORT_WORDS and m[0].isupper():
                return up
            return up[:1] + up[1:].lower()
        out.append(re.sub(r"[A-Za-z]+", word, tok))
    return " ".join(out)


NEAR = {"JNO": "just north of", "JSO": "just south of", "JEO": "just east of", "JWO": "just west of"}


def _unsnake(s: str) -> str:
    """Provider IDs used as names ("Sly_Park_ED50_EB_1"): words back, county postmile codes and index numbers out."""
    out = []
    for w in s.split(" "):
        if "_" not in w:
            out.append(w)
            continue
        parts = [x for x in w.split("_") if x]
        while parts and parts[-1].isdigit():
            parts.pop()
        parts = [NEAR.get(x, x) for x in parts]
        # "ED50", "SAC99": Caltrans county postmile codes (a state or route prefix such as NC150 or US50 stays)
        out.extend(x for x in parts if not ((m := re.fullmatch(r"([A-Z]{2,3})\d+(?:\.\d+)?", x)) and m[1] not in STATES | UPPER))
    return " ".join(out)


_MILEPOST = re.compile(r"^((?:I|US|CO|SH)[- ]?\d+[A-Z]?) MP \d+(?:\.\d+)? ([NSEW]B)\s*(?::|\bat\b)\s*(.+)$")
_DIRS = {"N": "north", "S": "south", "E": "east", "W": "west"}


def _road(r: str) -> str:
    return re.sub(r"^(I|US|CO|SH)[- ]?(\d)", r"\1-\2", r)


def _milepost(m) -> str:
    """COtrip: 'I-70 MP 192.10 WB : 1.8 miles E Vail Pass' -> 'I-70 1.8 mi east of Vail Pass WB';
    'CO 9 MP 096.65 SB at Hawn Dr in Frisco' -> 'CO-9 at Hawn Dr in Frisco SB'."""
    place = re.sub(r"\b(I|US|CO|SH) (\d)", r"\1-\2", m[3].strip())
    rel = re.match(r"^(\d+(?:\.\d+)?) miles? ([NSEW])\b(?: of\b)?\s*(.*)$", place)
    if rel:
        return f"{_road(m[1])} {rel[1]} mi {_DIRS[rel[2]]} of {rel[3]} {m[2]}"
    return f"{_road(m[1])} at {place} {m[2]}"


def clean_name(name: str | None) -> str:
    s = re.sub(r"\s+", " ", name or "").strip()
    if not s:
        return ""
    mp = _MILEPOST.match(s)
    if mp:
        return _milepost(mp)
    s = _unsnake(s)
    s = _DUP_ROUTE.sub(r"\1", s)
    m = _CALTRANS.match(s) or _ROUTE_COLON.match(s)
    if m:
        route = m[1].strip()
        place = _DUP_WORD.sub(r"\1", _LEAD_AT.sub("", re.sub(r"^\(\d+\)\s*", "", m[2].strip())))
        if _mostly_upper(place):
            place = _title(place)
        if _RELATIVE.match(place):
            s = f"{route} {place[:1].lower()}{place[1:]}"
        else:
            s = f"{route} at {place}"
    s = re.sub(r"^(\S+) CAM \d+ ", r"\1 ", s)  # "I-84 CAM 11 Manchester ..." (Connecticut)
    s = re.sub(r"\s*@\s*", " at ", s)
    s = _DUP_ROUTE.sub(r"\1", s)
    s = _DUP_WORD.sub(r"\1", s)
    # title-case each all-caps part ("Penn Ave I-376 at JEFFERSON HEIGHTS"); expand IC/OC/... in the others
    s = " at ".join(_title(p) if _mostly_upper(p) else _ABBR_RE.sub(lambda x: ABBREV[x[1]], p) for p in s.split(" at "))
    return s.strip()
