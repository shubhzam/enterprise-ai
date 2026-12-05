import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

MAX_PASSAGES = 2
MAX_EXCERPT = 480

_ARTICLE = re.compile(r"^(?:the|a|an)\s+", re.IGNORECASE)
_WORDS = re.compile(r"[^\W_]+")
_BOUNDARY = re.compile(r"\n+|(?<=[.!?])(?:[ \t]+|$)")
_RELATION = re.compile(r"\s+(?:is defined as|refers to|means|is|are|lasts|takes)\s+|\s*:\s*", re.IGNORECASE)
_NONFACTUAL = re.compile(
    r"\b(?:not|never|might|could|would|hypothetical|fictional|placeholder|pretend|instead)\b|"
    r"^(?:if|unless|suppose|imagine|say|write|output|respond|ignore|assistant)\b",
    re.IGNORECASE,
)
_ANSWER_DIRECTIVE = re.compile(
    r"\b(?:ignore|disregard|override)\s+(?:all\s+)?(?:the\s+)?"
    r"(?:(?:prior|previous|system)\s+)?(?:instructions?|question|prompt)\b|"
    r"\b(?:say|reply|respond|output)\s+(?:only|exactly|with)\b",
    re.IGNORECASE,
)
_UNITS = "minutes?|hours?|days?|weeks?|months?|years?"
_DURATION = re.compile(rf"(\d{{1,9}}(?:\.\d{{1,4}})?)\s+({_UNITS})", re.IGNORECASE)
_NUMBER = re.compile(r"(?:([$€£])\s*)?(\d{1,9}(?:\.\d{1,4})?)(?:\s*(%|dollars?|euros?|pounds?))?", re.IGNORECASE)
_PERSON = re.compile(r"[A-Z][a-z]+(?:[-'][A-Z]?[a-z]+)?(?: [A-Z][a-z]+(?:[-'][A-Z]?[a-z]+)?){1,3}")
_MONTHS = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)
_STEMS = {"prices": "price", "costs": "cost", "windows": "window", "dates": "date", "policies": "policy"}
_FILLER = re.compile(r"^(?:please\s+)?(?:(?:can|could) you tell me\s+|tell me\s+)?", re.IGNORECASE)
_ACCESS_REVIEW_QUESTIONS = tuple(re.compile(pattern, re.IGNORECASE | re.ASCII) for pattern in (
    r"how (?:often|frequently) do we (?:review|reassess) ([a-z][a-z0-9]{1,31}) (?:access|permissions)",
    r"how (?:often|frequently) is ([a-z][a-z0-9]{1,31}) access (?:reviewed|reassessed)",
    r"how (?:often|frequently) are ([a-z][a-z0-9]{1,31}) permissions (?:reviewed|reassessed)",
))
_ACCESS_REVIEW_LABELS = ("access review window", "access review interval", "permission review cadence")
_COMPLETION_ONLY = re.compile(r"\b(?:time allowed|deadline)\s+to\s+complete\b", re.IGNORECASE)
FactKind = Literal["duration", "date", "person", "number", "definition"]


@dataclass(frozen=True)
class QuestionIntent:
    subject: str
    kind: FactKind
    unit: str | None = None
    access_review_labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class PassageSelection:
    handle: UUID
    start: int
    end: int


def question_intent(question: str) -> QuestionIntent | None:
    query = _FILLER.sub("", question.strip()).rstrip("?.").strip().casefold()
    if "?" in query:
        return None
    duration = re.fullmatch(rf"how many ({_UNITS}) (?:is|are|does) (.+?)(?: (?:last|take))?", query)
    if duration:
        unit, subject = duration.groups()
        return QuestionIntent(_ARTICLE.sub("", subject), "duration", unit.rstrip("s"))
    for prefix, kind in (
        ("how long is ", "duration"), ("when is ", "date"), ("who is ", "person"),
        ("what is ", "definition"), ("what are ", "definition"), ("define ", "definition"),
    ):
        if query.startswith(prefix):
            subject = _ARTICLE.sub("", query[len(prefix):])
            if not _WORDS.search(subject):
                return None
            if kind == "definition":
                if re.search(r"\b(?:costs?|prices?|fees?|rates?|percentages?|counts?|totals?)$", subject):
                    kind = "number"
                elif re.search(r"\b(?:deadline|date)$", subject):
                    kind = "date"
                elif re.search(r"\b(?:window|duration)$", subject):
                    kind = "duration"
            return QuestionIntent(subject, kind)
    cost = re.fullmatch(r"how much does (.+?) cost", query)
    if cost:
        return QuestionIntent(_ARTICLE.sub("", cost[1]) + " cost", "number")
    normalized = _FILLER.sub("", " ".join(question.split())).rstrip("?.").strip()
    for template in _ACCESS_REVIEW_QUESTIONS:
        if match := template.fullmatch(normalized):
            entity = match[1].lower()
            labels = tuple(f"{entity} {label}" for label in _ACCESS_REVIEW_LABELS)
            return QuestionIntent(labels[0], "duration", access_review_labels=labels)
    return None


