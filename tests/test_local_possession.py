"""Cookie replay must never recover the page's independent authority."""
from fastapi.testclient import TestClient
import pytest
from web import app as app_module
from web.local_access import SESSION_COOKIE_NAME


@pytest.mark.parametrize('method,path', [
    ('GET', '/api/session'), ('GET', '/api/jobs'),
    ('GET', '/api/settings'), ('GET', '/api/job-events/stream'),
    ('GET', '/api/jobs/synthetic/stream'),
    ('GET', '/api/jobs/synthetic/artifacts/final.zh.srt'),
    ('POST', '/api/jobs/batch-archive'),
])
def test_stolen_cookie_cannot_access_sensitive_routes(method, path):
    app_module.configure_local_access(
        session_token='s' * 40, bootstrap_token='b' * 40,
        csrf_token='c' * 40, launch_challenge='l' * 40,
    )
    # No lifespan or real task/credential store. Reject before route execution.
    client = TestClient(app_module.app)
    response = client.request(method, path, headers={'Cookie': f'{SESSION_COOKIE_NAME}={"s" * 40}'})
    assert response.status_code == 401
    assert response.json()['code'] == 'local_proof_invalid'


def test_bootstrap_returns_independent_proof_and_cookie_cannot_recover_it():
    app_module.configure_local_access(
        session_token='s' * 40, bootstrap_token='b' * 40,
        csrf_token='c' * 40, launch_challenge='l' * 40,
    )
    client = TestClient(app_module.app)
    response = client.post('/api/session/bootstrap', headers={'X-Subtitle-Bootstrap': 'b' * 40})
    assert response.status_code == 200
    proof = response.json()['proof_token']
    assert len(proof) >= 32 and proof not in {'s' * 40, 'c' * 40, 'b' * 40}
    assert proof not in response.headers.get('set-cookie', '')
    assert client.get('/api/session').status_code == 401
    status = client.get('/api/session', headers={'X-Subtitle-Proof': proof})
    assert status.status_code == 200
    assert status.json() == {'ok': True, 'csrf_token': 'c' * 40}
    assert client.post('/api/session/bootstrap', headers={'X-Subtitle-Bootstrap': 'b' * 40}).status_code == 401


from tests.test_web_api import api_client, _create_ready_job


def test_native_download_requires_single_use_bound_ticket(api_client):
    client, manager, root = api_client
    job = _create_ready_job(client)
    workspace = root / job['id']
    (workspace / 'synthetic.txt').write_text('SYNTHETIC DOWNLOAD', encoding='utf-8')
    saved = manager._load(job['id'])
    saved['artifacts']['synthetic.txt'] = 'synthetic.txt'
    manager._save(saved)
    path = f'/api/jobs/{job["id"]}/artifacts/synthetic.txt'
    issued = client.post(path + '/download-ticket')
    assert issued.status_code == 200
    ticket = issued.json()['ticket']
    assert ticket not in issued.headers.get('location', '')
    # Browser native form has Cookie, Origin and ticket, no custom headers.
    client.headers.pop('X-Subtitle-Proof')
    client.headers.pop('X-Subtitle-CSRF')
    assert client.get(path).status_code == 401
    downloaded = client.post('/api/artifact-download', data={'ticket': ticket}, headers={'Origin': 'http://testserver'})
    assert downloaded.status_code == 200
    assert downloaded.text == 'SYNTHETIC DOWNLOAD'
    assert 'attachment;' in downloaded.headers['content-disposition']
    assert client.post('/api/artifact-download', data={'ticket': ticket}, headers={'Origin': 'http://testserver'}).status_code == 401


def test_download_ticket_expiry_capacity_and_rotation(monkeypatch):
    from web import local_access as module
    state = module.LocalAccessState()
    clock = [100.0]
    monkeypatch.setattr(module.time, 'monotonic', lambda: clock[0])
    token = state.issue_download_ticket('job-one', 'file-one')
    assert state.consume_download_ticket(token) == ('job-one', 'file-one')
    assert state.consume_download_ticket(token) is None
    token = state.issue_download_ticket('job-one', 'file-one')
    clock[0] += 61
    assert state.consume_download_ticket(token) is None
    for _ in range(32):
        state.issue_download_ticket('job-one', 'file-one')
    with pytest.raises(ValueError, match='下载请求过多'):
        state.issue_download_ticket('job-one', 'file-one')
    clock[0] += 61
    token = state.issue_download_ticket('job-one', 'file-one')
    state.configure(session_token='s'*40, bootstrap_token='b'*40, csrf_token='c'*40, launch_challenge='l'*40)
    assert state.consume_download_ticket(token) is None


def test_download_ticket_is_atomic():
    from concurrent.futures import ThreadPoolExecutor
    from web.local_access import LocalAccessState
    state = LocalAccessState()
    token = state.issue_download_ticket('job-one', 'file-one')
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(state.consume_download_ticket, [token] * 8))
    assert results.count(('job-one', 'file-one')) == 1


def test_native_download_rejects_wrong_session_origin_and_large_body(api_client):
    client, _, _ = api_client
    client.headers.pop('X-Subtitle-Proof')
    client.headers.pop('X-Subtitle-CSRF')
    assert client.post('/api/artifact-download', data={'ticket': 'fake'}).status_code == 403
    assert client.post('/api/artifact-download', data={'ticket': 'fake'}, headers={'Origin': 'http://127.0.0.1:1234'}).status_code == 403
    assert client.post('/api/artifact-download', content=b'x' * 4097).status_code == 413
    client.cookies.clear()
    assert client.post('/api/artifact-download', data={'ticket': 'fake'}, headers={'Origin': 'http://testserver'}).status_code == 401


def test_public_health_is_lightweight_and_has_no_job_diagnostics(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('unauthenticated health must not inspect jobs or run subprocesses')
    monkeypatch.setattr(app_module.subtitle_burner, 'check_burn_capability', forbidden)
    client = TestClient(app_module.app)
    response = client.get('/api/health')
    assert response.status_code == 200
    assert response.json() == {'ok': True, 'version': app_module.PROJECT_VERSION}


def test_thumbnail_alias_uses_actual_image_type(api_client):
    client, manager, root = api_client
    job = _create_ready_job(client)
    workspace = root / job['id']
    (workspace / 'frame.png').write_bytes(b'SYNTHETIC PNG HEADER')
    saved = manager._load(job['id'])
    saved['artifacts']['thumbnail'] = 'frame.png'
    manager._save(saved)
    response = client.get(f'/api/jobs/{job["id"]}/artifacts/thumbnail')
    assert response.status_code == 200
    assert response.headers['content-type'] == 'image/png'
