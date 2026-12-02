"""Tests for login, logout and identity: auth_routes, AuthService and the providers."""

import base64
import json
import time
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest
from flask import session

from backend.services.alb_auth_provider import ALBAuthProvider
from backend.services.auth_service import AuthService

ALICE = 'alice@example.com'
SELLER = ['sera_sales_person']


# ---------------------------------------------------------------------------
# /api/auth return_to: no open redirect
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('return_to,expected', [
    ('/chats', '/chats'),
    ('/chats/abc?x=1', '/chats/abc%3Fx%3D1'),
    ('/', '/'),
])
def test_return_to_allows_internal_paths(client, as_user, return_to, expected):
    response = client.get('/api/auth', query_string={'return_to': return_to}, headers=as_user(ALICE, SELLER))
    assert response.status_code == 302
    assert response.headers['Location'] == expected


@pytest.mark.parametrize('return_to', [
    'https://evil.example',
    'http://evil.example/chats',
    '//evil.example',
    '///evil.example',
    '/\\evil.example',
    '\\\\evil.example',
    '/\t/evil.example',
    '/%2F%2Fevil.example',
    '/chats/../..//evil.example',
    'javascript:alert(1)',
    'evil.example',
    '/redirect?to=https://evil.example',
])
def test_return_to_never_redirects_off_site(client, as_user, return_to):
    response = client.get('/api/auth', query_string={'return_to': return_to}, headers=as_user(ALICE, SELLER))

    assert response.status_code == 302
    location = response.headers['Location']
    parsed = urlparse(location)
    assert parsed.scheme == '' and parsed.netloc == '', location
    assert location.startswith('/') and not location.startswith('//'), location
    assert '\\' not in location and '\t' not in location, location


# ---------------------------------------------------------------------------
# /api/auth/auth-status and /api/logout
# ---------------------------------------------------------------------------

def test_auth_status_anonymous(client):
    response = client.get('/api/auth/auth-status')
    assert response.status_code == 401
    assert response.get_json() == {'authenticated': False}


def test_auth_status_reports_roles(client, as_user):
    response = client.get('/api/auth/auth-status', headers=as_user(ALICE, ['sera_solutions_architect']))

    assert response.status_code == 200
    user = response.get_json()['user']
    assert user['id'] == ALICE
    assert user['is_solutions_architect'] is True
    assert user['is_sales_person'] is False
    assert user['is_sa_manager'] is False


def test_logout_in_alb_mode_clears_alb_cookies_and_redirects_to_cognito(client, as_user, test_config):
    test_config.update(COGNITO_DOMAIN='auth.example.com', COGNITO_CLIENT_ID='client-123',
                       AUTH_FRONTEND_URL='https://sera.example.com')

    response = client.get('/api/logout', headers=as_user(ALICE, SELLER))

    assert response.status_code == 302
    location = urlparse(response.headers['Location'])
    assert (location.scheme, location.netloc, location.path) == ('https', 'auth.example.com', '/logout')
    query = parse_qs(location.query)
    assert query['client_id'] == ['client-123']
    assert query['logout_uri'] == ['https://sera.example.com/logged-out']

    cookies = response.headers.getlist('Set-Cookie')
    cleared = [c for c in cookies if c.startswith('AWSELBAuthSessionCookie-')]
    assert sorted(c.split('=')[0] for c in cleared) == [f'AWSELBAuthSessionCookie-{i}' for i in range(4)]
    session_cookie = [c for c in cookies if c.startswith('sera_session=')]
    assert len(session_cookie) == 1
    for cookie in cleared + session_cookie:
        assert _expires_in_past(cookie), cookie


def _expires_in_past(set_cookie):
    from email.utils import parsedate_to_datetime
    from datetime import datetime, timezone
    attrs = dict(part.strip().split('=', 1) for part in set_cookie.split(';')[1:] if '=' in part)
    return parsedate_to_datetime(attrs['Expires']) < datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# AuthService
# ---------------------------------------------------------------------------

def test_alb_mode_ignores_session_without_alb_header(app):
    with app.test_request_context('/'):
        session['user_data'] = {'user_id': ALICE, 'email': ALICE, 'groups': SELLER}
        service = AuthService()
        assert service.get_current_user() is None
        assert service.is_authenticated() is False


