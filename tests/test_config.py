import json
from pathlib import Path
from typing import Any

import pytest

from crawler.config import (
    ConfigError,
    CrawlerConfig,
    CrawlSettings,
    FilterSettings,
    LoggingSettings,
    StorageSettings,
)

ROOT = Path(__file__).resolve().parent.parent

FULL: dict[str, Any] = {
    "start_urls": ["https://example.com/"],
    "sitemaps": ["https://example.com/sitemap.xml"],
    "crawl": {"max_pages": 50, "max_depth": 3, "rate_limit": 2, "respect_robots": True},
    "filters": {"same_domain_only": True, "exclude_patterns": [r"\.pdf$"]},
    "storage": {"path": "out/results.csv", "batch_size": 10},
    "logging": {"level": "debug", "file": "logs/crawler.log"},
}


def write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_defaults() -> None:
    config = CrawlerConfig()

    assert config.start_urls == ()
    assert config.crawl == CrawlSettings()
    assert config.crawl.max_pages == 100
    assert config.crawl.rate_limit is None
    assert not config.storage.enabled
    assert config.logging.level == "INFO"


def test_from_dict_builds_sections_and_normalizes() -> None:
    config = CrawlerConfig.from_dict(FULL)

    assert config.start_urls == ("https://example.com/",)
    assert config.crawl.max_pages == 50
    assert config.crawl.rate_limit == 2.0
    assert isinstance(config.crawl.rate_limit, float)
    assert config.filters.exclude_patterns == (r"\.pdf$",)
    assert config.storage.path == Path("out/results.csv")
    assert config.storage.format == "csv"
    assert config.logging.level == "DEBUG"


def test_yaml_and_json_give_the_same_config(tmp_path: Path) -> None:
    yaml_text = """
start_urls:
  - https://example.com/
sitemaps: [https://example.com/sitemap.xml]
crawl:
  max_pages: 50
  max_depth: 3
  rate_limit: 2
  respect_robots: true
filters:
  same_domain_only: true
  exclude_patterns: ['\\.pdf$']
storage:
  path: out/results.csv
  batch_size: 10
logging:
  level: debug
  file: logs/crawler.log
"""
    from_yaml = CrawlerConfig.from_file(write(tmp_path, "c.yaml", yaml_text))
    from_json = CrawlerConfig.from_file(write(tmp_path, "c.json", json.dumps(FULL)))

    assert from_yaml == from_json


def test_yml_extension_is_accepted(tmp_path: Path) -> None:
    config = CrawlerConfig.from_file(write(tmp_path, "c.yml", "crawl: {max_pages: 7}"))

    assert config.crawl.max_pages == 7


def test_relative_paths_resolve_against_config_dir(tmp_path: Path) -> None:
    config = CrawlerConfig.from_file(write(tmp_path, "c.json", json.dumps(FULL)))

    assert config.storage.path == tmp_path / "out/results.csv"
    assert config.logging.file == tmp_path / "logs/crawler.log"


