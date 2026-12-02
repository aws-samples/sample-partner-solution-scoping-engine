"""Tests for the route-protection decorators in backend/middleware/auth_middleware.py.

A throwaway blueprint is registered on the real app so the decorators run
with the real AuthService, ALB header parsing, session and error handling.
"""

import pytest
from flask import Blueprint, jsonify

from backend.middleware.auth_middleware import (
    get_current_user,
    login_required,
    role_required,
    sa_manager_only,
    sa_only,
    sales_only,
)

SELLER = 'sera_sales_person'
SALES_MANAGER = 'sera_sales_manager'
SA = 'sera_solutions_architect'
SA_MANAGER = 'sera_sa_manager'
CROSS_SA = 'sera_cross_customer_solutions_architect'


@pytest.fixture
def client(app):
    bp = Blueprint('authz_test', __name__)

    def ok():
        return jsonify({'user': get_current_user().user_id})

    for path, decorator in {
        '/login-required': login_required,
        '/sales-only': sales_only,
        '/sa-only': sa_only,
        '/sa-manager-only': sa_manager_only,
        '/custom-role': role_required('sera_custom_role'),
    }.items():
        bp.add_url_rule(path, path.strip('/'), decorator(ok), methods=['GET', 'POST'])

    app.register_blueprint(bp, url_prefix='/test')
    return app.test_client()


class TestLoginRequired:
    def test_anonymous_api_request_gets_401(self, client):
        response = client.get('/test/login-required', headers={'Accept': 'application/json'})
        assert response.status_code == 401
        assert response.get_json()['error'] == 'Authentication required'

    def test_anonymous_browser_request_redirects_to_login(self, client):
        response = client.get('/test/login-required')
        assert response.status_code == 302
        assert '/api/auth' in response.headers['Location']

    def test_user_without_any_sera_role_gets_403(self, client, as_user):
        response = client.get('/test/login-required', headers=as_user(groups=['some_other_group']))
        assert response.status_code == 403
        assert response.get_json()['error'] == 'Insufficient permissions'

    def test_user_with_role_is_allowed(self, client, as_user):
        response = client.get('/test/login-required', headers=as_user('alice@example.com', [SELLER]))
        assert response.status_code == 200
        assert response.get_json() == {'user': 'alice@example.com'}

    def test_malformed_alb_token_is_rejected(self, client):
        headers = {'x-amzn-oidc-data': 'not-a-jwt', 'Accept': 'application/json'}
        assert client.get('/test/login-required', headers=headers).status_code == 401


ROLE_MATRIX = [
    # path,               allowed groups,                     denied groups
    ('/test/sales-only', [SELLER, SALES_MANAGER], [SA, SA_MANAGER, CROSS_SA]),
    ('/test/sa-only', [SA, SA_MANAGER, CROSS_SA], [SELLER, SALES_MANAGER]),
    ('/test/sa-manager-only', [SA_MANAGER], [SELLER, SALES_MANAGER, SA, CROSS_SA]),
]


@pytest.mark.parametrize(
    'path,group,expected',
    [(path, g, 200) for path, allowed, _ in ROLE_MATRIX for g in allowed]
    + [(path, g, 403) for path, _, denied in ROLE_MATRIX for g in denied],
)
def test_role_matrix(client, as_user, path, group, expected):
    assert client.get(path, headers=as_user(groups=[group])).status_code == expected


def test_role_required_lists_needed_roles_in_message(client, as_user):
    response = client.get('/test/custom-role', headers=as_user(groups=[SELLER]))
    assert response.status_code == 403
    assert 'sera_custom_role' in response.get_json()['message']


def test_role_required_still_requires_login(client):
    response = client.get('/test/sa-only', headers={'Accept': 'application/json'})
    assert response.status_code == 401


def test_csrf_enforced_on_post(csrf_app, as_user):
    # CSRF validation runs before the view, so no chat data is needed.
    client = csrf_app.test_client()
    response = client.post('/api/chats', json={}, headers=as_user(groups=[SELLER]))
    assert response.status_code == 400
    assert b'CSRF' in response.data
