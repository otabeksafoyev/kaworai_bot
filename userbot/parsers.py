"""Kanal posti va manba bot javobini tahlil qilish.
Manba kanal/bot formati o'zgarsa — faqat shu fayldagi regexlarni o'zgartiring."""
from __future__ import annotations

import os
import re
from difflib import SequenceMatcher

# Postdagi kod: "Kod: 123", "Kodi - 123", "Code: 123", "ID: 123"
CODE_RE = re.compile(os.environ.get("UB_CODE_RE", r"(?i)(?:kodi?|code|id|№|#)\s*[:\-–—=]?\s*(\d{1,7})"))
# Ingliz nom (bo'lsa): "English: Solo Leveling", "Inglizcha: ...", "Romaji: ..."
ENG_RE = re.compile(r"(?i)(?:english|inglizcha|inglis|romaji|eng)\s*(?:nomi)?\s*[:\-–—]\s*(.+)")
# Nom qatori: "Nomi: ...", "Anime: ..."
NAME_RE = re.compile(r"(?i)(?:nomi|nom|name|anime|dorama|serial|kino)\s*[:\-–—]\s*(.+)")
EP_RE = [
    re.compile(r"(?i)(\d{1,4})\s*[-–]?\s*(?:qism|seriya|эпизод|серия|ep(?:isode)?)"),
    re.compile(r"(?i)(?:qism|seriya|ep(?:isode)?|part)\s*[:#\-–]?\s*(\d{1,4})"),
]

_YEAR_TAIL = re.compile(r"\s*[\(\[]\s*(?:19|20)\d{2}\s*[\)\]]\s*$")
_YEAR_TOKEN = re.compile(r"\b(?:19|20)\d{2}\b")
_JUNK = re.compile(r"[^\w\s'ʻ’‘`-]", re.UNICODE)


def clean_line(s: str) -> str:
    s = _JUNK.sub(" ", s or "")
    s = re.sub(r"\s+", " ", s).strip(" -–—:|")
    return s


def parse_post(text: str) -> tuple[str | None, str | None, str | None]:
    """(nom, kod, inglizcha_nom) — topilmasa None."""
    text = (text or "").strip()
    if not text:
        return None, None, None
    m = CODE_RE.search(text)
    code = m.group(1) if m else None
    em = ENG_RE.search(text)
    eng = clean_line(em.group(1)) if em else None
    nm = NAME_RE.search(text)
    if nm:
        title = clean_line(_YEAR_TAIL.sub("", nm.group(1).strip()))
    else:
        title = None
        for line in text.splitlines():
            c = clean_line(_YEAR_TAIL.sub("", line.strip()))
            if len(c) >= 2 and not CODE_RE.fullmatch(line.strip()) and not ENG_RE.search(line):
                title = c
                break
    return title or None, code, eng


_SEASON_LINE = re.compile(r"(?i)fasl(?:lar)?(?:\s*soni)?\s*[:\-–—=]\s*(\d{1,2})")
_SEASON_IN_TITLE = re.compile(
    r"(?i)(?:\b\d{1,2}\s*[-–.]?\s*(?:fasl\w*|sezon\w*|season\w*|mavsum\w*)"
    r"|\b(?:fasl|sezon|season|mavsum)\w*\s*[-–:]?\s*\d{1,2}\b)")


def season_no(text: str | None) -> int | None:
    """Postdagi 'Fasllar: 2' (topilmasa None)."""
    m = _SEASON_LINE.search(text or "")
    return int(m.group(1)) if m else None


def with_season(title: str, text: str | None) -> str:
    """Postda 'Fasllar: N' (N >= 2) bo'lsa va nomda fasl allaqachon ko'rsatilmagan bo'lsa — '<nom> N fasl'.
    Nomda fasl bor bo'lsa ("Qora Klever 2 fasl", "... 2- fasli") yoki Fasllar: 1 bo'lsa — nom o'zgarmaydi."""
    n = season_no(text)
    if not title or not n or n < 2 or _SEASON_IN_TITLE.search(title):
        return title
    return f"{title} {n} fasl"


_TOTAL_RE = re.compile(r"(?i)qismlar(?:\s*soni)?\s*[:\-–—=]\s*(\d{1,4})")


def total_eps(text: str | None) -> int | None:
    """Postdagi 'Qismlar: 8' — kutilgan qismlar soni (topilmasa None)."""
    m = _TOTAL_RE.search(text or "")
    n = int(m.group(1)) if m else 0
    return n or None


def title_token(s: str | None) -> str | None:
    """Bazadan nomzodlarni tez topish uchun nomdagi eng uzun so'z (kamida 4 harf)."""
    words = [w for w in re.findall(r"[^\W_]+", (s or "").lower(), flags=re.UNICODE) if len(w) >= 4]
    return max(words, key=len) if words else None


def episode_no(caption: str | None) -> int | None:
    for p in EP_RE:
        m = p.search(caption or "")
        if m:
            return int(m.group(1))
    return None


def _norm(s: str) -> str:
    s = (s or "").lower()
    s = re.sub(r"[ʻ’‘`']", "", s)
    return re.sub(r"[^\w]+", " ", s, flags=re.UNICODE).strip()


def same_title(a: str, b_text: str, threshold: float = 0.72) -> bool:
    """Kanal nomi (a) manba bot javobida (b_text) bormi — erkin taqqoslash."""
    a, b = _YEAR_TOKEN.sub("", _norm(a)).strip(), _norm(b_text)
    if not a or not b:
        return False
    if a in b:
        return True
    best = 0.0
    for line in (_YEAR_TOKEN.sub("", _norm(x)).strip() for x in b_text.splitlines()):
        if line:
            best = max(best, SequenceMatcher(None, a, line).ratio())
    ta, tb = set(a.split()), set(b.split())
    overlap = len(ta & tb) / max(1, len(ta))
    return best >= threshold or overlap >= 0.8
