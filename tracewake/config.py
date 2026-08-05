from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from .events import AnyEvent

RecordMode = Literal["once", "none", "all"]
RECORD_MODES: tuple[RecordMode, ...] = ("once", "none", "all")

DEFAULT_FILTER_HEADERS = (
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "api-key",
    "cookie",
    "set-cookie",
)

# Deliberately narrow. Every value read from a variable matching one of these is
# replaced wherever it appears in the log, so a pattern broad enough to catch a
# non-secret (a region, a hostname) would rewrite unrelated text that happens to
# contain it.
DEFAULT_FILTER_ENV = (
    "*_API_KEY",
    "*_SECRET",
    "*_SECRET_KEY",
    "*_TOKEN",
    "*_PASSWORD",
    "*_PASSWD",
    "*_CREDENTIALS",
)


@dataclass(frozen=True)
class Config:
    redact: bool = True
    filter_headers: tuple[str, ...] = DEFAULT_FILTER_HEADERS
    filter_env: tuple[str, ...] = DEFAULT_FILTER_ENV
    filter_values: tuple[str, ...] = ()
    filter_paths: bool = True
    before_record: Callable[[AnyEvent], AnyEvent | None] | None = None
    stale_after_days: float | None = 30.0
    require_hash_seed: bool = True
    patch_environment: bool = True
    strict_endpoint: bool = False

    def __post_init__(self) -> None:
        for field in ("filter_headers", "filter_env", "filter_values"):
            object.__setattr__(self, field, tuple(getattr(self, field)))

_default = Config()


def configure(**overrides: Any) -> Config:
    """Set the process-wide default configuration and return it."""
    global _default
    known = {f for f in Config.__dataclass_fields__}
    unknown = set(overrides) - known
    if unknown:
        raise TypeError(
            f"unknown configuration option(s) {', '.join(sorted(unknown))}. "
            f"Valid options are {', '.join(sorted(known))}."
        )
    _default = replace(_default, **overrides)
    return _default


def current_config() -> Config:
    return _default


def resolve(config: Config | None, overrides: dict[str, Any]) -> Config:
    base = config if config is not None else _default
    supplied = {k: v for k, v in overrides.items() if v is not None}
    return replace(base, **supplied) if supplied else base
