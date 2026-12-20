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

## Development

```bash
pytest          # tests
mypy            # type checking
ruff check .    # linting
```
