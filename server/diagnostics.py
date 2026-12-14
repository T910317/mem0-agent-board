"""Opt-in bounded diagnostics. Never serialize queries, headers, arguments, or exception text.

Stage timers may nest: list_fetch/lock are part of keyword_ms, not extra time to add to it.
Only the top-level event is written. Offline tests can provide an in-memory sink.
"""
from contextlib import contextmanager
import contextvars
import datetime
import functools
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
from pathlib import Path
import queue
import threading
import time
import uuid
import httpx

ENABLED = os.environ.get('RT_DIAGNOSTICS', '0') == '1'
_current = contextvars.ContextVar('roundtable_diagnostic', default=None)
_queue = queue.Queue(maxsize=512)
_start_lock = threading.Lock()
_started = False
_sink = None
_dropped = 0
_TIMES = frozenset(('recall_ms', 'keyword_ms', 'list_fetch_ms', 'list_lock_wait_ms',
                    'write_lock_wait_ms', 'rerank_ms', 'worker_queue_ms'))
_CODES = frozenset(('OK', 'VERSION_CONFLICT', 'SESSION_SCOPE', 'INVALID_ARGUMENT',
                    'VALUE_ERROR', 'UPSTREAM_TIMEOUT', 'UPSTREAM_HTTP',
                    'UPSTREAM_CONNECT', 'CANCELLED', 'INTERNAL_EXCEPTION', 'CIRCUIT_OPEN'))


def set_sink(sink):
    """Offline tests only; exceptions here must not affect the tool."""
    global _sink
    _sink = sink


def _write_loop():
    global _dropped
    logger = logging.Logger('roundtable.safe_diagnostics')
    logger.propagate = False
    handler = None
    while True:
        row = _queue.get()
        try:
            if handler is None:
                path = Path(os.environ.get('MONITOR_DIR', '/metrics'))
                # Same writable metrics directory as the existing service. No new path/mount.
                handler = RotatingFileHandler(path / 'search-diagnostics.jsonl',
                    maxBytes=5 * 1024 * 1024, backupCount=3, encoding='utf8')
                def failed(record):
                    global _dropped
                    _dropped += 1  # Never print captured locals/errors.
                handler.handleError = failed
                logger.addHandler(handler)
            logger.info(json.dumps(row, separators=(',', ':'), ensure_ascii=True))
        except Exception:
            _dropped += 1
        finally:
            _queue.task_done()


def _emit(row):
    global _started, _dropped
    if not ENABLED:
        return
    try:
        row['dropped_events'] = _dropped
        if _sink is not None:
            _sink(row)
            return
        with _start_lock:
            if not _started:
                threading.Thread(target=_write_loop, daemon=True,
                                 name='roundtable-safe-diagnostics').start()
                _started = True
        _queue.put_nowait(row)
    except Exception:
        _dropped += 1


def _is_httpx_instance(item, attr_name):
    cls = getattr(httpx, attr_name, None)
    try:
        return isinstance(item, cls)
    except TypeError:
        return False


def error_code(exc):
    """Classify the existing SDK cause chain, without emitting arbitrary error text."""
    if exc is None:
        return 'OK'
    chain, seen = [], set()
    while exc is not None and id(exc) not in seen and len(chain) < 8:
        seen.add(id(exc))
        chain.append(exc)
        exc = exc.__cause__ or exc.__context__
    for item in reversed(chain):
        if _is_httpx_instance(item, 'TimeoutException'):
            return 'UPSTREAM_TIMEOUT'
        if _is_httpx_instance(item, 'HTTPStatusError'):
            return 'UPSTREAM_HTTP'
        if _is_httpx_instance(item, 'ConnectError'):
            return 'UPSTREAM_CONNECT'
        if type(item).__name__ == 'ValidationError':
            return 'INVALID_ARGUMENT'
        if isinstance(item, ValueError):
            # Read only in RAM to recognize fixed server guard messages; never save this string.
            text = str(item)
            if 'base_version' in text or 'VERSION_CONFLICT' in text:
                return 'VERSION_CONFLICT'
            if 'session=' in text or 'session 是對話串名稱' in text or '這不是寫給你的留言' in text or '不要替別串 ACK' in text:
                return 'SESSION_SCOPE'
            return 'VALUE_ERROR'  # Unknown ValueError is not automatically a valid business rejection.
        if type(item).__name__ == 'CancelledError':
            return 'CANCELLED'
    return 'INTERNAL_EXCEPTION'



def exception_site(exc):
    """Only fixed server/store code locations; never exception text, paths, arguments or locals."""
    seen = set()
    found = 'UNKNOWN'
    while exc is not None and id(exc) not in seen and len(seen) < 8:
        seen.add(id(exc))
        tb = exc.__traceback__
        while tb is not None:
            code = tb.tb_frame.f_code
            name = code.co_filename.replace(chr(92), '/').rsplit('/', 1)[-1]
            func = code.co_name
            if name in ('server.py', 'store.py') and func.isascii() and func.replace('_', '').isalnum() and len(func) <= 64:
                found = name[:-3] + '.' + func + ':' + str(tb.tb_lineno)
            tb = tb.tb_next
        exc = exc.__cause__ or exc.__context__
    return found


