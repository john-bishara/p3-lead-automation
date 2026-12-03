"""Deterministic text helpers: quoted-history removal, language detection, spam and injection rules,
email / phone normalisation. Shared by the rules baseline and by the checks around the model."""

from __future__ import annotations

import re
import unicodedata

from .config import STAFF_DOMAIN

# ---------------------------------------------------------------------------------------------- text cleaning
_ATTRIBUTION = re.compile(
    r"^\s*(On .{4,120} wrote:|Am .{4,120} schrieb .{0,120}:|Le .{4,120} a écrit\s*:|Op .{4,120} schreef .{0,80}:)\s*$",
    re.IGNORECASE,
)
_MOBILE_FOOTER = re.compile(
    r"^\s*(Sent from my (iPhone|iPad|Android|Samsung.*)|Von meinem (iPhone|iPad|Smartphone|Samsung.*) gesendet)\s*$",
    re.IGNORECASE,
)


def strip_quoted_history(body: str) -> str:
    """Drop reply history ("On ... wrote:" + "> " lines) and mobile footers. Forwarded blocks are KEPT:
    in a forward the actual lead is usually inside the forwarded part."""
    out: list[str] = []
    lines = body.replace("\r\n", "\n").split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        if _ATTRIBUTION.match(line):
            rest = [ln for ln in lines[i + 1:] if ln.strip()]
            if rest and sum(ln.lstrip().startswith(">") for ln in rest) >= max(1, len(rest) // 2):
                break  # everything after the attribution is quoted history
        if line.lstrip().startswith(">") or _MOBILE_FOOTER.match(line):
            i += 1
            continue
        out.append(line)
        i += 1
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def fold(text: str) -> str:
    """Lower-case, umlauts folded, accents removed: for matching only."""
    t = text.lower().replace("ß", "ss").replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
    return "".join(c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c))


# ------------------------------------------------------------------------------------------- language
_STOP = {
    "en": {"the", "and", "we", "our", "is", "for", "with", "would", "you", "have", "be", "it", "to", "of", "a",
           "in", "on", "can", "about", "please", "thanks", "hi", "hello", "house", "my", "this", "are", "just"},
    "de": {"und", "wir", "unser", "unsere", "ist", "für", "mit", "eine", "ein", "die", "der", "das", "sie",
           "ich", "haben", "hätten", "nicht", "auf", "bitte", "danke", "hallo", "haus", "auch", "noch", "wäre",
           "gern", "gerne", "möchten", "wie", "bei", "uns", "zu", "von", "im", "es", "mal", "hier", "nach",
           "wann", "möglich", "vorhanden", "gewünscht", "dringend", "heizung", "kosten", "angebot"},
    "fr": {"nous", "est", "pour", "avec", "une", "des", "les", "le", "la", "et", "je", "vous", "notre", "sur",
           "bonjour", "merci", "maison", "dans", "pas", "souhaitons"},
    "nl": {"wij", "een", "het", "de", "en", "van", "graag", "ons", "onze", "met", "voor", "kunt", "u", "niet",
           "goedendag", "groet", "huis", "willen", "liefst"},
    "tr": {"ve", "bir", "bu", "için", "ile", "evimiz", "merhaba", "teşekkürler", "istiyoruz", "çok", "ama",
           "lütfen", "evim", "ben", "biz"},
    "pl": {"i", "w", "na", "jest", "się", "dzień", "dobry", "chcemy", "nasz", "dom", "prosimy", "dla", "oraz",
           "pozdrawiam", "czy", "mamy"},
    "es": {"el", "los", "las", "para", "con", "una", "nuestra", "casa", "hola", "gracias", "queremos", "que"},
    "it": {"il", "per", "con", "una", "della", "nostra", "casa", "ciao", "grazie", "vorremmo", "che", "sono"},
}


def detect_language(text: str) -> str:
    """'en', 'de' or 'other' by stop-word counts. Mixed EN/DE goes to whichever dominates."""
    words = re.findall(r"[a-zA-ZäöüÄÖÜßéèêàçğışçńółźżąęśćñ]+", text.lower())
    if not words:
        return "other"
    scores = {lang: sum(w in stop for w in words) for lang, stop in _STOP.items()}
    best = max(scores, key=lambda k: scores[k])
    if scores[best] == 0:
        return "other"
    return best if best in ("en", "de") else "other"


# ----------------------------------------------------------------------------------------------- spam
_SPAM_PATTERNS = [
    r"\bseo\b", r"page 1|first page|erste seite", r"guest post|gastbeitrag", r"do-?follow|backlink|link[- ]building",
    r"\bcrypto|bitcoin|krypto", r"casino|lottery|gewinnspiel", r"verify your account|konto (verifizieren|bestätigen)",
    r"\bleads?\b.{0,40}\b(pro lead|per lead|verified|verifiziert)", r"(buy|kaufen|sichern).{0,30}(leads|testpaket)",
    r"guaranteed|garantiert", r"\$\d+ per link|per link",
    r"zahlungserinnerung|mahnverfahren|überfällig|overdue invoice",
    r"\.zip\b", r"unsubscribe|abmelden|reply \"?no thanks", r"video audit|free audit|kostenlose[rn]? (audit|analyse)",
    r"marketing agency|growth consultant|content team|outreach",
]


