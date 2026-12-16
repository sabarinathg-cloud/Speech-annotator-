from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from app.services.metrics_cache import MetricsSnapshotCache


def test_snapshot_expiry_scope_isolation_and_bound():
    now = [0]
    cache = MetricsSnapshotCache(15, max_entries=2, clock=lambda: now[0])
    counts = []
    def compute():
        value = object()
        counts.append(value)
        return value
    first = cache.get(('org-a', 'Completed'), compute)
    assert cache.get(('org-a', 'Completed'), compute) is first
    assert cache.get(('org-b', 'Completed'), compute) is not first
    now[0] = 15
    assert cache.get(('org-a', 'Completed'), compute) is not first
    cache.get(('org-a', 'Not Started'), compute)
    assert len(cache._entries) == 2
    assert ('org-b', 'Completed') not in cache._entries


def test_duplicate_report_requests_share_one_computation():
    cache = MetricsSnapshotCache(15)
    started, release = Event(), Event()
    calls = []
    value = object()
    def compute():
        calls.append(1)
        started.set()
        assert release.wait(3)
        return value
    with ThreadPoolExecutor(max_workers=4) as pool:
        first = pool.submit(cache.get, 'org-a', compute)
        assert started.wait(3)
        others = [pool.submit(cache.get, 'org-a', compute) for _ in range(3)]
        release.set()
        assert first.result(3) is value
        assert all(other.result(3) is value for other in others)
    assert calls == [1]


def test_failure_is_not_cached_and_disabled_cache_recomputes():
    cache = MetricsSnapshotCache(15)
    with pytest.raises(ValueError, match='failed'):
        cache.get('org-a', lambda: (_ for _ in ()).throw(ValueError('failed')))
    assert cache.get('org-a', lambda: 'recovered') == 'recovered'
    cache = MetricsSnapshotCache(0)
    assert cache.get('org-a', object) is not cache.get('org-a', object)
