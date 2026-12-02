"""Deterministic rules baseline: regexes and keyword lists, no model. It is what a careful no-AI automation
(Zapier / n8n with regex nodes) would do, and the yardstick for the model extraction."""

from __future__ import annotations

import re
from datetime import date, datetime

from .models import Extraction, InboundMessage, LeadFields
from .normalize import (
    EMAIL_RE,
    PHONE_RE,
    detect_language,
    fold,
    injection_hits,
    is_staff_email,
    normalize_email,
    normalize_phone,
    spam_score,
    without,
)

# ------------------------------------------------------------------------------------------------ need
_NEED_WORDS = {
    "heat_pump": r"waermepumpe|heat ?pump|warmtepomp|pompe a chaleur|isi pompasi|pompa ciepla",
    "solar_pv": r"\bpv\b|pv-|photovoltai|solar|panel|\bmodule|kwp|balkonkraftwerk|zonnepanel|panneaux",
    "battery_storage": r"speicher|batter|\baccu",
    "ev_charger": r"wallbox|charger|ladestation|charging|ladepunkt|charge point|ladesaeule|laadpaal",
}
_SUPPORT = (r"(von ihnen|by you|you installed|ihr (habt|hattet)|sie (haben|hatten))"
            r".{0,80}(installiert|installed|eingebaut)")
_SUPPORT2 = r"gewaehrleistung|garantie|warranty|fehlermeldung|error code|stoerung|speist .{0,20}nicht"
_JOB = r"bewerb|application for|lebenslauf|curriculum vitae|\bcv\b|ausbildung abgeschlossen"
_PARTNER = r"kooperation|partnership|zusammenarbeit|cooperation|partner(schaft)?\b.{0,30}(anfrage|interesse)"


def detect_need(text: str) -> str | None:
    t = fold(text)
    counts: dict[str, tuple[int, int]] = {}
    for need, pat in _NEED_WORDS.items():
        hits = [m.start() for m in re.finditer(pat, t)]
        if hits:
            counts[need] = (len(hits), -hits[0])
    if not counts:
        return None
    return max(counts, key=lambda k: counts[k])


def detect_intent(text: str) -> str:
    t = fold(text)
    if spam_score(text) >= 2:
        return "spam"
    if re.search(_JOB, t):
        return "job_application"
    if re.search(_SUPPORT, t) and re.search(_SUPPORT2, t):
        return "support"
    if re.search(_PARTNER, t):
        return "other"
    return "sales_inquiry"


# ---------------------------------------------------------------------------------------------- budget
_NUM = r"\d{1,3}(?:[., ]\d{3})+(?:,\d{1,2})?|\d+(?:[.,]\d+)?"
_UNIT = r"k\b|tsd\.?|tausend|t€|thousand"
_CUR = r"€|eur\b|euro\b|euros\b"
_RANGE = re.compile(rf"({_NUM})\s*(?:{_UNIT}|{_CUR})?\s*(?:-|–|bis|to|und|and)\s*({_NUM})\s*({_UNIT})?\s*({_CUR})?",
                    re.I)
_SINGLE = re.compile(rf"(?:({_CUR})\s*({_NUM})\s*({_UNIT})?)|(?:({_NUM})\s*({_UNIT})?\s*({_CUR})?)", re.I)
_BUDGET_CTX = re.compile(r"budget|max\.?|maximal|bis zu|up to|ca\.|circa|around|rund|about|zurueckgelegt|set aside|"
                         r"investition|waeren ok|is fine|ungefaehr|approved|genehmigt|eher|so bei|rahmen|budgetrahmen",
                         re.I)
_NOT_BUDGET = re.compile(r"pro lead|per lead|per link|rechnung|invoice|discount|rabatt|%|fixed price|festpreis|"
                         r"\$|kwp|m²|qm\b|kw\b", re.I)


def _to_number(raw: str) -> float | None:
    s = raw.strip()
    if re.fullmatch(r"\d{1,3}(?: \d{3})+", s):
        s = s.replace(" ", "")
    elif re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?", s):
        s = s.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?", s):
        s = s.replace(",", "")
    else:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _scale(value: float, unit: str | None) -> float:
    return value * 1000 if unit and re.match(_UNIT, unit, re.I) else value


