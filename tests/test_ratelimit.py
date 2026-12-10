from theater.ratelimit import FailureLimiter


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def make(**kw):
    clock = Clock()
    return FailureLimiter(max_failures=3, window=60, ban=100, max_ban=500, clock=clock, **kw), clock


def test_ban_after_max_failures_then_expires():
    limiter, clock = make()
    for _ in range(2):
        limiter.fail("a")
    assert limiter.blocked("a") == 0
    limiter.fail("a")
    assert limiter.blocked("a") == 100 and limiter.blocked("b") == 0
    clock.now = 99
    assert 0 < limiter.blocked("a") <= 1
    clock.now = 101
    assert limiter.blocked("a") == 0


def test_failures_outside_the_window_are_forgotten():
    limiter, clock = make()
    limiter.fail("a")
    limiter.fail("a")
    clock.now = 61
    limiter.fail("a")
    assert limiter.blocked("a") == 0


def test_repeat_offenders_are_banned_longer_up_to_a_cap():
    limiter, clock = make()
    lengths = []
    for _ in range(5):
        for _ in range(3):
            limiter.fail("a")
        lengths.append(limiter.blocked("a"))
        clock.now += lengths[-1] + 1
    assert lengths == [100, 200, 400, 500, 500]


def test_success_clears_failures_and_memory_is_bounded():
    limiter, _ = make(max_entries=5)
    limiter.fail("a")
    limiter.fail("a")
    limiter.success("a")
    limiter.fail("a")
    assert limiter.blocked("a") == 0
    for n in range(50):
        limiter.fail(f"ip{n}")
    assert len(limiter._entries) <= 5
