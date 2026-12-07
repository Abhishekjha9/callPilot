"""Deterministic classification of a caller's reply to a read-back confirmation question.

The language model never decides whether a caller confirmed a consequential action. The server classifies the
caller's own transcribed words, and anything that is not a clear, unhedged "yes" is not a confirmation:

  affirmative: a short reply with an explicit agreement phrase and no negation, hedge, or question.
  negative:    an explicit refusal with no agreement phrase.
  ambiguous:   everything else (mixed signals, hedges, questions, bare acknowledgements, long replies).
"""
import re
import unicodedata
from typing import Literal

Decision = Literal["affirmative", "negative", "ambiguous"]

AFFIRMATIVE = (
    "yes", "yeah", "yep", "yup", "yes please", "correct", "that's correct", "that is correct", "that's right",
    "that is right", "confirm", "confirmed", "i confirm", "please confirm", "book it", "please book it",
    "go ahead", "please go ahead", "sounds good", "that works", "that works for me", "sure", "absolutely",
    "definitely", "perfect", "please do", "do it",
)
NEGATIVE = (
    "no", "nope", "nah", "don't", "do not", "dont", "not", "cancel", "wrong", "incorrect", "change", "different",
    "never mind", "nevermind", "stop", "wait", "hold on", "actually", "instead", "rather", "other",
)
# Words that modify a proposal rather than accept it; their presence makes a reply ambiguous.
MODIFIERS = ("but", "except", "however", "make it", "move", "earlier", "switch", "another", "unless", "only if")
HEDGES = (
    "maybe", "perhaps", "probably", "possibly", "not sure", "i think", "i guess", "i suppose", "might", "could",
    "let me", "hmm", "um", "uh", "unsure", "depends", "what", "which", "when", "how", "why", "if", "later",
    "ok", "okay", "alright", "fine", "i see", "right",
)
MAX_WORDS = 12
NEGATED = re.compile(r" (?:don't|do not|dont|not|never|no need to) (?:please )?(?:" + "|".join(
    re.escape(p) for p in sorted(AFFIRMATIVE, key=len, reverse=True)) + r")(?= )")


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold().replace("’", "'")
    return " " + re.sub(r"[^a-z0-9' ]+", " ", text).strip() + " "


def _has(text: str, phrases) -> bool:
    return any(f" {phrase} " in text for phrase in phrases)


def classify(utterance: str) -> Decision:
    raw = (utterance or "").strip()
    if not raw:
        return "ambiguous"
    text = _normalize(raw)
    words = text.split()
    # A negated agreement ("don't book it", "not correct") is a refusal, not a mixed signal.
    negated = NEGATED.sub(" ", text)
    negative = negated != text or _has(text, NEGATIVE)
    affirmative = _has(negated, AFFIRMATIVE)
    if "?" in raw or len(words) > MAX_WORDS or re.search(r"\d", raw) or _has(text, MODIFIERS):
        return "ambiguous"
    if affirmative and negative:
        return "ambiguous"
    if negative:
        return "ambiguous" if _has(text, ("not sure", "no idea", "no problem")) else "negative"
    if affirmative:
        # "That's right" contains the hedge "right"; only treat hedges as such outside an agreement phrase.
        remainder = text
        for phrase in sorted(AFFIRMATIVE, key=len, reverse=True):
            remainder = remainder.replace(f" {phrase} ", " ")
        return "ambiguous" if _has(f" {remainder.strip()} ", HEDGES) else "affirmative"
    return "ambiguous"