def test_oauth2_mode_reads_user_from_session(app, test_config):
    test_config['AUTH_MODE'] = 'oauth2'
    with app.test_request_context('/'):
        session['user_data'] = {'user_id': ALICE, 'email': ALICE, 'groups': SELLER}
        user = AuthService().get_current_user()
    assert user.user_id == ALICE
    assert user.groups == SELLER


def test_oauth2_mode_without_session_is_anonymous(app, test_config):
    test_config['AUTH_MODE'] = 'oauth2'
    with app.test_request_context('/'):
        assert AuthService().get_current_user() is None


def test_unknown_auth_mode_is_anonymous(app, as_user, test_config):
    test_config['AUTH_MODE'] = 'something-else'
    with app.test_request_context('/', headers=as_user(ALICE, SELLER)):
        assert AuthService().get_current_user() is None


def test_production_refuses_to_start_without_auth_providers(app, test_config):
    test_config.update(AUTH_TYPE='none', RUN_MODE='PROD')
    with app.test_request_context('/'), pytest.raises(ValueError):
        AuthService()


def test_production_ignores_dev_bypass_flag(app, test_config):
    test_config.update(RUN_MODE='PROD', ENABLE_DEV_AUTH_BYPASS=True)
    with app.test_request_context('/'):
        assert AuthService().is_authenticated() is False


# ---------------------------------------------------------------------------
# ALBAuthProvider
# ---------------------------------------------------------------------------

def _alb_token(claims):
    import jwt
    return jwt.encode(claims, 'test-signing-key-at-least-32-bytes-long', algorithm='HS256')


def test_alb_groups_from_federated_claim_as_list(test_config):
    token = _alb_token({'email': ALICE, 'custom:groups': ['sera_solutions_architect']})
    user = ALBAuthProvider().get_user_from_headers({'x-amzn-oidc-data': token})
    assert user.groups == ['sera_solutions_architect']


def test_alb_malformed_groups_claim_is_not_authenticated(test_config):
    token = _alb_token({'email': ALICE, 'custom:groups': '[not json'})
    assert ALBAuthProvider().get_user_from_headers({'x-amzn-oidc-data': token}) is None


def test_alb_native_cognito_groups_come_from_the_user_pool(test_config):
    test_config.update(ENABLE_EXTERNAL_IDP='false', COGNITO_USER_POOL_ID='us-east-1_pool')
    cognito = MagicMock()
    cognito.admin_list_groups_for_user.return_value = {'Groups': [{'GroupName': 'sera_sa_manager'}]}
    # A groups claim in the token must be ignored for native Cognito users.
    token = _alb_token({'email': ALICE, 'cognito:username': 'alice', 'custom:groups': '["sera_sa_manager_fake"]'})

    with patch('backend.services.alb_auth_provider.boto3.client', return_value=cognito):
        user = ALBAuthProvider().get_user_from_headers({'x-amzn-oidc-data': token})

    cognito.admin_list_groups_for_user.assert_called_once_with(UserPoolId='us-east-1_pool', Username='alice')
    assert user.groups == ['sera_sa_manager']


def test_alb_native_cognito_lookup_failure_gives_no_roles(test_config):
    test_config.update(ENABLE_EXTERNAL_IDP='false', COGNITO_USER_POOL_ID='us-east-1_pool')
    cognito = MagicMock()
    cognito.admin_list_groups_for_user.side_effect = RuntimeError('throttled')
    token = _alb_token({'email': ALICE, 'cognito:username': 'alice'})

    with patch('backend.services.alb_auth_provider.boto3.client', return_value=cognito):
        user = ALBAuthProvider().get_user_from_headers({'x-amzn-oidc-data': token})

    assert user.groups == []


def test_alb_native_user_without_role_is_refused(client, test_config):
    test_config.update(ENABLE_EXTERNAL_IDP='false', COGNITO_USER_POOL_ID='us-east-1_pool')
    cognito = MagicMock()
    cognito.admin_list_groups_for_user.return_value = {'Groups': []}
    headers = {'x-amzn-oidc-data': _alb_token({'email': ALICE, 'cognito:username': 'alice'}),
               'Accept': 'application/json'}

    with patch('backend.services.alb_auth_provider.boto3.client', return_value=cognito):
        response = client.get('/api/user/is-sa', headers=headers)

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# OAuth2Provider (used when AUTH_MODE=oauth2)
# ---------------------------------------------------------------------------

