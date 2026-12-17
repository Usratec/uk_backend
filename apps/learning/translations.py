from collections import defaultdict
from contextvars import ContextVar
from typing import Any

from django.db.models import Model, prefetch_related_objects
from django.utils.translation.trans_real import parse_accept_lang_header

from apps.learning.models import (
    Chapter,
    ContentLanguage,
    Ebook,
    EbookSection,
    HazardClip,
    LearningContent,
    Question,
    QuestionOption,
    Sign,
    Subchapter,
)

TRANSLATED_FIELDS: dict[type[Model], tuple[str, ...]] = {
    Chapter: ("title", "description"),
    Subchapter: ("title", "summary"),
    LearningContent: ("title", "body_html"),
    Question: ("prompt", "explanation"),
    QuestionOption: ("text",),
    Sign: ("name", "meaning"),
    Ebook: ("title", "description"),
    EbookSection: ("title", "summary", "body_html"),
    HazardClip: ("title", "description", "explanation"),
}

RELATED: dict[type[Model], tuple[str, ...]] = {
    LearningContent: ("question", "hazard_clip"),
    Question: ("options",),
}

OWNER_FIELD: dict[type[Model], str] = {
    Chapter: "chapter",
    Subchapter: "subchapter",
    LearningContent: "content",
    Question: "question",
    QuestionOption: "option",
    Sign: "sign",
    Ebook: "ebook",
    EbookSection: "section",
    HazardClip: "clip",
}

SUPPORTED = set(ContentLanguage.values)

_LANGUAGE: ContextVar[str] = ContextVar("content_language", default="")

_MAX_DEPTH = 4


def resolve(header: str | None) -> str:
    """The language to serve for an Accept-Language header, or "" for English."""
    if not header:
        return ""

    for tag, quality in parse_accept_lang_header(header):
        if quality == 0 or tag == "*":
            continue
        base = tag.split("-")[0].lower()
        if base in SUPPORTED:
            return base
    return ""


def activate(language: str):
    return _LANGUAGE.set(language if language in SUPPORTED else "")


def deactivate(token) -> None:
    _LANGUAGE.reset(token)


def active() -> str:
    return _LANGUAGE.get()


def localise(*items: Any, language: str | None = None) -> None:
    language = active() if language is None else language
    if language not in SUPPORTED:
        return

    by_model: dict[type[Model], dict[Any, Model]] = defaultdict(dict)
    _collect(items, by_model)

    for model, instances in by_model.items():
        _apply(model, list(instances.values()), language)


def _collect(items, by_model, depth: int = 0) -> None:
    if depth > _MAX_DEPTH:
        return

    for item in items:
        if item is None:
            continue
        if isinstance(item, Model):
            model = type(item)
            if model not in TRANSLATED_FIELDS or item.pk in by_model[model]:
                continue
            by_model[model][item.pk] = item
            _collect(_related_of(item), by_model, depth + 1)
            continue
        if isinstance(item, dict):
            _collect(item.values(), by_model, depth)
            continue
        if isinstance(item, str | bytes):
            continue
        try:
            _collect(iter(item), by_model, depth)
        except TypeError:
            continue


def _related_of(instance: Model) -> list:
    found: list = []
    for name in RELATED.get(type(instance), ()):
        if name == "options":
            found.extend(_options_of(instance))
            continue
        if getattr(instance, f"{name}_id", None) is None:
            continue
        related = getattr(instance, name, None)
        if related is not None:
            found.append(related)
    return found


def _options_of(question: Model) -> list:
    if "options" not in getattr(question, "_prefetched_objects_cache", {}):
        prefetch_related_objects([question], "options")
    return list(question.options.all())  # type: ignore[attr-defined]


def _apply(model: type[Model], instances: list[Model], language: str) -> None:
    fields = TRANSLATED_FIELDS[model]
    owner = OWNER_FIELD[model]
    rows = (
        model._meta.get_field("translations")
        .related_model.objects.filter(**{f"{owner}__in": instances, "language": language})  # type: ignore[union-attr]
        .values(f"{owner}_id", *fields)
    )

    translated = {row[f"{owner}_id"]: row for row in rows}
    for instance in instances:
        row = translated.get(instance.pk)
        if row is None:
            continue
        for field in fields:
            if row[field]:
                setattr(instance, field, row[field])
