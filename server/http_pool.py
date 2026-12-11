"""Opt-in transport reuse. No cookie persistence, retries, or TLS/auth changes."""
import atexit
from contextlib import contextmanager
from http.cookiejar import CookieJar, DefaultCookiePolicy
import os
import threading
import httpx


class _RejectCookies(DefaultCookiePolicy):
    def set_ok(self, cookie, request):
        return False


class ClientPool:
    def __init__(self):
        self._lock = threading.Lock()
        self._shared = None
        atexit.register(self.close)

    @contextmanager
    def client(self, **options):
        if os.environ.get('RT_HTTP_POOL', '0') != '1':
            with httpx.Client(**options) as client:
                yield client
            return
        with self._lock:
            if self._shared is None:
                self._shared = httpx.Client(cookies=CookieJar(_RejectCookies()), **options)
            client = self._shared
        yield client

    def close(self):
        with self._lock:
            client, self._shared = self._shared, None
        if client is not None:
            client.close()