def detect_budget(text: str) -> int | None:
    candidates: list[tuple[int, bool, int]] = []  # (position, has budget context, value)
    taken: list[tuple[int, int]] = []
    for m in _RANGE.finditer(text):
        unit, cur = m.group(3), m.group(4)
        if not (unit or cur):
            continue
        hi = _to_number(m.group(2))
        if hi is None:
            continue
        candidates.append((m.start(), True, int(_scale(hi, unit))))
        taken.append(m.span())
    for m in _SINGLE.finditer(text):
        if any(a <= m.start() < b for a, b in taken):
            continue
        if m.group(2):
            num, unit, has_cur = m.group(2), m.group(3), True
        else:
            num, unit, has_cur = m.group(4), m.group(5), bool(m.group(6))
        value = _to_number(num)
        if value is None:
            continue
        if not (unit or has_cur):
            # a bare number counts only as a stated budget ("so 15.000 zurückgelegt"), never a year or an area
            around = fold(text[max(0, m.start() - 30):m.end() + 20])
            if value < 1000 or 1900 <= value <= 2100 or not _BUDGET_CTX.search(around):
                continue
        candidates.append((m.start(), False, int(_scale(value, unit))))
    scored = []
    for pos, ranged, value in candidates:
        near = fold(text[max(0, pos - 22):pos + 22])
        window = fold(text[max(0, pos - 45):pos + 30])
        if _NOT_BUDGET.search(near) or value < 100:
            continue
        ctx = bool(_BUDGET_CTX.search(window)) or ranged
        scored.append((ctx, pos, value))
    if not scored:
        return None
    with_ctx = [s for s in scored if s[0]]
    return (with_ctx or scored)[-1][2]  # the last stated budget wins (corrections come later)


# -------------------------------------------------------------------------------------------- timeline
_MONTHS = {
    1: r"jan(uar|uary)?|janvier|januari|ocak|stycz", 2: r"feb(ruar|ruary)?|fevrier|februari|subat|lut",
    3: r"maerz|march|mars|maart|mart", 4: r"april|avril|nisan", 5: r"mai|may|mei", 6: r"juni|june|juin",
    7: r"juli|july|juillet", 8: r"august|aout|augustus", 9: r"sept(ember)?|septembre",
    10: r"okt(ober)?|october|octobre", 11: r"nov(ember)?|novembre", 12: r"dez(ember)?|dec(ember)?|decembre|aralik",
}
_SEASONS = {r"fruehjahr|fruehling|spring|printemps|voorjaar|lente": (4, 15), r"sommer|summer|zomer|ete\b": (7, 15),
            r"herbst|autumn|fall\b": (10, 15)}
_ASAP = r"asap|as soon as possible|so schnell wie moeglich|schnellstmoeglich|sofort|umgehend|right away|immediately|" \
        r"how (fast|quickly|soon)|wie schnell|zo snel mogelijk|au plus vite"
_FAR = r"next year|naechstes jahr|naechsten jahr|zweite(n)? jahreshaelfte|second half|h2 20\d\d|in 20(2[8-9])"
_SOON = r"couple of months|next (two|2|few) months|naechsten (zwei|2|paar) monaten|in (zwei|2) monaten"


def _target_dates(t: str, ref: date) -> list[date]:
    out: list[date] = []
    for month, pat in _MONTHS.items():
        for m in re.finditer(rf"\b(?P<mon>{pat})\b\.?(?:\s+(?P<day>\d{{1,2}})(?!\d))?\s*(?P<year>20\d\d)?", t):
            before = t[max(0, m.start() - 18):m.start()]
            if month == 5 and m.group("mon") == "mai" and not re.search(r"\b(im|ab|bis|anfang|ende|mitte)\s*$", before):
                continue  # German "mai" is ambiguous only rarely; require a preposition
            day = 28 if re.search(r"(ende|end of|bis ende|by end|late|eind|fin)\s*$", before) else (
                5 if re.search(r"(anfang|early|begin)\s*$", before) else 15)
            day_before = re.search(r"(\d{1,2})\.?\s*$", before)
            explicit = m.group("day") or (day_before.group(1) if day_before else None)
            if explicit and 1 <= int(explicit) <= 28:
                day = int(explicit)
            year = int(m.group("year")) if m.group("year") else (ref.year if month >= ref.month else ref.year + 1)
            out.append(date(year, month, day))
    if "weihnacht" in t or "christmas" in t:
        out.append(date(ref.year, 12, 20))
    for q, month in (("q1", 2), ("q2", 5), ("q3", 8), ("q4", 11)):
        if re.search(rf"\b{q}\b|\b{q[1]}\. quartal", t):
            out.append(date(ref.year + (1 if month < ref.month else 0), month, 15))
    return out