def begin(tool, admission):
    if not ENABLED:
        return None
    # Tool names are bounded identifiers; never accept an arbitrary string into a log.
    name = tool if isinstance(tool, str) and len(tool) <= 64 and tool.isascii() and tool.replace('_', '').isalnum() else 'UNKNOWN'
    row = {'kind': 'tool', 'tool': name, 'admission': admission, 'trace': uuid.uuid4().hex,
           'at': datetime.datetime.now(datetime.timezone.utc).isoformat()}
    state = {'row': row, 'start': time.perf_counter(), 'dispatch': None}
    token = _current.set(state)
    return state, token


def finish(handle, exc=None):
    if handle is None:
        return
    state, token = handle
    try:
        row = state['row']
        row['total_ms'] = round((time.perf_counter() - state['start']) * 1000, 3)
        row['error_code'] = error_code(exc)
        if exc is not None:
            row['exception_site'] = exception_site(exc)
        _emit(row)
    except Exception:
        pass  # Observability failure must not replace a successful result or the original exception.
    finally:
        try:
            _current.reset(token)
        except Exception:
            pass


def dispatch():
    state = _current.get()
    if state is not None:
        state['dispatch'] = time.perf_counter()


def elapsed(name, start):
    state = _current.get()
    if state is not None and name in _TIMES:
        value = max(0, (time.perf_counter() - start) * 1000)
        if math.isfinite(value):
            state['row'][name] = round(state['row'].get(name, 0) + value, 3)


def worker_started():
    state = _current.get()
    if state is not None and state['dispatch'] is not None:
        elapsed('worker_queue_ms', state['dispatch'])


def flag(name, code):
    state = _current.get()
    if state is not None and name in ('rerank_fallback', 'keyword_fallback') and code in _CODES:
        state['row'][name] = code


@contextmanager
def stage(name):
    start = time.perf_counter()
    try:
        yield
    finally:
        elapsed(name, start)


def timed(name):
    def deco(fn):
        @functools.wraps(fn)
        def call(*args, **kwargs):
            with stage(name):
                return fn(*args, **kwargs)
        return call
    return deco


def direct_search(fn):
    @functools.wraps(fn)
    def call(*args, **kwargs):
        handle = begin('memory_search', 'DIRECT') if _current.get() is None else None
        error = None
        try:
            return fn(*args, **kwargs)
        except BaseException as exc:
            error = exc
            raise
        finally:
            finish(handle, error)
    return call


class TimedLock:
    def __init__(self, lock, name):
        self._lock, self._name = lock, name

    def __enter__(self):
        start = time.perf_counter()
        self._lock.acquire()
        elapsed(self._name, start)
        return self

    def __exit__(self, *args):
        self._lock.release()


def wrap_http(app, path):
    async def wrapped(scope, receive, send):
        if not ENABLED or scope.get('type') != 'http' or scope.get('path', '').rstrip('/') != path:
            return await app(scope, receive, send)
        status, prefix = 0, bytearray()
        headers = dict(scope.get('headers') or [])
        # Headers are inspected only for these fixed categories, never written.
        ua = headers.get(b'user-agent', b'').lower()[:160]
        family = next((name for marker, name in ((b'httpx', 'HTTPX'), (b'curl', 'CURL'),
            (b'chatgpt', 'CHATGPT'), (b'claude', 'CLAUDE'), (b'mozilla', 'BROWSER')) if marker in ua), 'OTHER')
        async def capture(message):
            nonlocal status
            if message.get('type') == 'http.response.start':
                status = int(message['status'])
            elif message.get('type') == 'http.response.body' and status >= 400:
                prefix.extend(message.get('body', b'')[:max(0, 512 - len(prefix))])
            await send(message)  # Exact stream messages and disconnect handling remain untouched.
        try:
            return await app(scope, receive, capture)
        finally:
            if status >= 400:
                raw = bytes(prefix).lower()
                reason = {401: 'AUTH_REQUIRED', 403: 'AUTH_REJECTED', 404: 'NOT_FOUND',
                          405: 'METHOD_NOT_ALLOWED', 406: 'ACCEPT_MISMATCH'}.get(status, 'UNKNOWN')
                if status == 400:
                    reason = 'JSON_PARSE' if b'parse error' in raw else 'INVALID_REQUEST' if b'validation' in raw else 'PROTOCOL_VERSION' if b'unsupported protocol version' in raw else 'MISSING_SESSION' if b'session' in raw else 'CLIENT_DISCONNECTED' if b'clientdisconnect' in raw else 'UNKNOWN'
                method = scope.get('method', '')
                _emit({'kind': 'mcp_http_error', 'at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
                       'method': method if method in ('GET', 'POST', 'HEAD', 'DELETE', 'OPTIONS') else 'OTHER',
                       'status': status, 'reason': reason, 'client_family': family})
    return wrapped