def test_absolute_paths_are_kept(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere" / "r.db"
    data = {"storage": {"path": str(target)}}
    config = CrawlerConfig.from_file(write(tmp_path, "c.json", json.dumps(data)))

    assert config.storage.path == target
    assert config.storage.format == "sqlite"


@pytest.mark.parametrize("text", ["", "# only a comment\n"])
def test_empty_yaml_gives_defaults(tmp_path: Path, text: str) -> None:
    assert CrawlerConfig.from_file(write(tmp_path, "c.yaml", text)) == CrawlerConfig()


def test_empty_section_is_allowed(tmp_path: Path) -> None:
    config = CrawlerConfig.from_file(write(tmp_path, "c.yaml", "crawl:\nfilters:\n"))

    assert config.crawl == CrawlSettings()


def test_repo_config_yaml_is_valid() -> None:
    config = CrawlerConfig.from_file(ROOT / "config.yaml")

    assert config.start_urls
    assert config.storage.enabled


@pytest.mark.parametrize(
    ("name", "text", "message"),
    [
        ("c.toml", "", "unsupported extension"),
        ("c.yaml", "crawl: [unclosed", "invalid YAML"),
        ("c.json", "{bad json", "invalid JSON"),
        ("c.yaml", "- a\n- b\n", "top level must be a mapping"),
    ],
)
def test_bad_files(tmp_path: Path, name: str, text: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        CrawlerConfig.from_file(write(tmp_path, name, text))


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read config"):
        CrawlerConfig.from_file(tmp_path / "nope.yaml")


def test_error_names_the_file(tmp_path: Path) -> None:
    path = write(tmp_path, "c.yaml", "crawl: {max_pages: 0}")

    with pytest.raises(ConfigError, match=r"c\.yaml: crawl\.max_pages must be >= 1"):
        CrawlerConfig.from_file(path)


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"max_page": 5}, r"unknown key\(s\): 'max_page'"),
        ({"crawl": {"max_page": 5}}, r"unknown key\(s\) in 'crawl': 'max_page'"),
        ({"crawl": [1, 2]}, "crawl must be a mapping"),
        ({"crawl": {"max_pages": "10"}}, "crawl.max_pages must be an integer"),
        ({"crawl": {"max_pages": True}}, "crawl.max_pages must be an integer"),
        ({"crawl": {"max_depth": -1}}, "crawl.max_depth must be >= 0"),
        ({"crawl": {"rate_limit": 0}}, r"crawl.rate_limit must be a finite number > 0"),
        ({"crawl": {"min_delay": -0.5}}, r"crawl.min_delay must be a finite number >= 0"),
        ({"crawl": {"jitter": float("inf")}}, "crawl.jitter must be a finite number"),
        ({"crawl": {"respect_robots": "yes"}}, "crawl.respect_robots must be true or false"),
        ({"crawl": {"user_agent": ""}}, "crawl.user_agent"),
        ({"crawl": {"user_agent": []}}, "crawl.user_agent"),
        ({"start_urls": "https://example.com"}, "start_urls must be a list of strings"),
        ({"start_urls": ["ftp://example.com"]}, "not an absolute http"),
        ({"sitemaps": ["/sitemap.xml"]}, "sitemaps: not an absolute http"),
        ({"filters": {"exclude_patterns": ["("]}}, "filters.exclude_patterns: invalid regex"),
        ({"storage": {"path": "out.txt"}}, "storage.path: cannot infer storage format"),
        ({"storage": {"format": "csv"}}, "storage.format is set but path is missing"),
        ({"storage": {"path": "o", "format": "xml"}}, "storage.format must be one of"),
        ({"logging": {"level": "LOUD"}}, "logging.level must be one of"),
        ({"logging": {"file_format": "xml"}}, "logging.file_format must be one of"),
    ],
)
def test_invalid_values(data: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        CrawlerConfig.from_dict(data)


def test_explicit_format_wins_over_suffix() -> None:
    storage = StorageSettings(path=Path("results.data"), format="json")

    assert storage.format == "json"


def test_user_agent_list_becomes_tuple() -> None:
    config = CrawlerConfig.from_dict({"crawl": {"user_agent": ["A/1", "B/2"]}})

    assert config.crawl.user_agent == ("A/1", "B/2")


def test_sections_are_validated_when_built_directly() -> None:
    with pytest.raises(ConfigError):
        FilterSettings(include_patterns=("[",))
    with pytest.raises(ConfigError):
        LoggingSettings(backup_count=-1)


def test_config_is_immutable() -> None:
    config = CrawlerConfig()

    with pytest.raises(AttributeError):
        config.crawl = CrawlSettings(max_pages=1)  # type: ignore[misc]


def test_overrides_replace_only_given_values() -> None:
    base = CrawlerConfig.from_dict(FULL)

    config = base.with_overrides(max_pages=5, respect_robots=False)

    assert config.crawl.max_pages == 5
    assert config.crawl.respect_robots is False
    assert config.crawl.max_depth == base.crawl.max_depth
    assert config.crawl.rate_limit == base.crawl.rate_limit
    assert config.storage == base.storage
    assert base.crawl.max_pages == 50


def test_no_overrides_returns_equal_config() -> None:
    base = CrawlerConfig.from_dict(FULL)

    assert base.with_overrides() == base


def test_override_urls_replace_config_urls() -> None:
    config = CrawlerConfig.from_dict(FULL).with_overrides(start_urls=["https://other.org/"])

    assert config.start_urls == ("https://other.org/",)


def test_override_output_reinfers_format_and_keeps_batch_size() -> None:
    base = CrawlerConfig.from_dict({"storage": {"path": "r.json", "batch_size": 7}})

    config = base.with_overrides(output="results.db")

    assert config.storage.path == Path("results.db")
    assert config.storage.format == "sqlite"
    assert config.storage.batch_size == 7


def test_override_sitemaps_and_log_level() -> None:
    config = CrawlerConfig.from_dict(FULL).with_overrides(
        sitemaps=["https://other.org/sitemap.xml"], log_level="warning"
    )

    assert config.sitemaps == ("https://other.org/sitemap.xml",)
    assert config.logging.level == "WARNING"
    assert config.logging.file == Path("logs/crawler.log")  # rest of the section kept


def test_overrides_are_validated() -> None:
    with pytest.raises(ConfigError, match="crawl.max_depth must be >= 0"):
        CrawlerConfig().with_overrides(max_depth=-1)
    with pytest.raises(ConfigError, match="storage.path: cannot infer"):
        CrawlerConfig().with_overrides(output="results.txt")
    with pytest.raises(ConfigError, match="logging.level must be one of"):
        CrawlerConfig().with_overrides(log_level="LOUD")
