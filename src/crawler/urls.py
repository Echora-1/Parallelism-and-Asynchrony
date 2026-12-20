import logging
from urllib.parse import urldefrag, urljoin, urlparse

logger = logging.getLogger(__name__)

ALLOWED_SCHEMES = frozenset({"http", "https"})


def normalize_url(raw: str, base: str = "") -> str | None:
    raw = raw.strip()
    if not raw:
        return None

    try:
        url, _fragment = urldefrag(urljoin(base, raw))
        parsed = urlparse(url)
        hostname = parsed.hostname
    except ValueError:
        logger.debug("Skipping unparsable URL %r (base %r)", raw, base)
        return None

    if parsed.scheme not in ALLOWED_SCHEMES or not hostname:
        return None
    return url