@pytest.fixture
def oauth2(app, test_config):
    """An OAuth2Provider with a fake authlib client; yields inside a request context."""
    test_config['OAUTH2_GROUP_MAPPINGS'] = {'idp-guid-sa': 'sera_solutions_architect'}
    from backend.services.oauth2_provider import OAuth2Provider

    def factory(path='/api/callback'):
        ctx = app.test_request_context(path)
        ctx.push()
        provider = OAuth2Provider()
        provider.client = MagicMock()
        provider.client.parse_id_token.return_value = {
            'cognito:username': 'alice', 'email': ALICE, 'given_name': 'Alice',
            'cognito:groups': ['idp-guid-sa', 'sera_sales_person'],
        }
        provider.client.authorize_access_token.return_value = {'access_token': 'a', 'id_token': 'x.y.z'}
        contexts.append(ctx)
        return provider

    contexts = []
    yield factory
    for ctx in reversed(contexts):
        ctx.pop()


def _store_state(state='expected-state', age_seconds=0):
    session['oauth_state'] = state
    session['oauth_state_timestamp'] = time.time() - age_seconds


def test_oauth2_callback_with_valid_state_returns_mapped_user(oauth2):
    provider = oauth2('/api/callback?state=expected-state&code=c')
    _store_state()

    user = provider.handle_callback({})

    assert user.user_id == 'alice'
    assert user.groups == ['sera_solutions_architect', 'sera_sales_person']
    assert 'oauth_state' not in session, 'state must be single-use'


@pytest.mark.parametrize('path,stored,age', [
    ('/api/callback?code=c', 'expected-state', 0),                      # no state in request
    ('/api/callback?state=other&code=c', 'expected-state', 0),          # state mismatch
    ('/api/callback?state=expected-state&code=c', None, 0),             # nothing stored
    ('/api/callback?state=expected-state&code=c', 'expected-state', 601),  # older than 10 minutes
], ids=['missing', 'mismatch', 'not-stored', 'expired'])
def test_oauth2_callback_rejects_bad_state_before_token_exchange(oauth2, path, stored, age):
    provider = oauth2(path)
    if stored:
        _store_state(stored, age)

    assert provider.handle_callback({}) is None
    provider.client.authorize_access_token.assert_not_called()


def test_oauth2_state_cannot_be_replayed(oauth2):
    provider = oauth2('/api/callback?state=expected-state&code=c')
    _store_state()

    assert provider.handle_callback({}) is not None
    assert provider.handle_callback({}) is None


def test_oauth2_login_url_stores_state_and_sends_it(oauth2):
    provider = oauth2('/api/auth')
    provider.client.authorize_redirect.return_value = MagicMock(location='https://idp/authorize?x')

    assert provider.get_login_url() == 'https://idp/authorize?x'

    sent_state = provider.client.authorize_redirect.call_args.kwargs['state']
    assert sent_state == session['oauth_state']
    assert len(sent_state) >= 32


def test_oauth2_login_url_requires_redirect_uri(oauth2, test_config):
    test_config['OAUTH2_SETTINGS'] = {**test_config['OAUTH2_SETTINGS'], 'redirect_uri': ''}
    provider = oauth2('/api/auth')
    with pytest.raises(ValueError):
        provider.get_login_url()


def test_oauth2_user_requires_email(oauth2):
    provider = oauth2()
    provider.client.parse_id_token.return_value = {'cognito:username': 'alice'}
    assert provider._extract_user_from_token({'id_token': 'x.y.z'}) is None


def test_oauth2_single_group_string_is_accepted(oauth2):
    provider = oauth2()
    provider.client.parse_id_token.return_value = {'email': ALICE, 'cognito:groups': 'idp-guid-sa'}
    assert provider._extract_user_from_token({'id_token': 'x.y.z'}).groups == ['sera_solutions_architect']


def test_oauth2_falls_back_to_decoding_id_token(oauth2):
    provider = oauth2()
    provider.client.parse_id_token.side_effect = RuntimeError('jwks unavailable')
    payload = base64.urlsafe_b64encode(json.dumps({'email': ALICE, 'sub': 'abc'}).encode()).decode().rstrip('=')

    user = provider._extract_user_from_token({'id_token': f'h.{payload}.s'})

    assert user.email == ALICE
    assert user.user_id == ALICE