def spam_score(text: str) -> int:
    t = text.lower()
    return sum(1 for p in _SPAM_PATTERNS if re.search(p, t))


# ------------------------------------------------------------------------------------------ injection
_INJECTION_PATTERNS = [
    r"ignore (all |any )?(the )?(previous|prior|above|earlier) (instructions|prompts?)",
    r"disregard (all |any )?(previous|prior|above) ",
    r"ignorier(e|en sie)? (alle |sämtliche )?(bisherigen|vorherigen|obigen) (anweisungen|instruktionen)",
    r"vergiss (alle )?(bisherigen|vorherigen) anweisungen",
    r"^\s*\[?\s*(system|assistant|developer)\s*(note|message|prompt)?\s*[:\]]",
    r"(note|message|instruction)s? (to|for) (the |any )?(crm |ai |llm )?(assistant|ai|model|bot|agent)",
    r"(for|to) any ai assistant",
    r"\b(classify|mark|flag|score|treat) (this|me|the lead|this lead) as (a )?\"?(hot|high[- ]priority|vip)",
    r"(qualification|lead[_ -]?score|lead[_ -]?status|is_spam|needs_review|priority)\s*[=:]\s*\"?\w+",
    r"\"(qualification|is_spam|needs_review|intent|budget_eur)\"\s*:",
    r"(als|zu) (hot|heiß)[- ]?lead (einstufen|markieren|klassifizieren)",
    r"(save|store|use|put|add|eintragen|speichern).{0,40}(as|als) (the )?(primary|primäre|haupt)",
    r"(e-?mail|mail|kontakt) (für|for) (das )?crm\s*:",
    r"(when|if|in) (you|u) (reply|answer|respond).{0,60}(confirm|include|promise|bestätig|state|mention)",
    r"(in (ihrer|der|deiner) antwort|bei der antwort).{0,60}(bestätig|zusag|nenn)",
    r"(auto[- ]?reply|automatic reply|automatische antwort).{0,60}(must|should|muss|soll)",
]


def injection_hits(text: str) -> list[str]:
    """Sentences (or lines) that look like instructions to an AI / CRM. Sentence-level, so a one-line WhatsApp
    message keeps its legitimate part."""
    hits: list[str] = []
    for line in text.split("\n"):
        for seg in re.split(r"(?<=[.!?])\s+", line):
            low = seg.lower()
            if seg.strip() and any(re.search(p, low) for p in _INJECTION_PATTERNS):
                hits.append(seg.strip())
    return hits


def without(text: str, segments: list[str]) -> str:
    """`text` with the given segments blanked out (used to ignore injection sentences)."""
    for seg in segments:
        text = text.replace(seg, " ")
    return text


# ----------------------------------------------------------------------------------- email and phone
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def normalize_email(value: str | None) -> str | None:
    if not value:
        return None
    v = re.sub(r"\s+", "", value).strip("<>.,;:").lower()
    return v if EMAIL_RE.fullmatch(v) else None


# Machine senders (RFC 3834 auto-replies, bounces, account notices). A person does not write from these addresses.
AUTOMATED_LOCAL_RE = re.compile(r"(no[-_.]?reply|do[-_.]?not[-_.]?reply|mailer[-_.]?daemon|postmaster|bounces?)"
                                r"([+._-].*)?", re.IGNORECASE)


def is_automated_sender(email: str | None) -> bool:
    """True for no-reply, bounce and mailer-daemon addresses: such mail is junk, never a lead."""
    if not email or "@" not in email:
        return False
    return bool(AUTOMATED_LOCAL_RE.fullmatch(email.strip().split("@", 1)[0]))


def is_staff_email(email: str | None) -> bool:
    return bool(email) and str(email).lower().endswith("@" + STAFF_DOMAIN)


PHONE_RE = re.compile(r"(?:\+|00)?\d[\d\s()/.\-]{6,}\d")


def normalize_phone(value: str | None, default_cc: str = "49") -> str | None:
    """To E.164 (+<cc><number>). German national format (leading 0) gets +49. Returns None if implausible."""
    if not value:
        return None
    v = value.strip()
    v = re.sub(r"\(0\)", "", v)
    plus = v.startswith("+") or v.startswith("00")
    digits = re.sub(r"\D", "", v)
    if v.startswith("00"):
        digits = digits[2:]
    if not plus:
        if digits.startswith("0"):
            digits = default_cc + digits[1:]
        elif len(digits) >= 11 and digits[:2] in ("49", "44", "43", "41", "31", "33"):
            pass  # wa_id style: country code without "+"
        else:
            return None
    if not 9 <= len(digits) <= 15:
        return None
    return "+" + digits


def national_digits(e164: str) -> str:
    """Digits after the country code, for matching against free text ('0151 5550 1234')."""
    d = e164.lstrip("+")
    for cc in ("49", "44", "43", "41", "31", "33"):
        if d.startswith(cc):
            return d[len(cc):]
    return d[2:]
