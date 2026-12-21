import math
import random

# 2**62 already exceeds any sane cap; clamping the exponent keeps a large
# attempt number from overflowing float before min() gets to apply the cap.
_MAX_EXPONENT = 62

_default_rng = random.Random()


def jittered(base: float, jitter: float, rng: random.Random | None = None) -> float:
    _require_non_negative("base", base)
    _require_non_negative("jitter", jitter)
    generator = rng if rng is not None else _default_rng
    return base + generator.uniform(0.0, jitter)


def backoff(attempt: int, base: float = 1.0, cap: float = 30.0) -> float:
    if attempt < 0:
        raise ValueError(f"attempt must be >= 0, got {attempt}")
    _require_non_negative("base", base)
    _require_non_negative("cap", cap)
    return min(cap, base * 2.0 ** min(attempt, _MAX_EXPONENT))


def _require_non_negative(name: str, value: float) -> None:
    if not (math.isfinite(value) and value >= 0):
        raise ValueError(f"{name} must be a non-negative finite number, got {value!r}")
