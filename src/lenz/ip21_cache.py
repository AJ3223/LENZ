from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Iterator, Iterable
from uuid import uuid4

from .config import PROJECT_ROOT
from .models import TagIdentity, historian_map_is_numeric


CATALOG_CACHE_FORMAT = "lenz-ip21-catalog-cache"
CATALOG_CACHE_VERSION = 1
CATALOG_CACHE_PATH_ENV = "LENZ_IP21_CATALOG_CACHE"
CATALOG_CACHE_SECONDS_ENV = "LENZ_IP21_CATALOG_CACHE_SECONDS"
VALIDATION_CACHE_SECONDS_ENV = "LENZ_IP21_VALIDATION_CACHE_SECONDS"
DEFAULT_CATALOG_CACHE_SECONDS = 15 * 60
DEFAULT_VALIDATION_CACHE_SECONDS = 5 * 60
MAX_STALE_CATALOG_SECONDS = 30 * 24 * 60 * 60
MAX_CACHED_TAGS = 250_000
MAX_CACHE_BYTES = 100 * 1024 * 1024
CATALOG_REFRESH_LEASE_SECONDS = 4 * 60
DEFAULT_SERVER = "ExampleHistorian"


@dataclass(frozen=True)
class CatalogCacheSnapshot:
    server: str
    generated_at: datetime
    validated_at: datetime | None
    tags: tuple[TagIdentity, ...]


