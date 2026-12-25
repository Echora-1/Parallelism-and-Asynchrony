# async-crawler

Asynchronous web crawler built with aiohttp: concurrent fetching with per-domain limits,
robots.txt and rate limiting, retries with a circuit breaker, sitemap support, storage in
JSON Lines / CSV / SQLite, live progress, statistics and an HTML report. It is driven by a
YAML/JSON config file, a command-line interface or the Python API.

## Requirements

- Python **3.12** or newer (the code uses 3.12 syntax: `type` aliases and generic functions `def f[T]()`)

## Installation

```bash
git clone <repo-url>
cd Parallelism-and-Asynchrony

python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

pip install -e ".[dev]"          # runtime + dev tools (pytest, mypy, ruff)
```

For runtime dependencies only: `pip install -e .`

## Quick start

```bash
# command line: crawl, save pages, write a report
python -m crawler --urls https://books.toscrape.com --max-pages 100 --output results.jsonl \
    --report report.html

# the same driven by a config file, with flags on top
python -m crawler --config config.yaml --max-pages 20

# the AdvancedCrawler demo: AdvancedCrawler.from_config("config.yaml") → crawl → report
python scripts/advanced_crawler_demo.py
```

```python
import asyncio
from crawler import AdvancedCrawler


async def main():
    crawler = AdvancedCrawler.from_config("config.yaml")

    await crawler.crawl()

    stats = crawler.get_stats()
    print(f"Обработано: {stats['total_pages']} страниц")
    print(f"Успешно: {stats['successful']}")
    print(f"Ошибок: {stats['failed']}")

    crawler.export_to_html_report("report.html")
    await crawler.close()


asyncio.run(main())
```

## Command line

```bash
python -m crawler --help        # or just `crawler` after `pip install -e .`
```