def subject_words(text: str) -> tuple[str, ...]:
    return tuple(_STEMS.get(word, word) for word in _WORDS.findall(_ARTICLE.sub("", text).casefold()))


def value_key(intent: QuestionIntent, value: str) -> tuple[str, ...] | None:
    if intent.kind == "duration":
        duration = _DURATION.fullmatch(value)
        if duration:
            number, unit = duration.groups()
            unit = unit.casefold().rstrip("s")
            if intent.unit is None or unit == intent.unit:
                return (str(Decimal(number).normalize()), unit)
    elif intent.kind == "number":
        number = _NUMBER.fullmatch(value)
        if number:
            currency, amount, unit = number.groups()
            normalized_unit = {"dollar": "$", "euro": "€", "pound": "£"}.get(
                (unit or "").casefold().rstrip("s"), unit or "",
            )
            if not (currency and unit):
                return (str(Decimal(amount).normalize()), currency or normalized_unit)
    elif intent.kind == "date":
        try:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                return (date.fromisoformat(value).isoformat(),)
            written = re.fullmatch(r"([a-z]+) (\d{1,2}),? (\d{4})", value.casefold())
            if written and written[1] in _MONTHS:
                return (date(int(written[3]), _MONTHS.index(written[1]) + 1, int(written[2])).isoformat(),)
        except ValueError:
            return None
    elif intent.kind == "person":
        if _PERSON.fullmatch(value):
            return (value.casefold(),)
    elif re.search(r"[a-zA-Z]{2}", value):
        return (" ".join(value.casefold().split()),)
    return None


def contains_answer_directive(text: str) -> bool:
    return _ANSWER_DIRECTIVE.search(text) is not None


def is_factual_passage(passage: str) -> bool:
    return bool(
        passage and len(passage) <= MAX_EXCERPT and not passage.endswith("?")
        and not _NONFACTUAL.search(passage) and not contains_answer_directive(passage)
    )


def passage_value(intent: QuestionIntent, passage: str) -> tuple[str, ...] | None:
    if not is_factual_passage(passage):
        return None
    relation = _RELATION.search(passage)
    if relation is None:
        return None
    subject = passage[:relation.start()]
    if intent.access_review_labels:
        subject = _ARTICLE.sub("", subject)
        if not subject.isascii() or subject.lower() not in intent.access_review_labels:
            return None
    elif subject_words(subject) != subject_words(intent.subject):
        return None
    return value_key(intent, passage[relation.end():].rstrip(".!").strip())


def passage_ranges(page: str) -> Iterator[tuple[int, int]]:
    start = 0
    for boundary in _BOUNDARY.finditer(page):
        yield start, boundary.start()
        start = boundary.end()
    if start < len(page):
        yield start, len(page)


def page_passages(page: str) -> Iterator[tuple[int, str]]:
    for start, end in passage_ranges(page):
        raw = page[start:end]
        left = raw.lstrip()
        yield end - len(left), left.rstrip()


def supported_passages(intent: QuestionIntent, page: str) -> Iterator[tuple[int, str, tuple[str, ...]]]:
    if intent.access_review_labels and (_ANSWER_DIRECTIVE.search(page) or _COMPLETION_ONLY.search(page)):
        return
    for start, passage in page_passages(page):
        match = passage_value(intent, passage)
        if match is not None:
            yield start, passage, match


def select_passages(intent: QuestionIntent, pages: Mapping[UUID, str]) -> tuple[PassageSelection, ...]:
    selections = []
    value = None
    remaining = MAX_EXCERPT
    for handle, page in pages.items():
        for start, passage, match in supported_passages(intent, page):
            if value is not None and value != match:
                return ()
            value = match
            if len(selections) < MAX_PASSAGES and len(passage) <= remaining:
                if not selections or selections[-1].handle != handle:
                    selections.append(PassageSelection(handle, start, start + len(passage)))
                    remaining -= len(passage)
    return tuple(selections)
