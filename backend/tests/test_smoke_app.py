"""Smoke tests: the app factory builds offline and core endpoints behave."""


def test_health(client):
    response = client.get('/health')
    assert response.status_code == 200
    assert response.get_json() == {'status': 'ok'}


def test_security_headers_present(client):
    headers = client.get('/health').headers
    assert headers['X-Content-Type-Options'] == 'nosniff'
    assert headers['X-Frame-Options'] == 'SAMEORIGIN'
    assert 'max-age=31536000' in headers['Strict-Transport-Security']


def test_production_csp_is_strict(client):
    csp = client.get('/health').headers['Content-Security-Policy']
    assert "default-src 'none'" in csp
    assert "frame-ancestors 'none'" in csp
    assert 'upgrade-insecure-requests' in csp
    assert 'localhost' not in csp


def test_dev_csp_allows_local_frontend(client, test_config):
    test_config['RUN_MODE'] = 'DEV'
    csp = client.get('/health').headers['Content-Security-Policy']
    assert 'http://localhost:7001' in csp


def test_flask_secret_comes_from_secrets_manager(app):
    assert app.config['SECRET_KEY'] == 'test-secret-key'


def test_mcp_servers_not_started(app, fake_mcp):
    fake_mcp.initialize.assert_awaited_once()


def test_csrf_token_endpoint(client):
    response = client.get('/api/csrf-token')
    assert response.status_code == 200
    assert response.get_json()['csrf_token']
