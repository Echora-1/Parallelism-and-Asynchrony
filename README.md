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
    max_retries=2,  # exponential backoff on 429/5xx/timeouts, honours Retry-After
)
```

All politeness options are off by default, so the crawler behaves as before unless asked.
URLs disallowed by robots.txt are logged, end up in `crawler.blocked_urls` (not in
`failed_urls`) and do not count towards `max_pages`. `crawler.progress()` and
`crawler.rate_stats` report the current req/s, the average pause and the blocked count.

Deviations from the assignment's suggested signatures:

- `RobotsParser.fetch_robots()` returns a `RobotsRules` object rather than a `dict`.
- `RobotsParser.get_crawl_delay(url, user_agent)` takes a URL: Crawl-delay differs per site.

## Limitations

- `Crawl-delay` in robots.txt is honoured only as a whole number of seconds: fractional
  values such as `0.5` are ignored (a limitation of `urllib.robotparser`). The crawler's
  own `requests_per_second` and `min_delay` still apply.
- A robots.txt that answers 5xx or cannot be fetched is treated as "allow all" (RFC 9309
  suggests "disallow all"); the result is cached for the crawler's lifetime.
- `Retry-After` is understood only in seconds, not as an HTTP date, and is capped by
  `backoff_cap`.
- The rate limit is applied before taking a concurrency slot, so a request waiting out its
  delay does not block other domains. When all global slots are busy, requests to one domain
  can leave the slot queue closer together than the configured interval.

## Development

```bash
pytest          # tests
mypy            # type checking
ruff check .    # linting
```
