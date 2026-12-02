"""Access-control tests for chat-scoped API routes.

Cast:
- Alice: seller who owns the chat.
- Bob: another seller, no relationship to Alice.
- Carol: solutions architect who supports Alice.
- Dave: solutions architect with no support relationship to Alice.

Requests from a non-localhost address so the Nova Act localhost exemption
never applies unless a test asks for it.
"""

import pytest

from backend.models import chat as chat_model
from backend.models.support_relationship import add_support_member, user_supports_seller

ALICE = 'alice@example.com'
BOB = 'bob@example.com'
CAROL = 'carol@example.com'
DAVE = 'dave@example.com'

SELLER = ['sera_sales_person']
SA = ['sera_solutions_architect']

CHAT = 'chat-alice-1'
REMOTE = {'REMOTE_ADDR': '10.0.1.25'}


@pytest.fixture
def alice_chat(aws):
    record = {
        'chat_id': CHAT,
        'user_id': ALICE,
        'assistant_persona': 'aws_solutions',
        'customer_persona': 'startup',
        'interaction_method': 'chat',
        'timestamp': '2026-01-01T00:00:00',
        'stage': 'SOLUTION_PROPOSED',
        'created_at': '2026-01-01T00:00:00',
        'updated_at': '2026-01-01T00:00:00',
        'chat_name': 'Alice chat',
        'review_status': 'requested',
        'messages': [{'role': 'user', 'content': 'hello'}],
    }
    chat_model.save_chat(record)
    add_support_member(ALICE, CAROL, 'solution_architect')
    return record


@pytest.fixture
def call(client, as_user):
    def _call(method, path, user, groups, json=None):
        return client.open(path, method=method, json=json, headers=as_user(user, groups),
                           environ_base=REMOTE)
    return _call


def current_chat():
    return chat_model.get_chat_by_chat_id(CHAT)


def table_snapshot():
    """Every item in the chats table, exactly as stored."""
    import boto3
    from conftest import CHATS_TABLE
    items = boto3.client('dynamodb').scan(TableName=CHATS_TABLE)['Items']
    return sorted(items, key=lambda item: (item['user_id']['S'], item['timestamp']['S']))


# ---------------------------------------------------------------------------
# Users with no access to the chat are refused
# ---------------------------------------------------------------------------

DENIED_ROUTES = [
    ('GET', f'/api/chats/{CHAT}', None),
    ('GET', f'/api/chats/{CHAT}/stage', None),
    ('PUT', f'/api/chats/{CHAT}/name', {'name': 'hijacked'}),
    ('DELETE', f'/api/chats/{CHAT}', None),
    ('POST', f'/api/chats/{CHAT}/feedback', {'type': 'negative', 'provider': 'User'}),
    ('GET', f'/api/chats/{CHAT}/documents', None),
    ('GET', f'/api/chats/{CHAT}/documents/doc1', None),
    ('POST', f'/api/chats/{CHAT}/documents/doc1/approve', {}),
    ('GET', f'/api/chats/{CHAT}/documents/doc1/download', None),
    ('POST', f'/api/chats/{CHAT}/upload', None),
    ('GET', f'/api/chats/{CHAT}/documents/diagram/s3_signedurl/d.png', None),
    ('GET', f'/api/chats/{CHAT}/documents/diagram/cf_signedurl/d.png', None),
    ('GET', f'/api/chats/{CHAT}/documents/sow/cf_signedurl/s.docx', None),
    ('GET', f'/api/chats/{CHAT}/documents/pricing/cf_signedurl/p.csv', None),
    ('GET', f'/api/chats/{CHAT}/documents/cloudformation/cf_signedurl/t.yaml', None),
    ('GET', f'/api/chats/{CHAT}/documents/wafr/cf_signedurl/w.docx', None),
    ('GET', f'/api/chats/{CHAT}/documents/uploads/cf_signedurl/u.pdf', None),
    ('GET', f'/api/chats/{CHAT}/documents/cf_signedurl/uploads/u.pdf', None),
    ('GET', f'/api/diagram-code/{CHAT}', None),
    ('PUT', f'/api/diagram-code/{CHAT}', {'code': 'malicious'}),
    ('GET', f'/api/sa-review/preview-approval/{CHAT}', None),
    ('GET', f'/api/sa-review/notification/{CHAT}', None),
    ('POST', '/api/sa-review/request', {'chat_id': CHAT}),
    ('POST', '/api/sa-review/cancel-request', {'chat_id': CHAT}),
    ('GET', f'/api/nova/status/job-1?chat_id={CHAT}', None),
    ('POST', '/api/nova/execute',
     {'chat_id': CHAT, 'instructions': {'actions': [{'action': 'click'}]}}),
]


