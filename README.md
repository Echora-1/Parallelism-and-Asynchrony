# async-crawler

Asynchronous web crawler built with aiohttp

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

## Usage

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

The demo writes to `crawl_output/day6/`, shows a failing save that does not stop the crawl,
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

- `save()` takes a `CrawlRecord`, not a `dict`.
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

## Development

```bash
pytest          # tests
mypy            # type checking
ruff check .    # linting
```