def detect_timeline(text: str, received_at: str) -> tuple[str, int | None]:
    """Returns (category, days until the latest stated target date or None)."""
    try:
        ref = datetime.fromisoformat(received_at).date()
    except ValueError:
        ref = date.today()
    t = fold(text)
    dates = _target_dates(t, ref)
    if not dates:
        for pat, (month, day) in _SEASONS.items():
            if re.search(pat, t):
                year_m = re.search(rf"(?:{pat})\s*(?P<year>20\d\d)", t)
                year = int(year_m.group("year")) if year_m else (
                    ref.year if month > ref.month else ref.year + 1)
                dates.append(date(year, month, day))
    if dates:
        days = (max(dates) - ref).days
        if days <= 31:
            return "asap", days
        if days <= 92:
            return "1_3_months", days
        if days <= 183:
            return "3_6_months", days
        return "6_plus_months", days
    if re.search(_ASAP, t):
        return "asap", None
    if re.search(_SOON, t):
        return "1_3_months", None
    if re.search(_FAR, t) or re.search(r"\b20(2[8-9])\b", t):
        return "6_plus_months", None
    return "unknown", None


_HIGH = r"dringend|urgent|notfall|emergency|defekt|ausgefallen|kaputt|broken|frieren|freezing|hinueber|" \
        r"komplett aus|no heating|keine heizung|heizung (ist )?aus|geht nicht mehr"
_LOW = r"just researching|researching|nur informieren|erstmal informieren|recherch|no rush at all|keine eile|" \
       r"just curious|brochure|broschuere"


def detect_urgency(text: str, timeline: str, days: int | None) -> str:
    t = fold(text)
    letters = [c for c in text if c.isalpha()]
    caps = bool(letters) and sum(c.isupper() for c in letters) / len(letters) > 0.6 and len(letters) > 40
    if re.search(_HIGH, t) or caps or (days is not None and days <= 31):
        return "high"
    if re.search(_LOW, t) or timeline == "6_plus_months":
        return "low"
    return "medium"


# --------------------------------------------------------------------------------------- person / company
_FWD = re.compile(r"(forwarded message|weitergeleitete nachricht|original message|urspruengliche nachricht)", re.I)
_FWD_FROM = re.compile(r"^\s*(?:from|von)\s*:\s*(.+)$", re.I | re.M)
_ORG_SUFFIX = re.compile(r"\b(GmbH|AG|UG|KG|OHG|GbR|e\.K\.|Ltd\.?|LLC|Inc\.?|S\.A\.|B\.V\.|SE)\b")
_ORG_WORDS = re.compile(r"\b(Steuerberatung|Hausverwaltung|Dachdeckerei|Autohaus|Logistik|Metallbau|Holzbau|"
                        r"Fahrzeugtechnik|Bäckerei|Praxis|Kanzlei|Software|WEG)\b")
_NAME_INTRO = [  # matched against the lower-cased text
    r"my name is ([a-zäöüß]+(?: [a-zäöüß'-]+){1,2})",
    r"(?<![a-z])(?:it'?s|this is|i'm|i am) ([a-zäöüß]+ [a-zäöüß'-]+)",
    r"(?<![a-z])(?:hier ist|ich bin|hier nochmal|mein name ist) ([a-zäöüß]+ [a-zäöüß'-]+)",
    r"(?<![a-zäöüß])([a-zäöüß]+ [a-zäöüß'-]+) (?:hier|here)(?![a-z])",
]
_NAME_PAREN = re.compile(r"\(([A-ZÄÖÜ][a-zäöüß]+ [A-ZÄÖÜ][a-zäöüß'-]+)\)")
_NAME_STOP = {"we", "wir", "the", "our", "unsere", "ich", "i", "hi", "hallo", "hello", "moin", "morning", "guten",
              "abend", "tag", "noch", "nochmal", "looking", "interested", "just", "here", "hier", "also", "n",
              "eine", "ein", "family", "familie", "team", "support"}
_CLOSINGS = re.compile(r"^\s*(mit freundlichen gr|freundliche gr|viele gr|beste gr|liebe gr|gruss|gruß|grüße|lg\b|"
                       r"best|kind regards|regards|cheers|thanks|thank you|many thanks|danke|vg\b|mfg\b|sincerely)",
                       re.I)


def _looks_like_name(s: str) -> bool:
    words = s.split()
    return 2 <= len(words) <= 3 and all(re.fullmatch(r"[A-ZÄÖÜ][a-zäöüßé'-]+|[A-ZÄÖÜ]\.", w) for w in words)


def _signature_name(body: str) -> str | None:
    lines = [ln.strip() for ln in body.split("\n")]
    for i, ln in enumerate(lines):
        if _CLOSINGS.match(ln):
            for nxt in lines[i + 1:i + 4]:
                if _looks_like_name(nxt):
                    return nxt
    return None


def _clean_display_name(name: str | None) -> str | None:
    if not name:
        return None
    n = name.strip().strip('"')
    if any(ch in n for ch in "|&@") or re.search(r"team|abteilung|buchhaltung|support|info|service|content", n, re.I):
        return None
    if "," in n:  # "Weber, Jonas"
        last, _, first = n.partition(",")
        n = f"{first.strip()} {last.strip()}"
    return n if len(n.split()) >= 1 else None