@pytest.mark.usefixtures('alice_chat')
@pytest.mark.parametrize('user,groups', [(BOB, SELLER), (DAVE, SA)], ids=['other-seller', 'unrelated-sa'])
@pytest.mark.parametrize('method,path,body', DENIED_ROUTES,
                         ids=[f'{m} {p.replace(CHAT, "{chat}")}' for m, p, _ in DENIED_ROUTES])
def test_user_without_access_is_refused(call, user, groups, method, path, body):
    response = call(method, path, user, groups, json=body)
    assert response.status_code in (403, 404), response.get_data(as_text=True)[:200]


@pytest.mark.usefixtures('alice_chat')
@pytest.mark.parametrize('method,path,body', [
    ('PUT', f'/api/chats/{CHAT}/name', {'name': 'hijacked'}),
    ('PUT', f'/api/chats/{CHAT}/stage', {'stage': 'INITIAL'}),
    ('DELETE', f'/api/chats/{CHAT}', None),
    ('POST', f'/api/chats/{CHAT}/feedback', {'type': 'negative', 'provider': 'User'}),
    ('POST', '/api/sa-review/request', {'chat_id': CHAT}),
    ('POST', '/api/sa-review/cancel-request', {'chat_id': CHAT}),
    ('POST', '/api/sa-review/dismiss', {'chat_id': CHAT}),
    ('POST', '/api/sa-review/merge', {'chat_id': CHAT}),
], ids=lambda v: v if isinstance(v, str) else None)
def test_refused_write_leaves_chat_unchanged(call, method, path, body):
    before = table_snapshot()

    response = call(method, path, BOB, SELLER, json=body)

    assert response.status_code >= 400
    assert table_snapshot() == before


@pytest.mark.usefixtures('alice_chat')
def test_refused_message_is_not_added_to_chat(call):
    before = table_snapshot()

    response = call('POST', f'/api/chats/{CHAT}/messages', BOB, SELLER, json={'message': 'injected'})

    assert response.status_code >= 400
    assert table_snapshot() == before


# ---------------------------------------------------------------------------
# Users with access are allowed
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures('alice_chat')
@pytest.mark.parametrize('path', [
    f'/api/chats/{CHAT}',
    f'/api/chats/{CHAT}/stage',
    f'/api/chats/{CHAT}/documents',
    f'/api/chats/{CHAT}/documents/diagram/s3_signedurl/d.png',
    f'/api/sa-review/preview-approval/{CHAT}',
    f'/api/sa-review/notification/{CHAT}',
])
def test_owner_can_read(call, path):
    assert call('GET', path, ALICE, SELLER).status_code == 200


@pytest.mark.usefixtures('alice_chat')
@pytest.mark.parametrize('path', [
    f'/api/chats/{CHAT}/documents',
    f'/api/sa-review/preview-approval/{CHAT}',
    f'/api/sa-review/notification/{CHAT}',
])
def test_supporting_sa_can_read_during_review(call, path):
    assert call('GET', path, CAROL, SA).status_code == 200


def test_supporting_sa_needs_an_active_review_to_read_documents(call, alice_chat):
    chat_model.save_chat({**alice_chat, 'review_status': 'completed'})

    response = call('GET', f'/api/chats/{CHAT}/documents', CAROL, SA)

    assert response.status_code == 404


@pytest.mark.usefixtures('alice_chat')
def test_owner_can_rename(call):
    response = call('PUT', f'/api/chats/{CHAT}/name', ALICE, SELLER, json={'name': 'Renamed'})

    assert response.status_code == 200
    assert current_chat()['chat_name'] == 'Renamed'


# ---------------------------------------------------------------------------
# SA review workflow
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures('alice_chat')
@pytest.mark.parametrize('user,groups', [(BOB, SELLER), (DAVE, SA), (ALICE, SELLER)],
                         ids=['other-seller', 'unrelated-sa', 'owner-is-not-an-sa'])
def test_only_a_supporting_sa_can_start_a_review(call, user, groups):
    response = call('POST', f'/api/sa-review/start/{CHAT}', user, groups)

    assert response.status_code == 404


@pytest.mark.usefixtures('alice_chat')
def test_supporting_sa_can_start_a_review(call):
    response = call('POST', f'/api/sa-review/start/{CHAT}', CAROL, SA)

    assert response.status_code == 200
    body = response.get_json()
    assert body['success'] is True
    assert body['sa_copy_chat_id'] != CHAT


