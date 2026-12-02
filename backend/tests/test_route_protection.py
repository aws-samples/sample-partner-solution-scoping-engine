"""App-wide route protection, built from Flask's URL map.

These tests enumerate every registered /api route, so a new route is covered
automatically. A new route that should be public, or exempt from CSRF, must be
added to the lists below on purpose.
"""

import re

from backend.app import create_app  # noqa: F401  (ensures blueprints import cleanly)

REMOTE = {'REMOTE_ADDR': '10.0.1.25'}
STATE_CHANGING = {'POST', 'PUT', 'DELETE', 'PATCH'}

# Endpoints that are public by design.
PUBLIC_ENDPOINTS = {
    'auth_bp.auth',            # starts the login flow
    'auth_bp.callback',        # IdP redirects here
    'auth_bp.logout',
    'auth_bp.auth_status',     # reports whether the caller is logged in
    'persona_bp.health_check', # ALB health check
    'get_csrf_token',
    'set_test_cookie',
    'chat_bp.options_chats',   # CORS preflight
    'handle_options',          # CORS preflight
}

# Endpoints exempt from CSRF in app.py, with the reason.
CSRF_EXEMPT_ENDPOINTS = {
    'auth_bp.auth',        # login form post from the IdP flow
    'auth_bp.callback',    # IdP post-back
}
CSRF_EXEMPT_BLUEPRINTS = {
    'nova_act',            # nova_act_bp: called server-to-server from localhost
}


def api_rules(app):
    for rule in app.url_map.iter_rules():
        if rule.rule.startswith('/api') and rule.endpoint != 'static':
            yield rule


def sample_url(rule):
    url = re.sub(r'<path:[^>]+>', 'a/b.txt', rule.rule)
    return re.sub(r'<[^>]+>', 'x', url)


def protected_cases(app):
    for rule in api_rules(app):
        if rule.endpoint in PUBLIC_ENDPOINTS:
            continue
        for method in sorted(rule.methods - {'HEAD', 'OPTIONS'}):
            yield method, rule


def csrf_cases(app):
    for rule in api_rules(app):
        blueprint = rule.endpoint.split('.', 1)[0] if '.' in rule.endpoint else None
        if rule.endpoint in CSRF_EXEMPT_ENDPOINTS or blueprint in CSRF_EXEMPT_BLUEPRINTS:
            continue
        for method in sorted(rule.methods & STATE_CHANGING):
            yield method, rule


def test_route_inventory_is_not_empty(app):
    # Guards against the enumeration silently matching nothing.
    assert len(list(protected_cases(app))) >= 40
    assert len(list(csrf_cases(app))) >= 15


def test_public_endpoints_still_exist(app):
    """Remove stale entries from PUBLIC_ENDPOINTS when routes are deleted."""
    endpoints = {rule.endpoint for rule in app.url_map.iter_rules()}
    assert PUBLIC_ENDPOINTS - endpoints == set()


def test_every_protected_route_refuses_anonymous_requests(app):
    client = app.test_client()
    failures = []
    for method, rule in protected_cases(app):
        response = client.open(sample_url(rule), method=method, json={},
                               headers={'Accept': 'application/json'}, environ_base=REMOTE)
        if response.status_code != 401:
            failures.append(f'{method} {rule.rule} -> {response.status_code}')
    assert failures == []


def test_every_protected_route_refuses_users_without_a_role(app, as_user):
    client = app.test_client()
    failures = []
    for method, rule in protected_cases(app):
        response = client.open(sample_url(rule), method=method, json={},
                               headers=as_user('norole@example.com', ['some_other_group']),
                               environ_base=REMOTE)
        if response.status_code != 403:
            failures.append(f'{method} {rule.rule} -> {response.status_code}')
    assert failures == []


def test_every_state_changing_route_requires_csrf_token(csrf_app, as_user):
    client = csrf_app.test_client()
    failures = []
    for method, rule in csrf_cases(csrf_app):
        response = client.open(sample_url(rule), method=method, json={},
                               headers=as_user('alice@example.com', ['sera_sales_person']),
                               environ_base=REMOTE)
        if response.status_code != 400 or b'CSRF' not in response.data:
            failures.append(f'{method} {rule.rule} -> {response.status_code}')
    assert failures == []


def test_valid_csrf_token_is_accepted(csrf_app, as_user):
    client = csrf_app.test_client()
    headers = as_user('alice@example.com', ['sera_sales_person'])
    token = client.get('/api/csrf-token', headers=headers, environ_base=REMOTE).get_json()['csrf_token']

    response = client.post('/api/support/add', json={'support_member_id': 'carol@example.com'},
                           headers={**headers, 'X-CSRFToken': token}, environ_base=REMOTE)

    assert response.status_code == 200


def test_csrf_token_from_another_session_is_rejected(csrf_app, as_user):
    headers = as_user('alice@example.com', ['sera_sales_person'])
    other = csrf_app.test_client()
    token = other.get('/api/csrf-token', headers=headers, environ_base=REMOTE).get_json()['csrf_token']

    response = csrf_app.test_client().post(
        '/api/support/add', json={'support_member_id': 'carol@example.com'},
        headers={**headers, 'X-CSRFToken': token}, environ_base=REMOTE)

    assert response.status_code == 400
