"""Exact historian identity helpers for the bundled bridge."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


TAG_KEY_DELIMITER = "|"
TAG_KEY_ESCAPE = "\\"


@dataclass(frozen=True)
class TagIdentity:
    server: str
    map: str
    tag: str

    @property
    def key(self) -> str:
        return make_tag_key(self.server, self.map, self.tag)


def make_tag_key(server: Any, map_name: Any, tag: Any) -> str:
    return TAG_KEY_DELIMITER.join(
        _escape_key_part(_clean_part(value))
        for value in (server, map_name, tag)
    )


def parse_tag_key(value: Any) -> TagIdentity | None:
    text = str(value or "").strip()
    if not text or TAG_KEY_DELIMITER not in text:
        return None
    parts = _split_escaped_key(text)
    if len(parts) != 3 or not parts[2]:
        return None
    return TagIdentity(server=parts[0], map=parts[1], tag=parts[2])


def key_from_mapping(item: Mapping[str, Any]) -> str:
    return make_tag_key(
        item.get("server"),
        item.get("map") or item.get("map_name"),
        item.get("tag"),
    )


def display_tag_label(item: Mapping[str, Any]) -> str:
    return str(
        item.get("tag") or item.get("tagName") or item.get("id") or ""
    ).strip()


def _clean_part(value: Any) -> str:
    return str(value or "").strip()


def _escape_key_part(value: str) -> str:
    return value.replace(TAG_KEY_ESCAPE, TAG_KEY_ESCAPE * 2).replace(
        TAG_KEY_DELIMITER,
        TAG_KEY_ESCAPE + TAG_KEY_DELIMITER,
    )


def _split_escaped_key(value: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    escaped = False
    for char in value:
        if escaped:
            current.append(char)
            escaped = False
            continue
        if char == TAG_KEY_ESCAPE:
            escaped = True
            continue
        if char == TAG_KEY_DELIMITER:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    if escaped:
        current.append(TAG_KEY_ESCAPE)
    parts.append("".join(current))
    return parts
