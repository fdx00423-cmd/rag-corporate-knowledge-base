"""Request-local timing shared with retrieval worker threads."""
from contextlib import contextmanager
from contextvars import ContextVar
import time

current = ContextVar('request_timings', default=None)


def count(name):
    values = current.get()
    if values is not None:
        values[name] = values.get(name, 0) + 1


@contextmanager
def measure(name, *, calls=None):
    values = current.get()
    if values is None:
        yield
        return
    if calls:
        count(calls)
    started = time.perf_counter()
    try:
        yield
    finally:
        values[name] = values.get(name, 0.0) + (time.perf_counter() - started) * 1000
