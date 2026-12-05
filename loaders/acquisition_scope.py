"""Request coalescing within one authorized refresh transaction.

No process-wide freshness cache. Results (including failed acquisitions) are
shared only by consumers in the same transaction. Callers choose the request
identity and window; cached data is copied before use.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from concurrent.futures import Future
from functools import wraps
from threading import Lock

_SCOPE = ContextVar('acquisition_scope', default=None)


class AcquisitionScope:
    def __init__(self):
        self.lock = Lock()
        self.results = {}
        self.counts = {}

    def summary(self):
        with self.lock:
            return deepcopy(self.counts)

    def fetch(self, key, fetcher):
        with self.lock:
            future = self.results.get(key)
            owner = future is None
            provider = str(key[0]) if isinstance(key, tuple) and key else "other"
            counts = self.counts.setdefault(provider, {"unique":0,"shared":0,"failed":0})
            counts["unique" if owner else "shared"] += 1
            if owner:
                future = self.results[key] = Future()
        if owner:
            try:
                future.set_result(fetcher())
            except BaseException as exc:
                future.set_exception(exc)
                with self.lock:
                    counts["failed"] += 1
                raise
        return deepcopy(future.result()), owner


def current_scope():
    return _SCOPE.get()


@contextmanager
def acquisition_scope():
    existing = current_scope()
    if existing is not None:
        yield existing
        return
    scope = AcquisitionScope()
    token = _SCOPE.set(scope)
    try:
        yield scope
    finally:
        _SCOPE.reset(token)


def scoped_refresh(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with acquisition_scope():
            return fn(*args, **kwargs)
    return wrapped


def acquire(key, fetcher, *, scope=None):
    scope = scope if scope is not None else current_scope()
    if scope is None:
        return fetcher(), True
    return scope.fetch(key, fetcher)
