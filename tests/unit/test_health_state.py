"""Health: state is computed from heartbeat age and queue — pure logic."""

from __future__ import annotations

from letapis_extract.api.health import health_state


def test_ok_when_idle_and_heartbeat_fresh() -> None:
    assert health_state(heartbeat_age_s=1.0, queue_depth=0, unhealthy_after_s=30) == "ok"


def test_busy_when_queue_nonempty() -> None:
    assert health_state(heartbeat_age_s=1.0, queue_depth=2, unhealthy_after_s=30) == "busy"


def test_unhealthy_when_heartbeat_stale() -> None:
    # state turns unhealthy once the heartbeat age reaches unhealthy_after_s.
    assert health_state(heartbeat_age_s=30.0, queue_depth=0, unhealthy_after_s=30) == "unhealthy"


def test_unhealthy_when_no_heartbeat_at_all() -> None:
    assert health_state(heartbeat_age_s=None, queue_depth=0, unhealthy_after_s=30) == "unhealthy"


def test_unhealthy_wins_over_busy() -> None:
    assert health_state(heartbeat_age_s=99.0, queue_depth=5, unhealthy_after_s=30) == "unhealthy"