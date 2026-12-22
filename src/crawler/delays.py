import math
import random

_default_rng = random.Random()


def jittered(base: float, jitter: float, rng: random.Random | None = None) -> float:
    require_non_negative("base", base)
    require_non_negative("jitter", jitter)
    generator = rng if rng is not None else _default_rng
    return base + generator.uniform(0.0, jitter)


def backoff(attempt: int, base: float = 1.0, cap: float = 30.0, factor: float = 2.0) -> float:
    if attempt < 0:
        raise ValueError(f"attempt must be >= 0, got {attempt}")
    require_non_negative("base", base)
    require_non_negative("cap", cap)
    require_growth_factor("factor", factor)
    if base == 0 or cap == 0:
        return 0.0
    # Compare in log space: factor ** attempt overflows float for a large attempt
    # long before min() would get a chance to apply the cap.
    if attempt * math.log(factor) >= math.log(cap / base):
        return cap
    return min(cap, base * factor**attempt)


def require_growth_factor(name: str, value: float) -> None:
    if not (math.isfinite(value) and value >= 1):
        raise ValueError(f"{name} must be a finite number >= 1, got {value!r}")


def require_non_negative(name: str, value: float) -> None:
    if not (math.isfinite(value) and value >= 0):
        raise ValueError(f"{name} must be a non-negative finite number, got {value!r}")
