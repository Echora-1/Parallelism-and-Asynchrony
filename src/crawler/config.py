import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Literal, Self

import yaml

from crawler.urls import normalize_url
from crawler.user_agents import DEFAULT_USER_AGENT, UserAgentProvider

type StorageFormat = Literal["json", "csv", "sqlite"]
type LogFormat = Literal["text", "json"]

STORAGE_FORMATS: tuple[StorageFormat, ...] = ("json", "csv", "sqlite")
SUFFIX_FORMATS: Mapping[str, StorageFormat] = {
    ".json": "json",
    ".jsonl": "json",
    ".csv": "csv",
    ".db": "sqlite",
    ".sqlite": "sqlite",
    ".sqlite3": "sqlite",
}
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
LOG_FORMATS: tuple[LogFormat, ...] = ("text", "json")
CONFIG_SUFFIXES = (".yaml", ".yml", ".json")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class CrawlSettings:
    max_pages: int = 100
    max_depth: int = 2
    max_concurrent: int = 10
    max_per_domain: int | None = None
    rate_limit: float | None = None
    per_domain_rate: bool = True
    min_delay: float = 0.0
    jitter: float = 0.0
    respect_robots: bool = False
    max_retries: int = 0
    total_timeout: float = 30.0
    connect_timeout: float = 10.0
    read_timeout: float = 10.0
    user_agent: str | tuple[str, ...] = DEFAULT_USER_AGENT

    def __post_init__(self) -> None:
        _set(self, "max_pages", _int("max_pages", self.max_pages, minimum=1))
        _set(self, "max_depth", _int("max_depth", self.max_depth, minimum=0))
        _set(self, "max_concurrent", _int("max_concurrent", self.max_concurrent, minimum=1))
        if self.max_per_domain is not None:
            _set(self, "max_per_domain", _int("max_per_domain", self.max_per_domain, minimum=1))
        if self.rate_limit is not None:
            _set(self, "rate_limit", _number("rate_limit", self.rate_limit, positive=True))
        _set(self, "per_domain_rate", _bool("per_domain_rate", self.per_domain_rate))
        _set(self, "min_delay", _number("min_delay", self.min_delay))
        _set(self, "jitter", _number("jitter", self.jitter))
        _set(self, "respect_robots", _bool("respect_robots", self.respect_robots))
        _set(self, "max_retries", _int("max_retries", self.max_retries, minimum=0))
        for name in ("total_timeout", "connect_timeout", "read_timeout"):
            _set(self, name, _number(name, getattr(self, name), positive=True))
        _set(self, "user_agent", _user_agent(self.user_agent))


@dataclass(frozen=True, slots=True)
class FilterSettings:
    same_domain_only: bool = False
    include_patterns: tuple[str, ...] = ()
    exclude_patterns: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _set(self, "same_domain_only", _bool("same_domain_only", self.same_domain_only))
        for name in ("include_patterns", "exclude_patterns"):
            patterns = _str_tuple(name, getattr(self, name))
            for pattern in patterns:
                try:
                    re.compile(pattern)
                except re.error as e:
                    raise ConfigError(f"{name}: invalid regex {pattern!r}: {e}") from e
            _set(self, name, patterns)


@dataclass(frozen=True, slots=True)
class StorageSettings:
    path: Path | None = None
    format: StorageFormat | None = None
    batch_size: int = 100

    def __post_init__(self) -> None:
        _set(self, "batch_size", _int("batch_size", self.batch_size, minimum=1))
        path = _optional_path("path", self.path)
        _set(self, "path", path)
        if self.format is not None and self.format not in STORAGE_FORMATS:
            raise ConfigError(f"format must be one of {STORAGE_FORMATS}, got {self.format!r}")
        if path is None:
            if self.format is not None:
                raise ConfigError("format is set but path is missing")
            return
        if self.format is None:
            _set(self, "format", _format_from_suffix(path))

    @property
    def enabled(self) -> bool:
        return self.path is not None


