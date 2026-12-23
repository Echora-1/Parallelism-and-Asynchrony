from collections import Counter
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class SaveStats:
    saved: int = 0
    batches: int = 0
    retries: int = 0
    dropped: int = 0
    rejected: int = 0
    errors_by_type: Counter[str] = field(default_factory=Counter)

    @property
    def failed_attempts(self) -> int:
        return self.errors_by_type.total()

    @property
    def lost(self) -> int:
        return self.dropped + self.rejected

    def to_dict(self) -> dict[str, Any]:
        return {
            "saved": self.saved,
            "batches": self.batches,
            "retries": self.retries,
            "failed_attempts": self.failed_attempts,
            "dropped": self.dropped,
            "rejected": self.rejected,
            "errors_by_type": dict(self.errors_by_type),
        }