def catalog_cache_path() -> Path:
    configured = os.environ.get(CATALOG_CACHE_PATH_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    return PROJECT_ROOT / ".tmp" / "ip21_catalog_cache.json"


def catalog_refresh_lock_path(*, path: Path | None = None) -> Path:
    source = path or catalog_cache_path()
    return source.with_name(f"{source.name}.refresh.lock")


def _lock_is_stale(path: Path, *, now: datetime | None = None) -> bool:
    try:
        modified_at = path.stat().st_mtime
    except OSError:
        return False
    current = _aware_utc(now or datetime.now(timezone.utc)).timestamp()
    return current - modified_at > CATALOG_REFRESH_LEASE_SECONDS


def catalog_refresh_in_progress(*, path: Path | None = None) -> bool:
    lock_path = catalog_refresh_lock_path(path=path)
    return lock_path.exists() and not _lock_is_stale(lock_path)


@contextmanager
def catalog_refresh_lease(
    *,
    path: Path | None = None,
    now: datetime | None = None,
) -> Iterator[bool]:
    """Yield whether this process owns the cross-process catalog refresh."""
    lock_path = catalog_refresh_lock_path(path=path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    token = uuid4().hex
    payload = json.dumps(
        {
            "pid": os.getpid(),
            "created_at": _aware_utc(
                now or datetime.now(timezone.utc)
            ).isoformat(),
            "token": token,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    acquired = False
    for attempt in range(2):
        try:
            descriptor = os.open(
                lock_path,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            )
        except FileExistsError:
            if attempt == 0 and _lock_is_stale(lock_path, now=now):
                try:
                    lock_path.unlink()
                except OSError:
                    pass
                continue
            break
        except OSError:
            break
        try:
            os.write(descriptor, payload)
        finally:
            os.close(descriptor)
        acquired = True
        break
    try:
        yield acquired
    finally:
        if acquired:
            try:
                owner = json.loads(lock_path.read_text(encoding="utf-8"))
                if owner.get("token") == token:
                    lock_path.unlink()
            except (OSError, ValueError, AttributeError, json.JSONDecodeError):
                pass


def current_server() -> str:
    return (
        os.environ.get("LENZ_IP21_SERVER", DEFAULT_SERVER).strip()
        or DEFAULT_SERVER
    )


def _cache_seconds(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        return default
    return min(max(value, 30), 86_400)


def catalog_cache_seconds() -> int:
    return _cache_seconds(
        CATALOG_CACHE_SECONDS_ENV,
        DEFAULT_CATALOG_CACHE_SECONDS,
    )


def validation_cache_seconds() -> int:
    return _cache_seconds(
        VALIDATION_CACHE_SECONDS_ENV,
        DEFAULT_VALIDATION_CACHE_SECONDS,
    )


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _timestamp(payload: object) -> datetime:
    parsed = datetime.fromisoformat(str(payload))
    if parsed.tzinfo is None:
        raise ValueError("A cache timestamp has no timezone.")
    return parsed.astimezone(timezone.utc)


def _age_seconds(value: datetime, now: datetime) -> float:
    return (_aware_utc(now) - _aware_utc(value)).total_seconds()


def _identity_from_dict(payload: object) -> TagIdentity:
    if not isinstance(payload, dict):
        raise ValueError("A cached tag identity is invalid.")
    tag = str(payload.get("tag", "")).strip()
    server = str(payload.get("server", "")).strip()
    map_name = str(payload.get("map_name", "")).strip()
    if not all((tag, server, map_name)):
        raise ValueError("A cached tag identity is incomplete.")
    return TagIdentity(
        tag=tag,
        server=server,
        map_name=map_name,
        area=str(payload.get("area", "")),
        description=str(payload.get("description", "")),
        units=str(payload.get("units", "")),
        source_kind="historian",
        import_id="",
        numeric=historian_map_is_numeric(map_name),
    )


def _normalized_tags(
    tags: Iterable[TagIdentity],
) -> tuple[TagIdentity, ...]:
    result: list[TagIdentity] = []
    seen: set[tuple[str, str, str]] = set()
    for identity in tags:
        if not all(identity.key) or identity.key in seen:
            continue
        result.append(
            TagIdentity(
                tag=identity.tag,
                server=identity.server,
                map_name=identity.map_name,
                area=identity.area,
                description=identity.description,
                units=identity.units,
                source_kind="historian",
                import_id="",
                numeric=historian_map_is_numeric(identity.map_name),
            )
        )
        seen.add(identity.key)
        if len(result) > MAX_CACHED_TAGS:
            raise ValueError(
                f"The IP.21 catalog exceeds the {MAX_CACHED_TAGS:,}-tag "
                "cache limit."
            )
    if not result:
        raise ValueError("The IP.21 catalog did not contain any usable tags.")
    return tuple(
        sorted(
            result,
            key=lambda item: (
                item.tag.casefold(),
                item.server.casefold(),
                item.map_name.casefold(),
            ),
        )
    )


def read_catalog_cache(
    *,
    path: Path | None = None,
    server: str | None = None,
    now: datetime | None = None,
    require_fresh: bool = True,
    max_age_seconds: int | None = None,
) -> CatalogCacheSnapshot | None:
    source = path or catalog_cache_path()
    expected_server = (server or current_server()).casefold()
    try:
        if (
            not source.exists()
            or source.stat().st_size > MAX_CACHE_BYTES
        ):
            return None
        payload = json.loads(source.read_text(encoding="utf-8"))
        if (
            not isinstance(payload, dict)
            or payload.get("format") != CATALOG_CACHE_FORMAT
            or payload.get("version") != CATALOG_CACHE_VERSION
        ):
            return None
        cached_server = str(payload.get("server", "")).strip()
        if not cached_server or cached_server.casefold() != expected_server:
            return None
        generated_at = _timestamp(payload.get("generated_at"))
        validation_payload = payload.get("validated_at")
        validated_at = (
            None
            if not validation_payload
            else _timestamp(validation_payload)
        )
        raw_tags = payload.get("tags")
        if not isinstance(raw_tags, list) or len(raw_tags) > MAX_CACHED_TAGS:
            return None
        tags = _normalized_tags(
            _identity_from_dict(item)
            for item in raw_tags
        )
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None
    current = _aware_utc(now or datetime.now(timezone.utc))
    age = _age_seconds(generated_at, current)
    if age < -300:
        return None
    allowed_age = (
        catalog_cache_seconds()
        if max_age_seconds is None
        else max(0, int(max_age_seconds))
    )
    if require_fresh and age > allowed_age:
        return None
    if not require_fresh and age > MAX_STALE_CATALOG_SECONDS:
        return None
    return CatalogCacheSnapshot(
        server=cached_server,
        generated_at=generated_at,
        validated_at=validated_at,
        tags=tags,
    )


def _write_snapshot(
    snapshot: CatalogCacheSnapshot,
    *,
    path: Path | None = None,
) -> Path:
    destination = path or catalog_cache_path()
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "format": CATALOG_CACHE_FORMAT,
        "version": CATALOG_CACHE_VERSION,
        "server": snapshot.server,
        "generated_at": _aware_utc(snapshot.generated_at).isoformat(),
        "validated_at": (
            ""
            if snapshot.validated_at is None
            else _aware_utc(snapshot.validated_at).isoformat()
        ),
        "tags": [asdict(identity) for identity in snapshot.tags],
    }
    temporary = destination.with_name(
        f".{destination.name}.{uuid4().hex}.tmp"
    )
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        temporary.replace(destination)
    finally:
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass
    return destination


def write_catalog_cache(
    tags: Iterable[TagIdentity],
    *,
    path: Path | None = None,
    server: str | None = None,
    now: datetime | None = None,
    validated: bool = False,
) -> CatalogCacheSnapshot:
    generated_at = _aware_utc(now or datetime.now(timezone.utc))
    snapshot = CatalogCacheSnapshot(
        server=(server or current_server()).strip() or DEFAULT_SERVER,
        generated_at=generated_at,
        validated_at=generated_at if validated else None,
        tags=_normalized_tags(tags),
    )
    _write_snapshot(snapshot, path=path)
    return snapshot


def mark_catalog_validated(
    *,
    path: Path | None = None,
    server: str | None = None,
    now: datetime | None = None,
) -> bool:
    with catalog_refresh_lease(path=path, now=now) as acquired:
        if not acquired:
            return False
        snapshot = read_catalog_cache(
            path=path,
            server=server,
            now=now,
            require_fresh=False,
        )
        if snapshot is None:
            return False
        updated = CatalogCacheSnapshot(
            server=snapshot.server,
            generated_at=snapshot.generated_at,
            validated_at=_aware_utc(now or datetime.now(timezone.utc)),
            tags=snapshot.tags,
        )
        _write_snapshot(updated, path=path)
        return True


def validation_is_fresh(
    *,
    path: Path | None = None,
    server: str | None = None,
    now: datetime | None = None,
) -> bool:
    snapshot = read_catalog_cache(
        path=path,
        server=server,
        now=now,
        require_fresh=True,
    )
    if snapshot is None or snapshot.validated_at is None:
        return False
    current = _aware_utc(now or datetime.now(timezone.utc))
    age = _age_seconds(snapshot.validated_at, current)
    return -300 <= age <= validation_cache_seconds()
