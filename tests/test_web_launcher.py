import json
import socket

import pytest

from web import launcher


def test_readiness_uses_direct_nonredirecting_transport(monkeypatch):
    class Server:
        started = True
        should_exit = False
    class Response:
        status = 204
        def __enter__(self): return self
        def __exit__(self, *args): return False
    handlers = []
    def build(*values):
        handlers.extend(values)
        return type('Opener', (), {'open': lambda self, request, timeout: Response()})()
    monkeypatch.setattr(launcher.urllib.request, 'build_opener', build)
    monkeypatch.setattr(launcher.urllib.request, 'urlopen', lambda *a, **k: Response())
    monkeypatch.setattr(launcher.webbrowser, 'open', lambda url: True)
    launcher.open_browser_when_ready(Server(), 54321, 'b'*40, 'l'*40)
    proxies = [h for h in handlers if isinstance(h, launcher.urllib.request.ProxyHandler)]
    assert proxies and proxies[0].proxies == {}
    redirects = [h for h in handlers if isinstance(h, launcher.urllib.request.HTTPRedirectHandler)]
    assert redirects
    request = launcher.urllib.request.Request('http://127.0.0.1:54321/api/launcher-ready')
    with pytest.raises(launcher.urllib.error.HTTPError):
        redirects[0].redirect_request(request, None, 302, 'redirect', {}, 'http://other.invalid/')


def test_repeated_launch_never_trusts_healthy_existing_workbench(
        tmp_path, monkeypatch):
    project_version = (launcher.PROJECT_ROOT / "VERSION").read_text(
        encoding="utf-8"
    ).strip()
    state_path = tmp_path / "workbench-instance.json"
    state_path.write_text(json.dumps({
        "version": 1,
        "pid": 1234,
        "url": "http://127.0.0.1:54321/app",
        "project_version": project_version,
    }), encoding="utf-8")

    class HealthResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _limit):
            return json.dumps({
                "ok": True,
                "version": project_version,
            }).encode("utf-8")

    requests = []
    opened = []
    monkeypatch.setattr(
        launcher.urllib.request,
        "urlopen",
        lambda request, timeout: requests.append((request, timeout))
        or HealthResponse(),
    )
    monkeypatch.setattr(
        launcher.webbrowser, "open", lambda url: opened.append(url)
    )

    assert launcher.reopen_existing_workbench(state_path) is False
    assert requests == []
    assert opened == []


def test_repeated_launch_ignores_malformed_health_response(
        tmp_path, monkeypatch):
    project_version = (launcher.PROJECT_ROOT / "VERSION").read_text(
        encoding="utf-8"
    ).strip()
    state_path = tmp_path / "workbench-instance.json"
    state_path.write_text(json.dumps({
        "version": 1,
        "pid": 1234,
        "url": "http://127.0.0.1:54321/app",
        "project_version": project_version,
    }), encoding="utf-8")

    class InvalidHealthResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _limit):
            return b"[]"

    opened = []
    monkeypatch.setattr(
        launcher.urllib.request,
        "urlopen",
        lambda _request, timeout: InvalidHealthResponse(),
    )
    monkeypatch.setattr(
        launcher.webbrowser, "open", lambda url: opened.append(url)
    )

    assert launcher.reopen_existing_workbench(state_path) is False
    assert opened == []


def test_launcher_faq_explains_repeated_launch_behavior():
    page = (launcher.PROJECT_ROOT / "web" / "index.html").read_text(
        encoding="utf-8"
    )

    assert "重复启动" in page and "不会" in page


def test_launcher_reserves_an_exclusive_random_loopback_socket():
    listener = launcher._bind_loopback_socket()
    try:
        host, port = listener.getsockname()
        assert host == "127.0.0.1"
        assert 0 < port < 65536
        contender = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            with pytest.raises(OSError):
                contender.bind((host, port))
        finally:
            contender.close()
    finally:
        listener.close()