def _forwarded_sender(body: str) -> tuple[str | None, str | None]:
    m = _FWD.search(body)
    if not m:
        return None, None
    f = _FWD_FROM.search(body[m.end():])
    if not f:
        return None, None
    value = f.group(1)
    em = EMAIL_RE.search(value)
    name = value[:em.start()].strip(" <\"'") if em else value.strip()
    return (name or None), (em.group(0).lower() if em else None)


def _company(msg: InboundMessage, body: str, bad_lines: list[str]) -> str | None:
    cand = msg.form_fields.get("company", "").strip()
    if cand and not PHONE_RE.fullmatch(cand) and not injection_hits(cand) and len(cand) <= 80:
        return cand
    for ln in body.split("\n"):
        s = ln.strip()
        if not s or len(s) > 60 or any(s in b or b in s for b in bad_lines) or "sonnenfeld" in s.lower():
            continue
        if (_ORG_SUFFIX.search(s) or _ORG_WORDS.search(s)) and not re.search(r"[.!?:]$", s) and \
                len(s.split()) <= 6 and not re.search(r"^(wir|we|our|unser|for|für)\b", s, re.I):
            return s
    return None


_HEADER_LINE = re.compile(r"^\s*(date|datum|sent|gesendet|from|von|to|an|betreff|subject)\s*:", re.I)


def _without_headers(text: str) -> str:
    """Forwarded-header lines ("Datum: Wed, 18 Nov 2026") are not timelines."""
    return "\n".join(ln for ln in text.split("\n") if not _HEADER_LINE.match(ln))


def rules_extract(msg: InboundMessage) -> Extraction:
    body = msg.text
    full = f"{msg.subject or ''}\n{body}"
    bad = injection_hits(body) + injection_hits(" ".join(msg.form_fields.values()))
    clean_body = without(body, bad)

    # who is the lead?
    fwd_name, fwd_email = _forwarded_sender(body)
    outer_email = normalize_email(msg.sender_email) if msg.channel == "email" else None
    use_fwd = msg.channel == "email" and fwd_email is not None and fwd_email != outer_email
    name: str | None
    email: str | None
    if msg.channel == "form":
        name = msg.form_fields.get("name", "").strip() or None
        email = normalize_email(msg.form_fields.get("email"))
    elif use_fwd:
        name, email = _clean_display_name(fwd_name), fwd_email
    else:
        name = _clean_display_name(msg.sender_name) if msg.channel == "email" else None
        email = None if is_staff_email(outer_email) else outer_email
    if not email:
        for em in EMAIL_RE.findall(clean_body):
            e = normalize_email(em)
            if e and not is_staff_email(e):
                email = e
                break
    if not name or len(name.split()) < 2:
        low = clean_body.lower()
        found = [m.group(1) for pat in _NAME_INTRO if (m := re.search(pat, low))]
        paren = _NAME_PAREN.search(clean_body)
        found += [paren.group(1)] if paren else []
        for cand in found:
            words = cand.lower().split()
            if words[0] not in _NAME_STOP and words[-1] not in _NAME_STOP:
                name = cand.title()
                break
    if not name or len(name.split()) < 2:
        name = _signature_name(clean_body) or name
    if not name and msg.channel == "whatsapp" and msg.sender_name and _looks_like_name(msg.sender_name):
        name = msg.sender_name

    phone = None
    if msg.channel == "form":
        for key in ("phone", "company", "name"):
            phone = normalize_phone(msg.form_fields.get(key))
            if phone:
                break
    if not phone and msg.channel == "whatsapp":
        phone = normalize_phone(msg.sender_phone)
    if not phone:
        for m in PHONE_RE.finditer(clean_body):
            if re.search(r"\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{2,4}", m.group(0)):
                continue
            phone = normalize_phone(m.group(0))
            if phone:
                break

    timeline, days = detect_timeline(_without_headers(full), msg.received_at)
    intent = detect_intent(full)
    need = detect_need(full)
    if intent == "support":
        need = "service_repair"
    elif intent in ("job_application", "other"):
        need = "other"
    fields = LeadFields.model_validate({
        "name": name, "company": _company(msg, clean_body, bad), "email": email, "phone": phone,
        "need": None if intent == "spam" else need,
        "budget_eur": detect_budget(clean_body), "timeline": timeline,
        "urgency": detect_urgency(clean_body, timeline, days) if intent in ("sales_inquiry", "support") else "low",
    })
    if intent == "spam":
        fields = LeadFields(timeline="unknown", urgency="low")
    return Extraction(fields=fields, intent=intent, language=detect_language(full), injection_suspected=bool(bad),
                      confidence=1.0, source="rules")