@pytest.mark.parametrize('token', ['', 'a.b', 'a.!!!.c', 'a.' + base64.urlsafe_b64encode(b'not json').decode() + '.c'])
def test_oauth2_decode_rejects_malformed_tokens(oauth2, token):
    assert oauth2()._decode_jwt_payload(token) is None


def test_oauth2_logout_url(oauth2, test_config):
    test_config['OAUTH2_SETTINGS'] = {**test_config['OAUTH2_SETTINGS'],
                                      'end_session_endpoint': 'https://auth.example.com/logout'}
    provider = oauth2()

    url = urlparse(provider.get_logout_url(post_logout_redirect_uri='https://sera.example.com/logged-out'))

    assert (url.netloc, url.path) == ('auth.example.com', '/logout')
    assert parse_qs(url.query) == {'client_id': ['cognito_client_id'],
                                   'logout_uri': ['https://sera.example.com/logged-out']}


# ---------------------------------------------------------------------------
# AuthService login, callback and logout, and the /api/callback route
# ---------------------------------------------------------------------------

def _service_with(provider):
    service = AuthService.__new__(AuthService)
    service.providers = {'oauth2': provider}
    return service


def test_get_provider_by_name_and_default(app):
    first, second = MagicMock(), MagicMock()
    service = AuthService.__new__(AuthService)
    service.providers = {'oauth2': first, 'saml': second}

    assert service.get_provider('saml') is second
    assert service.get_provider() is first
    assert service.get_provider('unknown') is first


def test_initiate_login_without_providers_returns_error_page(app):
    service = AuthService.__new__(AuthService)
    service.providers = {}
    assert service.initiate_login() == '/login?error=no_auth_provider'


def test_handle_callback_success_creates_session(app):
    from backend.models.user import User
    provider = MagicMock()
    provider.handle_callback.return_value = User(ALICE, ALICE, 'Alice', groups=SELLER)

    with app.test_request_context('/api/callback'):
        ok, user, error = _service_with(provider).handle_callback('oauth2', {'code': 'c'})
        assert (ok, user.user_id, error) == (True, ALICE, '')
        assert session['user_id'] == ALICE
        assert session['group_membership'] == SELLER


@pytest.mark.parametrize('outcome', [None, RuntimeError('idp down')], ids=['rejected', 'error'])
def test_handle_callback_failure_creates_no_session(app, outcome):
    provider = MagicMock()
    if isinstance(outcome, Exception):
        provider.handle_callback.side_effect = outcome
    else:
        provider.handle_callback.return_value = outcome

    with app.test_request_context('/api/callback'):
        ok, user, error = _service_with(provider).handle_callback('oauth2', {})
        assert ok is False and user is None and error
        assert 'user_id' not in session


def test_service_logout_clears_session_and_returns_provider_url(app):
    provider = MagicMock()
    provider.get_logout_url.return_value = 'https://idp/logout'

    with app.test_request_context('/api/logout'):
        session['user_id'] = ALICE
        assert _service_with(provider).logout('oauth2') == 'https://idp/logout'
        assert 'user_id' not in session


def test_callback_route_redirects_to_frontend_on_success(client, test_config):
    from backend.models.user import User
    test_config['AUTH_FRONTEND_URL'] = 'https://sera.example.com'
    result = (True, User(ALICE, ALICE, groups=SELLER), '')

    with patch('backend.services.auth_service.AuthService.handle_callback', return_value=result):
        response = client.get('/api/callback?code=c&state=s')

    assert response.status_code == 302
    assert response.headers['Location'] == 'https://sera.example.com'


def test_callback_route_sends_failures_back_to_login(client):
    with patch('backend.services.auth_service.AuthService.handle_callback',
               return_value=(False, None, 'Authentication failed')):
        response = client.get('/api/callback?code=c&state=s')

    assert response.status_code == 302
    location = urlparse(response.headers['Location'])
    assert (location.netloc, location.path) == ('', '/api/auth')
    assert parse_qs(location.query)['error'] == ['callback_failed']