| Flag | Meaning |
|---|---|
| `--urls URL [URL ...]` | start URLs |
| `--sitemaps URL [URL ...]` | sitemap.xml files to take start URLs from |
| `--config FILE` | YAML or JSON config (see [Configuration](#configuration)) |
| `--max-pages N` | stop after N pages (successful and failed; robots.txt blocks do not count) |
| `--max-depth N` | follow links at most N levels from the start URLs |
| `--rate-limit RPS` | requests per second, per domain |
| `--respect-robots` / `--no-respect-robots` | obey robots.txt (Disallow and Crawl-delay) |
| `--output FILE` | save pages; the format comes from the extension: `.json`/`.jsonl`, `.csv`, `.db`/`.sqlite` |
| `--report FILE` | write the HTML report |
| `--open` | open the report in the browser when the crawl ends (needs `--report`) |
| `--stats FILE` | write the statistics as JSON |
| `--log-level LEVEL` | console log level: DEBUG, INFO, WARNING, ERROR, CRITICAL |
| `--progress` / `--no-progress` | live progress bar (on by default) |

Values are taken from the built-in defaults, then from `--config`, then from the flags:
a flag that is not given never overrides the file. The summary goes to stdout; logs and
the progress bar go to stderr, so `python -m crawler ... > summary.txt` keeps only the
summary.

The summary prints the report as a `file://` URL, which terminals turn into a link
(Cmd+click in iTerm2 and the VS Code terminal; in Terminal.app right-click → Open URL). `--open` opens it directly.

Exit codes: `0` crawled, `1` not a single page succeeded, `2` invalid arguments or config,
`130` interrupted with Ctrl+C. On Ctrl+C or an error `--report` and `--stats` are still
written for the pages crawled so far.

The assignment shows `python crawler.py ...`. The CLI is `python -m crawler` instead: a file
named `crawler.py` in the project root would shadow the `crawler` package, and
`from crawler import AdvancedCrawler` would import that file instead.

## Configuration

`config.yaml` in the project root is a complete example. Every key is optional; an
unknown key is an error, so a typo such as `max_page:` is reported instead of ignored.
JSON files with the same structure work too (the format is chosen by the extension:
`.yaml`, `.yml`, `.json`). Relative paths in the file are resolved against the file's
directory; relative paths given on the command line, against the current directory.

```yaml
start_urls: [https://books.toscrape.com/]
sitemaps: []                 # sitemap index files and .gz are followed
crawl:    {max_pages: 100, max_depth: 2, rate_limit: 5.0, respect_robots: true}
filters:  {same_domain_only: true, exclude_patterns: ['\.(jpg|png|pdf)$']}
storage:  {path: crawl_output/results.jsonl, batch_size: 50}
logging:  {level: INFO, file: crawl_output/crawler.log}
```

| Key | Default | Meaning |
|---|---|---|
| `start_urls` | `[]` | absolute http(s) URLs to start from |
| `sitemaps` | `[]` | sitemap.xml URLs whose pages are added to the start URLs |
| `crawl.max_pages` | `100` | page budget |
| `crawl.max_depth` | `2` | link depth from the start URLs |
| `crawl.max_concurrent` | `10` | requests in flight at once |
| `crawl.max_per_domain` | `max_concurrent` | requests in flight per domain |
| `crawl.rate_limit` | none | requests per second |
| `crawl.per_domain_rate` | `true` | apply `rate_limit` per domain (`false`: one global limit) |
| `crawl.min_delay` / `crawl.jitter` | `0` / `0` | minimum pause between requests to a domain, plus a random extra |
| `crawl.respect_robots` | `false` | obey robots.txt |
| `crawl.max_retries` | `0` | retries of transient errors (timeouts, 5xx, 429, network) |
| `crawl.total_timeout` / `connect_timeout` / `read_timeout` | `30` / `10` / `10` | seconds |
| `crawl.user_agent` | `AsyncCrawler/0.1` | a string, or a list to rotate |
| `filters.same_domain_only` | `false` | stay on the start URLs' hosts |
| `filters.include_patterns` / `exclude_patterns` | `[]` | regular expressions matched against URLs |
| `storage.path` | none | where to save pages; no path means pages are not saved |
| `storage.format` | from the extension | `json`, `csv` or `sqlite` |
| `storage.batch_size` | `100` | records per write |
| `logging.level` | `INFO` | console level |
| `logging.file` | none | log file, rotated by size |
| `logging.file_level` | `DEBUG` | file level |
| `logging.file_format` | `text` | `text`, or `json` for one JSON object per line |
| `logging.max_bytes` / `backup_count` | `5242880` / `3` | rotation size and number of old files kept |

All values are validated when the file is loaded; errors name the file and the key, e.g.
`config.yaml: crawl.max_pages must be >= 1, got 0`.

## Python API

| Class / function | Module | Purpose |
|---|---|---|
| `AdvancedCrawler` | `crawler` | the whole crawler built from a config: `from_config(path)`, `crawl()`, `get_stats()`, `export_to_json(file)`, `export_to_html_report(file)`, `close()`, `async with` |
| `CrawlerConfig` | `crawler` | the config: `from_file(path)`, `from_dict(data)`, `with_overrides(...)`; immutable and validated |
| `AsyncCrawler` | `crawler.client` | the crawl engine underneath, see below |
| `CrawlerStats` | `crawler.stats` | per-page counters fed by `crawl(on_page=stats.record)`; `to_dict()` |
| `ReportExporter` | `crawler.report` | JSON and HTML export of a stats dict |
| `SitemapParser` | `crawler.sitemap` | `await SitemapParser(session).fetch_sitemap(url)` → list of page URLs |
| `ProgressMonitor` | `crawler.monitor` | progress bar; pass it as `crawl(on_progress=monitor)` |
| `setup_logging(settings)` | `crawler.logging_setup` | console + rotating file logging |

`AdvancedCrawler.from_config()` also configures logging (pass `configure_logging=False` if
the application already did) and shows the progress bar (`show_progress=False` to hide it).

### Statistics and the report

`get_stats()` returns `total_pages` (= `successful` + `failed`), `successful`, `failed`,
`blocked` (robots.txt), `success_rate`, `started_at`, `finished_at`, `duration_sec`,
`pages_per_sec`, `avg_page_time_sec`, `status_codes` (`{"200": 95, "404": 3}`),
`top_domains` and `errors_by_type`. Every page is counted once, by its final outcome;
retries are not separate pages.

`export_to_html_report()` writes one self-contained HTML file (no scripts, no external
assets) with summary tiles, bar tables for status codes, domains and error types, and the
crawl settings. It follows the system light/dark theme and is readable without colour.
Both exports write to a temporary file and rename it, so a failed write never leaves a
truncated report.

### Sitemaps

Regular sitemaps (`<urlset>`) and sitemap indexes (`<sitemapindex>`, followed recursively,
up to 4 files at once) are supported, gzipped or not, with or without the sitemaps.org
namespace. Each file is limited to 50 MB, also after decompression; recursion stops at depth
3; a run returns at most 100 000 URLs; a file listed twice or in a cycle is fetched once.
A broken file inside an index is logged and skipped; a sitemap that cannot be read at all
is logged by `AdvancedCrawler`, and the crawl goes on with the other start URLs.

### Logging and progress

Logs go to the console and, if `logging.file` is set, to a rotating file with timestamps
and the asyncio task name (`[Task-3]`), or as JSON lines. Per-request messages are DEBUG,
so the console at INFO shows the course of the crawl, not every request.

The progress bar shows the share of known work done (pages done out of
`min(max_pages, done + queued + in progress)`), the speed over the last 5 seconds, the
estimated time left, the pages in progress, failures and robots.txt blocks:

```
[████████████░░░░░░░░]  60% | 18/30 стр | 3.6 стр/с | осталось 0:03 | активных 12 | ошибок 0
```

On a terminal the line is redrawn in place and log messages are printed above it; when
stderr is a file or a pipe, a plain line is printed every 5 seconds instead.

## Performance

`scripts/benchmark.py` crawls a generated local site (run in a separate process, ~4 KB per
page, every response delayed by 50 ms to imitate the network) with a minimal synchronous
crawler (`urllib` + BeautifulSoup, one page at a time) and with `AsyncCrawler`. Peak memory
is the peak of Python allocations measured by `tracemalloc` in a separate run. Results on an
Apple Silicon laptop, Python 3.15:

| Crawler | Pages | max_concurrent | Time, s | Pages/s | Peak memory, MB | Speed-up |
|---|---:|---:|---:|---:|---:|---:|
| sync (urllib) | 100 | — | 5.81 | 17.2 | 0.7 | 1.0x |
| AsyncCrawler | 100 | 20 | 0.43 | 234.3 | 1.8 | 13.6x |
| sync (urllib) | 500 | — | 28.50 | 17.5 | 1.1 | 1.0x |
| AsyncCrawler | 500 | 20 | 1.49 | 336.3 | 4.2 | 19.2x |
| sync (urllib) | 1000 | — | 56.36 | 17.7 | 1.0 | 1.0x |
| AsyncCrawler | 1000 | 20 | 2.79 | 358.2 | 6.9 | 20.2x |

| 1000 pages, max_concurrent | 5 | 10 | 20 | 50 |
|---|---:|---:|---:|---:|
| Time, s | 11.26 | 5.75 | 2.77 | 1.22 |
| Pages/s | 88.8 | 174.0 | 361.2 | 816.9 |
| Share of the ceiling (max_concurrent / 50 ms) | 89% | 87% | 90% | 82% |

What the numbers say:

- The synchronous crawler is bound by latency: 50 ms per page gives at most 20 pages/s
  whatever the site size. The async crawler keeps `max_concurrent` requests waiting at once,
  so the speed scales with concurrency and stays at 82–90% of the theoretical ceiling.
- Scaling with size is linear: 100 → 1000 pages takes 10x the pages and 6.5x the time (the
  start of a crawl, while the frontier is still small, cannot use all slots).
- Memory grows with the number of pages because `crawl()` returns every parsed page
  (about 6 KB per page here); the queue and the bookkeeping are small. For very large crawls
  save pages through `storage` and drop the returned dict.

Bottleneck found and fixed: with the latency removed, profiling showed about a third of
the CPU time in soupsieve, the CSS selector engine behind `soup.select()`, which the parser
called ~16 times per page. Simple selectors (`a[href]`, `img`, `h1, h2, h3`, `ul, ol`,
`:scope > li`, `meta[name=... i]`) were replaced with `find()` / `find_all()`: function
calls per 1000 pages dropped from 5.6 M to 3.5 M and the CPU-bound crawl got ~15% faster
(0.93 s → 0.79 s for 1000 pages at `max_concurrent=50`). Parsing runs in a thread pool
(`asyncio.to_thread`) so it never blocks the event loop, but it still holds the GIL: past
~50 concurrent requests on a fast network the crawler becomes CPU-bound on HTML parsing.

```bash
python scripts/benchmark.py                        # the tables above; saved to crawl_output/benchmark.md
python scripts/benchmark.py --profile 1000 --latency 0   # cProfile of the async crawl
```

## Lower-level API: AsyncCrawler

```bash
python scripts/crawl_demo.py                                      # crawl quotes.toscrape.com
python scripts/crawl_demo.py https://books.toscrape.com/ --depth 1 --max-pages 30
python scripts/crawl_demo.py --help                               # all options
```

Results are saved to `crawl_output/results.json`.

### Polite crawling (robots.txt, rate limiting)

```bash
python scripts/politeness_demo.py                    # local demo site with robots.txt
python scripts/politeness_demo.py --rps 5 --jitter 0
python scripts/politeness_demo.py https://quotes.toscrape.com/ --max-pages 10
```

```python
crawler = AsyncCrawler(
    max_concurrent=5,
    requests_per_second=2.0,  # per domain; per_domain_rate=False makes it global
    respect_robots=True,  # Disallow rules and Crawl-delay
    min_delay=0.5,  # never faster than one request per 0.5 s
    jitter=0.2,  # plus a random 0–0.2 s on top of each pause
    user_agent="MyBot/1.0",  # or a list to rotate; robots.txt is matched by the first one
)
```

All politeness options are off by default, so the crawler behaves as before unless asked.
URLs disallowed by robots.txt are logged, end up in `crawler.blocked_urls` (not in
`failed_urls`) and do not count towards `max_pages`. `crawler.progress()` and
`crawler.rate_stats` report the current req/s, the average pause and the blocked count.

Deviations from the assignment's suggested signatures:

- `RobotsParser.fetch_robots()` returns a `RobotsRules` object rather than a `dict`.
- `RobotsParser.get_crawl_delay(url, user_agent)` takes a URL: Crawl-delay differs per site.

### Error handling and retries

```bash
python scripts/errors_demo.py                 # local site where every page fails differently
python scripts/errors_demo.py --retries 1
```

The demo saves an error report to `crawl_output/errors_report.json`.

```python
from crawler.circuit_breaker import CircuitBreaker
from crawler.errors import NetworkError, TransientError
from crawler.retry import RetryStrategy

crawler = AsyncCrawler(
    retry_strategy=RetryStrategy(
        max_retries=3,
        backoff_factor=2.0,  # delays 0.5 s, 1 s, 2 s ... capped by max_delay
        retry_on=[TransientError, NetworkError],  # the default
        timeout_factor=1.5,  # each timeout makes the next attempt's timeout 1.5x longer
    ),
    circuit_breaker=CircuitBreaker(failure_threshold=5, window=30, recovery_timeout=30),
)
```

Transport errors are classified into `crawler.errors` types:

| Type | Raised for | Retried by default |
|---|---|---|
| `TransientError` | 408, 502, 503, 504, truncated body | yes |
| `RequestTimeoutError` | connect/read/total timeout | yes, with a longer timeout |
| `RateLimitedError` | 429 | yes, 4x longer delay; `Retry-After` honoured |
| `ServerError` | 500 and other 5xx | at most once |
| `NetworkError` | connection refused, DNS, reset | yes |
| `PermanentError` | 4xx, 501, 505, SSL, invalid URL | never |
| `ParseError` | not HTML (`UnsupportedContentTypeError`) | never |
| `CircuitOpenError` | domain blocked by the circuit breaker | never |

`fetch_url()` and `fetch_and_parse()` raise these types; the original aiohttp exception
is kept as `__cause__`. Every retry and final outcome is logged, and `crawler.error_stats`
reports errors by type, retries, successful retries, the average time per retry and the
URLs with permanent errors (`to_dict()` gives a JSON-ready report). Per-type policies can
be set with `RetryStrategy(policies={ServerError: RetryPolicy(max_retries=2), ...})`.

Without `retry_strategy` the crawler does not retry, and without `circuit_breaker` it never
blocks a domain.

Deviations from the assignment:

- `execute_with_retry()` retries only `CrawlerError` subclasses; other exceptions (bugs,
  cancellation) propagate at once. It takes a coroutine *function*, not a coroutine object.
- `failed_urls` keeps a short reason string; the full record of each failure is in
  `crawler.error_stats.failures`.
- `max_retries` / `backoff_base` / `backoff_cap` were replaced by `retry_strategy`.

### Saving results (JSON Lines, CSV, SQLite)

```bash
python scripts/storage_demo.py                       # local blog → JSONL, CSV and SQLite
python scripts/storage_demo.py --articles 200 --batch-size 50
```

The demo writes to `crawl_output/storage/`, shows a failing save that does not stop the crawl,
reads the three files back and prints statistics queried from SQLite.

```python
from crawler.storage.readers import read_records
from crawler.storage.sqlite_storage import SQLiteStorage

async with AsyncCrawler(storage=SQLiteStorage("crawl.db")) as crawler:
    await crawler.crawl(["https://example.com"])  # every processed page is saved

async for record in read_records("crawl.db"):  # also .jsonl and .csv
    print(record.url, record.status_code)
```

| Storage | Format | Notes |
|---|---|---|
| `JSONStorage(path)` | JSON Lines, one record per line | a killed writer loses at most the last line |
| `CSVStorage(path, encoding=, errors=, delimiter=)` | CSV with a header row | `links` and `metadata` are JSON strings in their cells; `utf-8-sig` for Excel |
| `SQLiteStorage(path, timeout=)` | table `pages` | upsert by `url`, one transaction per batch, indexes on `crawled_at` and `status_code` |

Each saved page is a `CrawlRecord` (`crawler.storage.record`): `url`, `title`, `text`,
`links`, `metadata`, `crawled_at` (timezone-aware, stored as ISO 8601 in UTC),
`status_code`, `content_type`.

`save()` takes a `CrawlRecord` or a `dict` with the same fields. A dict is validated and
converted on the way in: `title`, `links`, `metadata` and `crawled_at` may be omitted
(`None`, empty, empty, now), `crawled_at` may be a `datetime` or an ISO 8601 string, and
unknown keys are refused. An invalid dict raises `InvalidRecordError` from `save()` itself
and never reaches the buffer, so it cannot affect other records.

All storages share `DataStorage` options: `batch_size` (records per write, default 100),
`max_buffered` (default 10 batches), `retry` (a `RetryPolicy`) and `sleep`. Records are
buffered and written in batches; `crawl()` flushes at the end and `crawler.close()` closes
the storage. A failing write never stops the crawl:

- transient errors (disk full, I/O error, database locked) are retried with backoff; if
  retries run out, the batch stays buffered and is retried once another batch has arrived;
- permanent errors (no permission, unencodable text) are not retried: the batch is
  rewritten record by record, so one bad record does not take the others down;
- when the buffer reaches `max_buffered`, new records are rejected (`StorageFullError`).

Every failure is logged, and `storage.stats` counts saved, retried, dropped and rejected
records.

Deviations from the assignment:

- JSON is written as JSON Lines, not as an indented array: formatting happens when reading
  (the demo prints records with `indent=2`).
- CSV headers come from `CrawlRecord`'s fields rather than from the first record, since the
  record schema is fixed.

## Limitations

- `Crawl-delay` in robots.txt is honoured only as a whole number of seconds: fractional
  values such as `0.5` are ignored (a limitation of `urllib.robotparser`). The crawler's
  own `requests_per_second` and `min_delay` still apply.
- A robots.txt that answers 5xx or cannot be fetched is treated as "allow all" (RFC 9309
  suggests "disallow all"); the result is cached for the crawler's lifetime.
- `Retry-After` is understood only in seconds, not as an HTTP date, and is capped by
  the policy's `max_delay`.
- A retry waits inside its worker: while many URLs back off at once, fewer workers take
  new pages. URLs rejected by an open circuit are marked failed, not re-queued.
- The circuit breaker opens on an absolute number of failures in its window, not on an
  error rate, so on a very busy domain a few failures can open it.
- The rate limit is applied before taking a concurrency slot, so a request waiting out its
  delay does not block other domains. When all global slots are busy, requests to one domain
  can leave the slot queue closer together than the configured interval.
- Records still buffered when the process is killed are lost (up to `batch_size - 1`, or
  more while the backend is failing). Batches are flushed to the OS, but not `fsync`ed.
- If a file write fails halfway and is retried, part of the batch can be duplicated in a
  JSON Lines or CSV file. SQLite is not affected: each batch is one transaction.
- CSV cannot tell an empty title from a missing one: both are read back as `None`.
- `read_csv()` reads the whole file into memory, and raises the process-wide
  `csv.field_size_limit` so that long page texts can be read.
- Writes are serialised per storage instance; two instances writing to the same file are
  not coordinated.

### AdvancedCrawler, CLI and reports

- `--output results.json` writes JSON Lines (one object per line), like every JSON storage.
- The CLI cannot switch off a `rate_limit` set in the config file: an absent flag means
  "keep the file's value".
- Sitemaps are taken only from the config or `--sitemaps`; `Sitemap:` lines in robots.txt are
  not read. Sitemap requests bypass the crawler's rate limiter and robots.txt check (a few
  requests before the crawl starts).
- Each branch of a sitemap index collects up to `max_urls` before the branches are merged, so
  a huge index can hold more URLs in memory than it finally returns.
- Not implemented from the optional list: proxies, cookies and sessions, JavaScript rendering,
  distributed crawling.

Deviations from the day 7 assignment:

- The CLI is `python -m crawler` / `crawler`, not `python crawler.py` (see above).
- `get_stats()` returns more keys than the three in the example, and pages blocked by
  robots.txt are counted in `blocked`, not in `total_pages`.

## Development

```bash
pytest                          # tests
mypy                            # type checking
ruff check .                    # linting
python scripts/benchmark.py     # performance: sync vs async, 100/500/1000 pages
```