@pytest.mark.usefixtures('alice_chat')
@pytest.mark.parametrize('action', ['mark_ready', 'complete_no_changes', 'reject', 'reassign'])
def test_only_the_reviewing_sa_can_act_on_a_review_copy(call, action):
    copy_id = call('POST', f'/api/sa-review/start/{CHAT}', CAROL, SA).get_json()['sa_copy_chat_id']

    response = call('POST', '/api/sa-review/actions', DAVE, SA,
                    json={'action': action, 'sa_copy_chat_id': copy_id})

    assert response.status_code == 400
    assert 'not owned' in response.get_json()['error']


# ---------------------------------------------------------------------------
# Support relationships
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures('alice_chat')
def test_seller_can_only_add_supporters_to_their_own_account(call):
    response = call('POST', '/api/support/add', BOB, SELLER,
                    json={'support_member_id': DAVE, 'seller_id': ALICE})

    assert response.status_code == 200
    assert user_supports_seller(DAVE, BOB) is True
    assert user_supports_seller(DAVE, ALICE) is False


@pytest.mark.usefixtures('alice_chat')
def test_seller_cannot_remove_someone_elses_supporter(call):
    call('POST', '/api/support/remove', BOB, SELLER, json={'support_member_id': CAROL})

    assert user_supports_seller(CAROL, ALICE) is True


@pytest.mark.usefixtures('aws')
@pytest.mark.parametrize('member_id', ['', 'a b', 'x' * 257, '<script>', 'name;drop'])
def test_add_support_rejects_invalid_member_id(call, member_id):
    response = call('POST', '/api/support/add', BOB, SELLER, json={'support_member_id': member_id})
    assert response.status_code == 400


@pytest.mark.usefixtures('aws')
def test_add_support_rejects_unknown_role(call):
    response = call('POST', '/api/support/add', BOB, SELLER,
                    json={'support_member_id': CAROL, 'support_member_role': 'admin'})
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# Nova Act
# ---------------------------------------------------------------------------

NOVA_BODY = {'chat_id': CHAT, 'instructions': {'actions': [{'action': 'click'}]}}


@pytest.fixture
def alice_job(alice_chat):
    chat_model.update_chat_document(CHAT, 'job-1', {
        'document_type': 'calculator_link', 'status': 'completed', 'result': 'https://calculator.aws/#/estimate?id=secret',
    })
    return 'job-1'


@pytest.mark.parametrize('user,groups', [(BOB, SELLER), (DAVE, SA)], ids=['other-seller', 'unrelated-sa'])
def test_nova_job_status_is_refused_without_access(call, alice_job, user, groups):
    response = call('GET', f'/api/nova/status/{alice_job}?chat_id={CHAT}', user, groups)

    assert response.status_code == 403
    assert 'secret' not in response.get_data(as_text=True)


@pytest.mark.parametrize('user,groups', [(ALICE, SELLER), (CAROL, SA)], ids=['owner', 'supporting-sa'])
def test_nova_job_status_is_allowed_with_access(call, alice_job, user, groups):
    response = call('GET', f'/api/nova/status/{alice_job}?chat_id={CHAT}', user, groups)

    assert response.status_code == 200
    assert response.get_json()['status'] == 'completed'


@pytest.mark.usefixtures('alice_chat')
def test_nova_execute_requires_login_from_remote_address(client):
    response = client.post('/api/nova/execute', json=NOVA_BODY,
                           headers={'Accept': 'application/json'}, environ_base=REMOTE)
    assert response.status_code == 401


@pytest.mark.usefixtures('alice_chat')
def test_nova_execute_ignores_spoofed_forwarded_for(client):
    headers = {'Accept': 'application/json', 'X-Forwarded-For': '127.0.0.1', 'X-Real-IP': '127.0.0.1'}
    response = client.post('/api/nova/execute', json=NOVA_BODY, headers=headers, environ_base=REMOTE)
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('value,expected', [
    (None, None),
    ('', None),
    ('3HL4kqtJlcpXroDTDmJ.rmSpXd3dIbrHY', '3HL4kqtJlcpXroDTDmJ.rmSpXd3dIbrHY'),
    ('null', 'null'),
    ('a' * 128, 'a' * 128),
    ('a' * 129, False),
    ('../../etc/passwd', False),
    ('abc&x=1', False),
    ('abc def', False),
])
def test_validate_version_id(value, expected):
    from backend.routes.file_routes import _validate_version_id
    assert _validate_version_id(value) == expected