def test_launcher_opens_only_the_authenticated_workbench(monkeypatch):
    class Server:
        started = True
        should_exit = False

    class ReadyResponse:
        status = 204

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    requests = []
    opened = []
    class Opener:
        def open(self, request, timeout):
            requests.append((request, timeout))
            return ReadyResponse()
    monkeypatch.setattr(
        launcher.urllib.request,
        "build_opener",
        lambda *handlers: Opener(),
    )
    monkeypatch.setattr(
        launcher.webbrowser, "open", lambda url: opened.append(url)
    )

    launcher.open_browser_when_ready(
        Server(), 54321, "bootstrap-value", "launch-challenge-value"
    )

    assert len(requests) == 1
    assert requests[0][0].full_url == (
        "http://127.0.0.1:54321/api/launcher-ready"
    )
    assert requests[0][0].get_header("X-subtitle-launch-challenge") == (
        "launch-challenge-value"
    )
    assert opened == [
        "http://127.0.0.1:54321/app#bootstrap=bootstrap-value"
    ]


@pytest.mark.parametrize("payload", ["{bad", "[]", '{"pid": true}', '{"pid": 0}', '{"pid": "123"}'])
def test_legacy_malformed_state_fails_closed(tmp_path, payload):
    state = tmp_path / "instance.json"
    state.write_text(payload, encoding="utf-8")
    with pytest.raises(SystemExit):
        launcher.check_previous_instance(state)


@pytest.mark.parametrize("alive", [True, None])
def test_legacy_live_or_unknown_pid_blocks_even_reused_pid(tmp_path, monkeypatch, alive):
    state = tmp_path / "instance.json"
    state.write_text(json.dumps({"pid": 1234, "url": "http://fake.invalid"}), encoding="utf-8")
    monkeypatch.setattr(launcher, "process_is_alive", lambda pid: alive)
    with pytest.raises(SystemExit):
        launcher.check_previous_instance(state)


def test_definitely_dead_legacy_state_does_not_block(tmp_path, monkeypatch):
    state = tmp_path / "instance.json"
    launcher.check_previous_instance(state)
    state.write_text(json.dumps({"pid": 1234}), encoding="utf-8")
    monkeypatch.setattr(launcher, "process_is_alive", lambda pid: False)
    launcher.check_previous_instance(state)


def test_main_checks_lock_and_legacy_before_server_import(tmp_path, monkeypatch):
    import argparse
    from contextlib import contextmanager
    calls = []
    @contextmanager
    def held(path):
        calls.append("locked")
        try:
            yield
        finally:
            calls.append("released")
    monkeypatch.setattr(launcher, "instance_lock", held)
    monkeypatch.setattr(launcher, "_parse_args", lambda: argparse.Namespace(project_root=""))
    monkeypatch.setattr(launcher, "prepare_portable_runtime", lambda: None)
    def refuse(path):
        assert calls == ["locked"]
        raise SystemExit("legacy active")
    monkeypatch.setattr(launcher, "check_previous_instance", refuse)
    monkeypatch.setattr(launcher, "_run_new_workbench", lambda: pytest.fail("must not start"))
    monkeypatch.setenv("SUBTITLE_NO_BROWSER", "1")
    with pytest.raises(SystemExit):
        launcher.main()
    assert calls == ["locked", "released"]


def test_os_lock_excludes_second_process_and_releases_after_kill(tmp_path):
    import subprocess
    import sys
    from web.instance_lock import instance_lock
    lock = tmp_path / "lifetime.lock"
    script = (
        "import sys; from pathlib import Path; "
        "from web.instance_lock import instance_lock; "
        "ctx=instance_lock(Path(sys.argv[1])); ctx.__enter__(); "
        "print('LOCKED', flush=True); sys.stdin.read()"
    )
    child = subprocess.Popen([sys.executable, "-B", "-u", "-c", script, str(lock)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "LOCKED"
        with pytest.raises(SystemExit):
            with instance_lock(lock):
                pytest.fail("two writers acquired lock")
    finally:
        child.kill()
        child.communicate(timeout=5)
    with instance_lock(lock):
        assert lock.exists()


def test_process_probe_own_and_terminated_synthetic_process():
    import os
    import subprocess
    import sys
    from web.instance_lock import process_is_alive
    assert process_is_alive(os.getpid()) is True
    child = subprocess.Popen([sys.executable, "-B", "-c", "pass"])
    child.wait(timeout=5)
    assert process_is_alive(child.pid) is False


def test_lock_lives_across_server_exception(tmp_path):
    from web.instance_lock import instance_lock
    lock = tmp_path / "lifetime.lock"
    with pytest.raises(RuntimeError):
        with instance_lock(lock):
            with pytest.raises(SystemExit):
                with instance_lock(lock):
                    pytest.fail("duplicate writer")
            raise RuntimeError("server failure")
    with instance_lock(lock):
        pass