@dataclass(frozen=True, slots=True)
class LoggingSettings:
    level: str = "INFO"
    file: Path | None = None
    file_level: str = "DEBUG"
    file_format: LogFormat = "text"
    max_bytes: int = 5 * 1024 * 1024
    backup_count: int = 3

    def __post_init__(self) -> None:
        _set(self, "level", _log_level("level", self.level))
        _set(self, "file_level", _log_level("file_level", self.file_level))
        if self.file_format not in LOG_FORMATS:
            raise ConfigError(f"file_format must be one of {LOG_FORMATS}, got {self.file_format!r}")
        _set(self, "file", _optional_path("file", self.file))
        _set(self, "max_bytes", _int("max_bytes", self.max_bytes, minimum=1))
        _set(self, "backup_count", _int("backup_count", self.backup_count, minimum=0))


_SECTIONS: Mapping[str, type[Any]] = {
    "crawl": CrawlSettings,
    "filters": FilterSettings,
    "storage": StorageSettings,
    "logging": LoggingSettings,
}


@dataclass(frozen=True, slots=True)
class CrawlerConfig:
    start_urls: tuple[str, ...] = ()
    sitemaps: tuple[str, ...] = ()
    crawl: CrawlSettings = field(default_factory=CrawlSettings)
    filters: FilterSettings = field(default_factory=FilterSettings)
    storage: StorageSettings = field(default_factory=StorageSettings)
    logging: LoggingSettings = field(default_factory=LoggingSettings)

    def __post_init__(self) -> None:
        _set(self, "start_urls", _url_tuple("start_urls", self.start_urls))
        _set(self, "sitemaps", _url_tuple("sitemaps", self.sitemaps))
        for name, section_cls in _SECTIONS.items():
            if not isinstance(getattr(self, name), section_cls):
                raise ConfigError(f"{name} must be a {section_cls.__name__}")

    @classmethod
    def from_file(cls, path: str | Path) -> Self:
        path = Path(path)
        data = _load_mapping(path)
        try:
            config = cls.from_dict(data)
        except ConfigError as e:
            raise ConfigError(f"{path}: {e}") from e
        # Paths inside a config file are relative to that file, not to the cwd the
        # crawler happens to be started from.
        return config._resolve_paths(path.parent)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        _reject_unknown_keys(cls, data, section="")
        kwargs = dict(data)
        for name, section_cls in _SECTIONS.items():
            if name in kwargs:
                kwargs[name] = _build_section(section_cls, name, kwargs[name])
        return cls(**kwargs)

    def with_overrides(
        self,
        *,
        start_urls: Sequence[str] | None = None,
        sitemaps: Sequence[str] | None = None,
        max_pages: int | None = None,
        max_depth: int | None = None,
        output: str | Path | None = None,
        respect_robots: bool | None = None,
        rate_limit: float | None = None,
        log_level: str | None = None,
    ) -> Self:
        crawl_changes = {
            name: value
            for name, value in (
                ("max_pages", max_pages),
                ("max_depth", max_depth),
                ("respect_robots", respect_robots),
                ("rate_limit", rate_limit),
            )
            if value is not None
        }
        config = self
        if crawl_changes:
            crawl = _prefixed("crawl", replace, config.crawl, **crawl_changes)
            config = replace(config, crawl=crawl)
        if start_urls is not None:
            config = replace(config, start_urls=tuple(start_urls))
        if sitemaps is not None:
            config = replace(config, sitemaps=tuple(sitemaps))
        if log_level is not None:
            log = _prefixed("logging", replace, config.logging, level=log_level)
            config = replace(config, logging=log)
        if output is not None:
            # The format is re-inferred from the new extension: keeping the file's
            # "format: json" for "--output results.csv" would write JSON into a .csv.
            storage = _prefixed(
                "storage", StorageSettings, path=output, batch_size=config.storage.batch_size
            )
            config = replace(config, storage=storage)
        return config

    def _resolve_paths(self, base: Path) -> Self:
        storage, log = self.storage, self.logging
        if storage.path is not None and not storage.path.is_absolute():
            storage = replace(storage, path=base / storage.path)
        if log.file is not None and not log.file.is_absolute():
            log = replace(log, file=base / log.file)
        return replace(self, storage=storage, logging=log)


