from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Iterable

from .models import TagIdentity


@dataclass(frozen=True)
class TagImportResult:
    additions: tuple[TagIdentity, ...]
    duplicates: tuple[str, ...]
    not_found: tuple[str, ...]
    malformed: tuple[str, ...]


def parse_tag_identity_lines(text: str) -> tuple[list[tuple[str, str, str]], list[str]]:
    """Parse copied Aspen rows in tag, server, map order."""
    parsed: list[tuple[str, str, str]] = []
    malformed: list[str] = []
    clean_text = str(text or "").replace("\x00", "").strip()
    if clean_text.startswith("{") and clean_text.endswith("}"):
        clean_text = clean_text[1:-1]

    for raw_line in re.split(r"[\r\n]+", clean_text):
        line = raw_line.strip().strip("{}")
        if not line:
            continue
        fields = [field.strip().strip('"') for field in line.split("\t")]
        if len(fields) < 3:
            fields = [field.strip().strip('"') for field in re.split(r"\s+", line, maxsplit=2)]
        if len(fields) < 3 or not all(fields[:3]):
            malformed.append(line)
            continue
        parsed.append((fields[0], fields[1], fields[2]))
    return parsed, malformed


def resolve_tag_import(
    text: str,
    available: Iterable[TagIdentity],
    selected: Iterable[TagIdentity] = (),
) -> TagImportResult:
    parsed, malformed = parse_tag_identity_lines(text)
    index = {
        (tag.tag.casefold(), tag.server.casefold(), tag.map_name.casefold()): tag
        for tag in available
    }
    selected_keys = {
        (tag.tag.casefold(), tag.server.casefold(), tag.map_name.casefold())
        for tag in selected
    }
    additions: list[TagIdentity] = []
    duplicates: list[str] = []
    not_found: list[str] = []
    added_keys: set[tuple[str, str, str]] = set()

    for tag_name, server, map_name in parsed:
        key = (tag_name.casefold(), server.casefold(), map_name.casefold())
        display = f"{tag_name}\t{server}\t{map_name}"
        identity = index.get(key)
        if identity is None:
            not_found.append(display)
        elif key in selected_keys or key in added_keys:
            duplicates.append(display)
        else:
            additions.append(identity)
            added_keys.add(key)

    return TagImportResult(
        additions=tuple(additions),
        duplicates=tuple(duplicates),
        not_found=tuple(not_found),
        malformed=tuple(malformed),
    )
