"""No provider traffic: controllable responses exercise cancellation boundaries."""
import json
import socket
import threading
import time
from contextlib import contextmanager

import pytest

from pipeline.pipeline_manifest import PipelineCancelled
from pipeline.translate import llm


class Response:
    def __init__(self, status=200, text="", blocking=False):
        self.status_code = status
        self.text = text
        self.extensions = {}
        self.blocking = blocking
        self.entered = threading.Event()
        self.released = threading.Event()
        self.closed = False

    def iter_lines(self):
        self.entered.set()
        if self.blocking:
            self.released.wait(3)
        if self.closed:
            raise OSError("synthetic transport closed")
        yield 'data: {"choices":[{"delta":{"content":"synthetic"},"finish_reason":"stop"}]}'
        yield "data: [DONE]"

    def read(self):
        return self.text.encode()

    def close(self):
        self.closed = True
        self.released.set()


def translator(monkeypatch, responses):
    instance = llm.OpenAICompatibleTranslator(
        api_key="synthetic", model="synthetic", base_url="https://synthetic.invalid/v1",
        disable_thinking="off",
    )
    calls = []
    @contextmanager
    def post(*args, **kwargs):
        calls.append(kwargs)
        response = responses[min(len(calls) - 1, len(responses) - 1)]
        try:
            yield response
        finally:
            response.close()
    monkeypatch.setattr(instance, "_post", post)
    return instance, calls


def call_in_thread(instance):
    errors = []
    done = threading.Event()
    def run():
        try:
            instance._request_api("synthetic", attempts=2)
        except BaseException as error:
            errors.append(error)
        finally:
            done.set()
    worker = threading.Thread(target=run)
    worker.start()
    return worker, done, errors


def test_cancel_interrupts_retry_backoff_without_another_request(monkeypatch):
    response = Response(status=500)
    instance, calls = translator(monkeypatch, [response, Response()])
    cancel = threading.Event()
    instance.cancel_check = cancel.is_set
    worker, done, errors = call_in_thread(instance)
    try:
        while not calls:
            time.sleep(0.005)
        time.sleep(0.03)
        cancel.set()
        assert done.wait(0.5), "cancel should wake a two-second retry backoff"
        assert len(calls) == 1
        assert len(errors) == 1 and isinstance(errors[0], PipelineCancelled)
    finally:
        worker.join(timeout=4)
        instance.close()


@pytest.mark.parametrize("stop", ["cancel", "close"])
def test_cancel_or_close_unblocks_response_and_never_retries(monkeypatch, stop):
    response = Response(blocking=True)
    instance, calls = translator(monkeypatch, [response])
    cancel = threading.Event()
    instance.cancel_check = cancel.is_set
    worker, done, errors = call_in_thread(instance)
    try:
        assert response.entered.wait(1)
        if stop == "cancel":
            cancel.set()
        else:
            instance.close()
        assert done.wait(0.5), "blocked response should be closed on stop"
        assert response.closed
        assert len(calls) == 1
        assert len(errors) == 1 and isinstance(errors[0], PipelineCancelled)
    finally:
        response.released.set()
        worker.join(timeout=4)
        instance.close()


@pytest.mark.parametrize("nested", [True, False])
def test_missing_session_id_is_typed_and_never_echoes_or_retries(monkeypatch, nested):
    error = {"name": "MissingSessionID", "message":
        "x-opencode-session required; streaming is not supported; Bearer synthetic-secret"}
    body = json.dumps({"error": error} if nested else error)
    instance, calls = translator(monkeypatch, [Response(status=400, text=body)])
    try:
        with pytest.raises(llm.LLMAPIError) as raised:
            instance._request_api("synthetic", attempts=3)
        assert raised.value.code == "provider_session_required"
        fields = raised.value.public_fields()
        assert fields["error_code"] == "provider_session_required"
        assert fields["upstream_status"] == 400
        assert "synthetic-secret" not in str(raised.value) + json.dumps(fields)
        assert "x-opencode-session" not in str(raised.value) + json.dumps(fields)
        assert len(calls) == 1
    finally:
        instance.close()


def test_missing_session_echo_inside_unrelated_error_is_not_classified(monkeypatch):
    instance, calls = translator(monkeypatch, [Response(status=400, text=json.dumps({
        "error": {"name": "Unrelated", "message": "example: MissingSessionID"}
    }))])
    try:
        with pytest.raises(llm.LLMConfigurationError):
            instance._request_api("synthetic")
        assert len(calls) == 1
    finally:
        instance.close()


@pytest.mark.parametrize("headers_sent", [False, True])
def test_real_loopback_socket_is_interrupted_before_headers_or_during_stream(headers_sent):
    """A disposable loopback peer sends no model response; no external traffic."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    entered = threading.Event()
    release = threading.Event()
    peer = []
    def serve():
        try:
            connection, _ = listener.accept()
        except OSError:
            return
        peer.append(connection)
        with connection:
            connection.recv(65536)
            if headers_sent:
                connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                                   b"Transfer-Encoding: chunked\r\n\r\n")
            entered.set()
            release.wait(3)
    server = threading.Thread(target=serve)
    server.start()
    cancel = threading.Event()
    port = listener.getsockname()[1]
    instance = llm.OpenAICompatibleTranslator(
        api_key="synthetic", model="synthetic", base_url=f"http://127.0.0.1:{port}/v1",
        proxy="", disable_thinking="off", cancel_check=cancel.is_set,
    )
    worker, done, errors = call_in_thread(instance)
    try:
        assert entered.wait(3), [type(error).__name__ for error in errors]
        cancel.set()
        assert done.wait(0.7), "trace-captured socket must wake the blocked read"
        assert len(errors) == 1 and isinstance(errors[0], PipelineCancelled)
    finally:
        cancel.set()
        release.set()
        instance.close()
        listener.close()
        server.join(timeout=4)
        worker.join(timeout=4)