def _load_mapping(path: Path) -> dict[str, Any]:
    suffix = path.suffix.lower()
    if suffix not in CONFIG_SUFFIXES:
        raise ConfigError(f"{path}: unsupported extension, expected one of {CONFIG_SUFFIXES}")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise ConfigError(f"cannot read config {path}: {e.strerror or e}") from e

    try:
        data = json.loads(text) if suffix == ".json" else yaml.safe_load(text)
    except (json.JSONDecodeError, yaml.YAMLError) as e:
        raise ConfigError(f"{path}: invalid {suffix.lstrip('.').upper()}: {e}") from e

    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top level must be a mapping, got {type(data).__name__}")
    return data


def _build_section(section_cls: type[Any], name: str, value: object) -> object:
    # "crawl:" with nothing under it is None in YAML: treat it as an empty section.
    if value is None:
        value = {}
    if not isinstance(value, Mapping):
        raise ConfigError(f"{name} must be a mapping, got {type(value).__name__}")
    _reject_unknown_keys(section_cls, value, section=name)
    return _prefixed(name, section_cls, **value)


def _prefixed[T](section: str, build: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    try:
        return build(*args, **kwargs)
    except ConfigError as e:
        raise ConfigError(f"{section}.{e}") from e


def _reject_unknown_keys(cls: type[Any], data: Mapping[Any, Any], *, section: str) -> None:
    known = {f.name for f in fields(cls)}
    unknown = [key for key in data if key not in known]
    if unknown:
        where = f" in {section!r}" if section else ""
        raise ConfigError(
            f"unknown key(s){where}: {', '.join(map(repr, unknown))}; "
            f"expected: {', '.join(sorted(known))}"
        )


def _set(obj: object, name: str, value: object) -> None:
    # Frozen dataclasses forbid normal assignment; __post_init__ is the one place
    # where normalizing a field (list -> tuple, str -> Path) is still legitimate.
    object.__setattr__(obj, name, value)


def _int(name: str, value: object, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{name} must be an integer, got {value!r}")
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {value}")
    return value


def _number(name: str, value: object, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ConfigError(f"{name} must be a number, got {value!r}")
    if not math.isfinite(value) or value < 0 or (positive and value == 0):
        bound = "> 0" if positive else ">= 0"
        raise ConfigError(f"{name} must be a finite number {bound}, got {value!r}")
    return float(value)


def _bool(name: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{name} must be true or false, got {value!r}")
    return value


def _str_tuple(name: str, value: object) -> tuple[str, ...]:
    # A bare string is iterable too: without this check "https://a.com" would become
    # a tuple of single characters.
    if isinstance(value, str) or not isinstance(value, list | tuple):
        raise ConfigError(f"{name} must be a list of strings, got {value!r}")
    for item in value:
        if not isinstance(item, str):
            raise ConfigError(f"{name} must contain only strings, got {item!r}")
    return tuple(value)


def _url_tuple(name: str, value: object) -> tuple[str, ...]:
    urls = []
    for raw in _str_tuple(name, value):
        url = normalize_url(raw)
        if url is None:
            raise ConfigError(f"{name}: not an absolute http(s) URL: {raw!r}")
        urls.append(url)
    return tuple(urls)


def _optional_path(name: str, value: object) -> Path | None:
    if value is None or isinstance(value, Path):
        return value
    if isinstance(value, str) and value.strip():
        return Path(value)
    raise ConfigError(f"{name} must be a non-empty path, got {value!r}")


def _format_from_suffix(path: Path) -> StorageFormat:
    try:
        return SUFFIX_FORMATS[path.suffix.lower()]
    except KeyError:
        raise ConfigError(
            f"path: cannot infer storage format from {path.name!r}; set format explicitly "
            f"or use one of: {', '.join(SUFFIX_FORMATS)}"
        ) from None


def _log_level(name: str, value: object) -> str:
    if not isinstance(value, str) or value.upper() not in LOG_LEVELS:
        raise ConfigError(f"{name} must be one of {LOG_LEVELS}, got {value!r}")
    return value.upper()


def _user_agent(value: object) -> str | tuple[str, ...]:
    agents: str | tuple[str, ...] = (
        value if isinstance(value, str) else _str_tuple("user_agent", value)
    )
    try:
        UserAgentProvider(agents)
    except ValueError as e:
        raise ConfigError(f"user_agent: {e}") from e
    return agents
