from crawler.storage.save_stats import SaveStats


def test_starts_empty() -> None:
    stats = SaveStats()

    assert stats.saved == 0
    assert stats.failed_attempts == 0
    assert stats.lost == 0


def test_derived_counters_and_dict() -> None:
    stats = SaveStats(saved=5, batches=2, retries=3, dropped=1, rejected=2)
    stats.errors_by_type["OSError"] += 3
    stats.errors_by_type["ValueError"] += 1

    assert stats.failed_attempts == 4
    assert stats.lost == 3
    assert stats.to_dict() == {
        "saved": 5,
        "batches": 2,
        "retries": 3,
        "failed_attempts": 4,
        "dropped": 1,
        "rejected": 2,
        "errors_by_type": {"OSError": 3, "ValueError": 1},
    }
