"""Deterministic extraction of scheduling intents from a caller's transcribed words.

A local capability test showed llama3.2:3b mis-triggers native tool calls on unrelated turns and miscalculates
weekday dates, so tool intents are parsed here instead. The output is only a request: the backend validates
every field, and any booking still needs a server-side read-back and the caller's explicit confirmation.
"""
import re
from dataclasses import dataclass, field
from datetime import date, time, timedelta

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december")
MONTH = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
ORDINAL = r"(\d{1,2})(?:st|nd|rd|th)?"

SCHEDULING = re.compile(
    r"\b(book|booking|appointment|appointments|schedule|scheduling|reschedule|slot|slots|available|availability|"
    r"opening|openings|free|meeting|consultation|call ?back|reserve|come in|visit)\b")
AVAILABILITY = re.compile(r"\b(available|availability|openings?|free|slots?|what times?|which times?|any time|anything)\b")
BOOKING = re.compile(r"\b(book|reserve|schedule|i'?d like|i would like|i want|let'?s do|let'?s go with|go with|take|"
                     r"put me|sign me up|works for me|that works|i'?ll take)\b")
NAME = re.compile(r"\b(?:my name is|my name's|this is|i am called|call me)\s+([A-Za-z][A-Za-z'\-]+(?:\s+[A-Za-z][A-Za-z'\-]+){0,2})",
                  re.IGNORECASE)
# "I'm Sam Rivera": only capitalized words count here, so "I'm looking for..." or "I am free" never become a name.
INTRODUCTION = re.compile(r"\b(?i:i'm|i am)\s+([A-Z][a-z'\-]+(?:\s+[A-Z][a-z'\-]+){0,2})\b")
NOT_NAMES = {"Free", "Available", "Calling", "Looking", "Interested", "Fine", "Good", "Busy", "Sorry", "Not", "Here",
             "Just", "Trying", "Wondering", "Okay", "Ok", "Sure", "Afraid", "Happy", "Glad", "Also", "Still"}
NAME_STOP = {"and", "from", "with", "calling", "here", "i", "my", "the", "a", "an", "at", "on", "for", "to", "please"}
SPOKEN_EMAIL = re.compile(r"([A-Za-z0-9._%+\-]+)\s+at\s+([A-Za-z0-9\-]+(?:\s+dot\s+[A-Za-z0-9\-]+)+)", re.I)
EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
PHONE = re.compile(r"(?<!\d)(\+?\d[\d\s\-().]{5,18}\d)(?!\d)")


@dataclass
class Intent:
    scheduling: bool = False
    availability: bool = False
    booking: bool = False
    day: date | None = None
    at: time | None = None
    contact: dict = field(default_factory=dict)

    @property
    def empty(self):
        return not (self.scheduling or self.day or self.at or self.contact)


def _normal(text: str) -> str:
    return " " + re.sub(r"\s+", " ", text.casefold().replace("’", "'")) + " "


def _upcoming(today: date, weekday: int, include_today: bool) -> date:
    ahead = (weekday - today.weekday()) % 7
    if ahead == 0 and not include_today:
        ahead = 7
    return today + timedelta(days=ahead)


def _month_index(token: str) -> int:
    return next(i for i, name in enumerate(MONTHS, start=1) if name.startswith(token[:3]))


def _dated(today: date, month: int, day: int) -> date | None:
    for year in (today.year, today.year + 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            return None
        if candidate >= today:
            return candidate
    return None


def parse_day(text: str, today: date) -> date | None:
    t = _normal(text)
    if match := re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", t):
        try:
            return date(*map(int, match.groups()))
        except ValueError:
            return None
    if re.search(r"\bday after tomorrow\b", t):
        return today + timedelta(days=2)
    if re.search(r"\btomorrow\b", t):
        return today + timedelta(days=1)
    if re.search(r"\btoday\b", t):
        return today
    if match := re.search(rf"\b{MONTH}\.? {ORDINAL}\b", t):
        return _dated(today, _month_index(match.group(1)), int(match.group(2)))
    if match := re.search(rf"\b{ORDINAL}(?: of)? {MONTH}\b", t):
        return _dated(today, _month_index(match.group(2)), int(match.group(1)))
    if match := re.search(r"\b(this|next|coming)?\s*(" + "|".join(WEEKDAYS) + r")\b", t):
        return _upcoming(today, WEEKDAYS.index(match.group(2)), include_today=match.group(1) == "this")
    if match := re.search(r"\bthe (\d{1,2})(?:st|nd|rd|th)\b", t):
        day = int(match.group(1))
        candidate = _dated(today, today.month, day) if day >= today.day else None
        if candidate is None:
            following = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
            candidate = _dated(following, following.month, day)
        return candidate
    return None


def parse_time(text: str) -> time | None:
    t = _normal(text).replace("a.m.", "am").replace("p.m.", "pm").replace("a. m.", "am").replace("p. m.", "pm")
    if re.search(r"\b(noon|midday)\b", t):
        return time(12)
    if match := re.search(r"\b(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)\b", t):
        hour, minute = int(match.group(1)), int(match.group(2) or 0)
        if not 1 <= hour <= 12 or minute > 59:
            return None
        hour = hour % 12 + (12 if match.group(3) == "pm" else 0)
        return time(hour, minute)
    if match := re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", t):
        return time(int(match.group(1)), int(match.group(2)))
    if match := re.search(r"\b(?:at|around|for) (\d{1,2})(?:[:.](\d{2}))?(?: o'?clock)?\b", t):
        hour, minute = int(match.group(1)), int(match.group(2) or 0)
        if not 1 <= hour <= 12 or minute > 59:
            return None
        # Business-hours reading of a bare hour; the read-back states the exact time for the caller to confirm.
        return time(hour + 12 if 1 <= hour <= 7 else hour, minute)
    return None


def parse_contact(text: str) -> dict:
    found = {}
    match = NAME.search(text)
    if match is None and (intro := INTRODUCTION.search(text)) and intro.group(1).split()[0] not in NOT_NAMES:
        match = intro
    if match:
        words = []
        for word in match.group(1).split():
            if word.casefold() in NAME_STOP:
                break
            words.append(word)
        if words:
            found["name"] = " ".join(w[:1].upper() + w[1:] for w in words)
    # Spoken form "name at example dot com": only the "at" directly before a "dot" domain becomes "@".
    spoken = SPOKEN_EMAIL.sub(lambda m: m.group(1) + "@" + re.sub(r"\s+dot\s+", ".", m.group(2), flags=re.I), text)
    if match := EMAIL.search(spoken):
        found["email"] = match.group(0).rstrip(".")
    for candidate in PHONE.findall(text):
        digits = re.sub(r"\D", "", candidate)
        if 7 <= len(digits) <= 15 and not re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", candidate.strip()):
            found["phone"] = candidate.strip()
            break
    return found


def parse(text: str, today: date) -> Intent:
    t = _normal(text)
    intent = Intent(contact=parse_contact(text))
    intent.scheduling = bool(SCHEDULING.search(t))
    intent.availability = bool(AVAILABILITY.search(t))
    intent.booking = bool(BOOKING.search(t))
    intent.day = parse_day(text, today)
    # Phone and date digits are not times; only read a time when the utterance is about scheduling or names a day.
    if intent.scheduling or intent.day or re.search(r"\b(am|pm|a\.m\.|p\.m\.|noon|o'?clock)\b", t):
        intent.at = parse_time(text)
    return intent
