"""Cooperative stop plus per-request interruption for synchronous HTTP streams.

HTTPX exposes network streams through its trace/response extensions. A socket
shutdown wakes a blocked read on Windows; closing only Client/Response may not.
Sockets are never reused by callers that supply cancellation, so interruption
cannot tear down another batch's connection. DNS/connect before a stream exists
still rely on the configured connect timeout; no claim is made about upstream
billing after a request has already arrived.
"""
from __future__ import annotations

import socket
import threading
from contextlib import contextmanager
from functools import wraps


class RequestCancellation:
    def __init__(self, check):
        self.check = check
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.resources = {}
        self.error = None
        self.thread = threading.Thread(target=self._watch, name="llm-cancel", daemon=True)

    def _watch(self):
        while not self.stopped.wait(0.05):
            try:
                self.check()
            except Exception as error:
                self.error = error
                self.abort()
                return

    def add(self, resource, close):
        with self.lock:
            self.resources[id(resource)] = close
            interrupted = self.error is not None
        if interrupted:
            try:
                close()
            except Exception:
                pass

    def remove(self, resource):
        with self.lock:
            self.resources.pop(id(resource), None)

    def stream(self, stream):
        if not callable(getattr(stream, "get_extra_info", None)):
            return
        def abort():
            sock = stream.get_extra_info("socket")
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except (OSError, ValueError):
                    pass
            stream.close()
        self.add(stream, abort)

    def trace(self, name, info):
        if name in {"connection.connect_tcp.complete", "connection.start_tls.complete",
                    "connection.connect_unix_socket.complete"}:
            self.stream(info.get("return_value"))
        self.check()

    def abort(self):
        with self.lock:
            callbacks = list(self.resources.values())
        for close in callbacks:
            try:
                close()
            except Exception:
                pass

    def finish(self):
        self.stopped.set()
        self.thread.join(timeout=1)


def cancellable_request(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        control = RequestCancellation(self._check_cancelled)
        self._transport_tls.control = control
        with self._client_lock:
            self._active_requests.add(control)
        control.thread.start()
        try:
            self._check_cancelled()
            result = method(self, *args, **kwargs)
            if control.error is not None:
                raise control.error
            self._check_cancelled()
            return result
        except Exception:
            if control.error is not None:
                raise control.error from None
            self._check_cancelled()
            raise
        finally:
            control.finish()
            with self._client_lock:
                self._active_requests.discard(control)
            self._transport_tls.control = None
    return wrapped


@contextmanager
def cancellable_response(control, response):
    stream = (getattr(response, "extensions", None) or {}).get("network_stream")
    if stream is not None:
        control.stream(stream)
    close = getattr(response, "close", None)
    if callable(close):
        control.add(response, close)
    try:
        control.check()
        yield
    finally:
        control.remove(response)
        if stream is not None:
            control.remove(stream)
