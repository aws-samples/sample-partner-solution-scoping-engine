"""Route tests for backend/routes/chat_routes.py, including the full message flow.

The message flow runs the real chat_routes -> chat_service -> BedrockService
path with a scripted Bedrock client (bedrock_fakes.py).
"""

import io
import json
import zipfile
from unittest.mock import AsyncMock, patch

import boto3
import pytest

from backend.models import chat
from backend.models.support_relationship import add_support_member
from backend.services.bedrock_service import BedrockService
from bedrock_fakes import fake_client, fake_mcp, text_turn, tool_turn

ALICE = 'alice@example.com'
BOB = 'bob@example.com'
CAROL = 'carol@example.com'
SELLER = ['sera_sales_person']
SA = ['sera_solutions_architect']
REMOTE = {'REMOTE_ADDR': '10.0.1.25'}


_counter = iter(range(10_000))


def save(chat_id, user_id=ALICE, timestamp=None, **extra):
    timestamp = timestamp or f'2026-01-01T00:00:00.{next(_counter):06d}'
    data = {'chat_id': chat_id, 'user_id': user_id, 'assistant_persona': 'aws_solutions_assistant',
            'customer_persona': 'partner', 'interaction_method': 'chat', 'timestamp': timestamp,
            'stage': 'INITIAL', 'created_at': timestamp, 'updated_at': timestamp, 'chat_name': chat_id}
    data.update(extra)
    chat.save_chat(data)


@pytest.fixture
def call(client, as_user):
    def _call(method, path, user=ALICE, groups=SELLER, **kwargs):
        kwargs.setdefault('environ_base', REMOTE)
        return client.open(path, method=method, headers=as_user(user, groups), **kwargs)
    return _call


def customer_persona_id():
    from backend.config.personas import PersonaManager
    return next(pid for pid, p in PersonaManager().customer_personas.items() if p.active == 'YES')


# ---------------------------------------------------------------------------
# POST /api/chats
# ---------------------------------------------------------------------------

class TestCreateChat:
    @pytest.fixture
    def body(self):
        return {'assistant_persona': 'aws_solutions_assistant', 'customer_persona': customer_persona_id(),
                'interaction_method': 'email', 'chat_name': '  Acme backup  '}

    def test_creates_and_stores_the_chat(self, call, aws, body):
        response = call('POST', '/api/chats', json=body)

        assert response.status_code == 201
        created = response.get_json()
        assert created['userId'] == ALICE and created['stage'] == 'INITIAL' and created['chatName'] == 'Acme backup'
        stored = chat.get_chat_by_chat_id(created['chatId'])
        assert (stored['user_id'], stored['interaction_method'], stored['chat_name']) == (ALICE, 'email', 'Acme backup')

    def test_accepts_camel_case_and_option_objects(self, call, aws):
        response = call('POST', '/api/chats', json={
            'assistantPersona': {'value': 'aws_solutions_assistant'},
            'customerPersona': {'value': customer_persona_id()},
            'interactionMethod': 'phone'})
        assert response.status_code == 201

    def test_default_name(self, call, aws, body):
        body['chat_name'] = ''
        created = call('POST', '/api/chats', json=body).get_json()
        assert created['chatName'].startswith(f"Chat-{created['chatId'][-5:]}-dated-")

    @pytest.mark.parametrize('change,error', [
        ({'assistant_persona': None}, 'Missing required fields: assistant_persona'),
        ({'customer_persona': None, 'interaction_method': None}, 'Missing required fields: customer_persona, interaction_method'),
        ({'assistant_persona': 'nope'}, 'Invalid assistant persona'),
        ({'customer_persona': 'nope'}, 'Invalid customer persona'),
        ({'interaction_method': 'carrier pigeon'}, 'Invalid interaction method'),
        ({'assistant_persona': {'label': 'x'}}, 'Assistant persona object missing value field'),
        ({'customer_persona': {'label': 'x'}}, 'Customer persona object missing value field'),
    ])
    def test_validation(self, call, aws, body, change, error):
        body.update(change)
        response = call('POST', '/api/chats', json=body)
        assert response.status_code == 400
        assert response.get_json()['error'] == error

    def test_missing_body(self, call, aws):
        response = call('POST', '/api/chats', data='null', content_type='application/json')
        assert response.status_code == 400


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures('aws')
class TestListChats:
    def test_only_own_chats_in_list_format(self, call):
        save('a', updated_at='2026-01-03')
        save('b', updated_at='2026-01-05')
        save('bobs', user_id=BOB)

        body = call('GET', '/api/chats').get_json()

        assert body['total'] == 2
        assert [c['chatId'] for c in body['chats']] == ['b', 'a']
        assert set(body['chats'][0]) == {'chatId', 'chatName', 'stage', 'userId', 'createdAt', 'updatedAt'}

    def test_pagination(self, call):
        for i in range(5):
            save(f'c{i}', updated_at=f'2026-01-0{i + 1}')
        body = call('GET', '/api/chats?limit=2&offset=1').get_json()
        assert body['total'] == 5
        assert [c['chatId'] for c in body['chats']] == ['c3', 'c2']

    @pytest.mark.parametrize('stage_filter,expected', [
        ('SOLUTION_PROPOSED', {'proposed'}),
        ('SOLUTION_FINALIZED', {'finalized', 'merged'}),
        ('NOT_FINALIZED', {'initial', 'proposed', 'merged'}),
        ('UNKNOWN', {'initial', 'proposed', 'finalized', 'merged'}),
    ])
    def test_stage_filters(self, call, stage_filter, expected):
        save('initial')
        save('proposed', stage='SOLUTION_PROPOSED')
        save('finalized', stage='SOLUTION_FINALIZED')
        save('merged', review_status='merged')

        chats = call('GET', f'/api/chats?stage={stage_filter}').get_json()['chats']

        assert {c['chatId'] for c in chats} == expected

    def test_review_queue_is_empty_for_sellers(self, call):
        save('bobs', user_id=BOB, review_status='requested')
        assert call('GET', '/api/chats?stage=SOLUTION_REVIEW').get_json()['chats'] == []

    def test_review_queue_for_sas_shows_only_supported_sellers(self, call):
        add_support_member(ALICE, CAROL)
        save('alice-requested', review_status='requested')
        save('alice-other', review_status='in_progress')
        save('bob-requested', user_id=BOB, review_status='requested')
        save('carol-own', user_id=CAROL, review_status='requested')

        chats = call('GET', '/api/chats?stage=SOLUTION_REVIEW', user=CAROL, groups=SA).get_json()['chats']

        assert [c['chatId'] for c in chats] == ['alice-requested']

    def test_recent_chats_exclude_sa_copies_and_stop_at_five(self, call):
        for i in range(6):
            save(f'c{i}', updated_at=f'2026-01-0{i + 1}')
        save('copy', updated_at='2026-02-01', source_chat_id='x')

        recent = call('GET', '/api/chats/recent').get_json()

        assert [c['chatId'] for c in recent] == ['c5', 'c4', 'c3', 'c2', 'c1']
        assert set(recent[0]) == {'chatId', 'chatName', 'updatedAt', 'stage'}

    def test_reviews_list_only_sa_copies(self, call):
        save('own')
        save('copy-1', updated_at='2026-01-02', source_chat_id='orig-1', review_status='in_progress')
        save('copy-2', updated_at='2026-01-03', source_chat_id='orig-2', review_status='ready_for_user')

        body = call('GET', '/api/chats/reviews?limit=1', user=ALICE).get_json()

        assert body['total'] == 1
        assert body['chats'] == [{'chatId': 'copy-2', 'chatName': 'copy-2', 'updatedAt': '2026-01-03',
                                  'stage': 'INITIAL', 'reviewStatus': 'ready_for_user', 'sourceChatId': 'orig-2'}]


# ---------------------------------------------------------------------------
# Single chat
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures('aws')
class TestSingleChat:
    def test_get_returns_the_whole_chat(self, call):
        save('c1', messages=[{'role': 'user', 'content': 'hi'}])
        body = call('GET', '/api/chats/c1').get_json()
        assert body['chat_id'] == 'c1' and body['is_sa_copy'] is False
        assert body['messages'][0]['M']['content'] == {'S': 'hi'}

    def test_supporter_can_read(self, call):
        save('c1')
        add_support_member(ALICE, CAROL)
        assert call('GET', '/api/chats/c1', user=CAROL, groups=SA).status_code == 200

    def test_get_unknown(self, call):
        assert call('GET', '/api/chats/nope').status_code == 404

    def test_stage(self, call):
        save('c1')
        assert call('GET', '/api/chats/c1/stage').get_json() == {'chatId': 'c1', 'stage': 'INITIAL'}
        assert call('PUT', '/api/chats/c1/stage', json={'stage': 'SOLUTION_PROPOSED'}).get_json() == {
            'chatId': 'c1', 'stage': 'SOLUTION_PROPOSED'}
        assert call('PUT', '/api/chats/c1/stage', json={}).status_code == 400

    def test_rename_trims_to_50_characters(self, call):
        save('c1')
        response = call('PUT', '/api/chats/c1/name', json={'name': 'x' * 80})
        assert response.get_json() == {'chatId': 'c1', 'chatName': 'x' * 50}
        assert call('PUT', '/api/chats/c1/name', json={'name': ''}).status_code == 400
        assert call('PUT', '/api/chats/nope/name', json={'name': 'y'}).status_code == 404

    def test_delete(self, call):
        save('c1')
        assert call('DELETE', '/api/chats/c1').get_json() == {'success': True, 'message': 'Chat deleted successfully'}
        assert chat.get_chat_by_chat_id('c1') is None
        assert call('DELETE', '/api/chats/c1').status_code == 404

    def test_new_messages_poll(self, call):
        assert call('GET', '/api/chats/c1/new-messages').get_json() == {'has_new_messages': False}


@pytest.mark.usefixtures('aws')
class TestFeedback:
    @pytest.mark.parametrize('body,error', [
        ({'type': 'positive'}, 'Feedback type and provider are required'),
        ({'type': 'meh', 'provider': 'User'}, "Feedback type must be 'positive' or 'negative'"),
        ({'type': 'positive', 'provider': 'Robot'}, "Feedback provider must be 'User', 'Partner', or 'Customer'"),
    ])
    def test_validation(self, call, body, error):
        save('c1', stage='SOLUTION_PROPOSED')
        response = call('POST', '/api/chats/c1/feedback', json=body)
        assert response.status_code == 400 and response.get_json()['error'] == error

    def test_needs_a_proposed_or_finalized_solution(self, call):
        save('c1', stage='GATHERING_INFO')
        response = call('POST', '/api/chats/c1/feedback', json={'type': 'positive', 'provider': 'User'})
        assert response.status_code == 400

    @pytest.mark.parametrize('stage', ['SOLUTION_PROPOSED', 'SOLUTION_FINALIZED'])
    def test_saves_feedback(self, call, stage):
        save('c1', stage=stage)
        response = call('POST', '/api/chats/c1/feedback', json={'type': 'negative', 'provider': 'Customer', 'detail': 'too pricey'})
        assert response.get_json() == {'chatId': 'c1', 'feedback': {'type': 'negative', 'provider': 'Customer', 'detail': 'too pricey'}}

    def test_sa_feedback_requires_an_sa(self, call):
        save('c1')
        assert call('POST', '/api/chats/c1/sa-feedback', json={'type': 'positive'}).status_code == 403

    @pytest.mark.parametrize('body', [{}, {'type': 'great'}])
    def test_sa_feedback_validation(self, call, body):
        save('c1')
        add_support_member(ALICE, CAROL)
        assert call('POST', '/api/chats/c1/sa-feedback', user=CAROL, groups=SA, json=body).status_code == 400


def test_approval_download_zips_the_approved_documents(call, aws, test_config):
    bucket = test_config['S3_UPLOAD_BUCKET']
    s3 = boto3.client('s3')
    s3.put_object(Bucket=bucket, Key='c1/sow/SOW.docx', Body=b'sow')
    s3.put_object(Bucket=bucket, Key='c1/diagram.png', Body=b'png')
    save('c1', documents={'d1': {'s3_key': 'c1/sow/SOW.docx'}, 'd2': {'s3_key': 'c1/diagram.png'}},
         approvals=[{'approval_id': 'ap1', 'document_ids': ['d1', 'd2']}])

    response = call('GET', '/api/chats/c1/approvals/ap1/download')

    assert response.status_code == 200
    assert response.headers['Content-Type'] == 'application/zip'
    assert 'approval_ap1_documents.zip' in response.headers['Content-Disposition']
    with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
        assert {name: archive.read(name) for name in archive.namelist()} == {'SOW.docx': b'sow', 'diagram.png': b'png'}
    assert call('GET', '/api/chats/c1/approvals/nope/download').status_code == 404


# ---------------------------------------------------------------------------
# POST /api/chats/<id>/messages: the full message flow
# ---------------------------------------------------------------------------

MCP_TOOLS = [{'toolSpec': {'name': 'generate_diagram', 'description': 'd', 'inputSchema': {'json': {'type': 'object'}}}}]


@pytest.fixture
def bedrock(test_config):
    """Plug a scripted Bedrock into chat_service; returns a setter for the turns."""
    state = {}

    def script(*turns, mcp_results=()):
        state['client'] = fake_client(*turns)
        service = BedrockService(state['client'], 'test-model', fake_mcp(*mcp_results))
        service.token_usage_logger = None
        state['service'] = service
        return state['client']

    manager = AsyncMock()
    manager.get_tools.return_value = MCP_TOOLS
    with patch('backend.services.chat_service.get_bedrock_service', side_effect=lambda: state['service']), \
         patch('backend.services.chat_service.get_mcp_manager', return_value=manager):
        yield script


def messages_of(chat_id):
    return [(m['M']['role']['S'], m['M']['content']['S']) for m in chat.get_chat_by_chat_id(chat_id)['messages']]


@pytest.mark.usefixtures('aws')
class TestSendMessage:
    def test_requires_a_message_or_files(self, call, bedrock):
        save('c1')
        response = call('POST', '/api/chats/c1/messages', json={'message': '   '})
        assert response.status_code == 400

    def test_text_message_round_trip(self, call, bedrock):
        save('c1', messages=[{'message_id': 'm0', 'role': 'user', 'content': 'earlier question'},
                             {'message_id': 'm1', 'role': 'assistant', 'content': 'earlier answer'},
                             {'message_id': 'm2', 'role': 'system', 'content': 'Review requested'}])
        client = bedrock(text_turn('Use AWS ', 'Backup.'))

        response = call('POST', '/api/chats/c1/messages', json={'message': 'How do I back up 60TB?'})

        assert response.status_code == 200 and response.mimetype == 'text/plain'
        assert response.get_data(as_text=True) == 'Use AWS Backup.\n'

        sent = client.converse_stream.call_args.kwargs
        assert [m['role'] for m in sent['messages']] == ['user', 'assistant', 'user']
        assert sent['messages'][-1]['content'] == [{'text': 'How do I back up 60TB?'}]
        system = sent['system'][0]['text']
        assert 'speaking with Test who is seller' in system
        assert 'always use this exact chat session ID: c1' in system
        assert 'CURRENT CONVERSATION STAGE: INITIAL' in system
        tool_names = [t['toolSpec']['name'] for t in sent['toolConfig']['tools']]
        assert tool_names == ['generate_diagram', 'update_conversation_stage']

        assert messages_of('c1')[-2:] == [('user', 'How do I back up 60TB?'), ('assistant', 'Use AWS Backup.\n')]

    def test_variables_in_the_reply_are_saved(self, call, bedrock, app):
        save('c1', messages=[{'role': 'user', 'content': 'a'}, {'role': 'assistant', 'content': 'b'}])
        bedrock(text_turn('{{recommended-solution}}: "AWS Elastic Disaster Recovery"'))

        call('POST', '/api/chats/c1/messages', json={'message': 'which one?'}).get_data()

        from backend.models.chat_variables import get_chat_variables
        with app.app_context():
            assert get_chat_variables(ALICE, 'c1')['recommended-solution'] == 'AWS Elastic Disaster Recovery'

    def test_tool_use_is_shown_compactly_and_saved_with_the_reply(self, call, bedrock):
        save('c1')
        bedrock(tool_turn('list_icons'), text_turn('Here are icons'), mcp_results=['icon list'])

        text = call('POST', '/api/chats/c1/messages', json={'message': 'icons?'}).get_data(as_text=True)

        assert '\n*`Using tool list_icons...`*\n' in text
        assert text.endswith('Here are icons\n')
        assert messages_of('c1')[-1][1] == text

    def test_files_are_uploaded_stored_and_sent_to_bedrock(self, call, bedrock, test_config):
        save('c1')
        client = bedrock(text_turn('I see your diagram.'))

        response = call('POST', '/api/chats/c1/messages', content_type='multipart/form-data', data={
            'message': 'Review this',
            'frontend_message_id': 'tmp-1',
            'fileClassifications': json.dumps({'Arch Notes.pdf': 'architecture_diagram'}),
            'files': (io.BytesIO(b'%PDF-1.4 arch'), 'Arch Notes.pdf'),
        })
        body = response.get_data(as_text=True)

        # The upload is in S3 and recorded as a chat document linked to the message.
        bucket = test_config['S3_UPLOAD_BUCKET']
        assert boto3.client('s3').get_object(Bucket=bucket, Key='c1/uploads/Arch_Notes.pdf')['Body'].read() == b'%PDF-1.4 arch'
        documents = list(chat.get_chat_documents('c1').values())
        assert len(documents) == 1
        assert documents[0]['tool_name'] == 'user_uploaded' and documents[0]['original_filename'] == 'Arch_Notes.pdf'

        # The stored user message lists the file; Bedrock got the file itself.
        user_text = messages_of('c1')[0][1]
        assert user_text.startswith('Review this\n\n**Uploaded Files (1):**\n1. [Arch Notes.pdf](s3://')
        last = client.converse_stream.call_args.kwargs['messages'][-1]['content']
        assert last[0] == {'text': user_text}
        assert last[1]['document']['name'] == 'Arch Notes' and last[1]['document']['source']['bytes'] == b'%PDF-1.4 arch'

        # The frontend first gets the updated user message, then the reply.
        update = json.loads(body[:body.index('}') + 1])
        assert update == {'type': 'message_update', 'message_id': update['message_id'], 'frontend_message_id': 'tmp-1',
                          'content': user_text, 'role': 'user'}
        assert body.endswith('I see your diagram.\n')

    def test_poc_funding_files_are_not_sent_to_bedrock(self, call, bedrock):
        save('c1', assistant_persona='apn_funding_assistant')
        client = bedrock(text_turn('Starting the review.'))

        call('POST', '/api/chats/c1/messages', content_type='multipart/form-data', data={
            'message': 'Review my POC', 'intent': 'poc_funding_review',
            'fileClassifications': json.dumps({'plan.docx': 'sow_document'}),
            'files': (io.BytesIO(b'docx'), 'plan.docx'),
        }).get_data()

        last = client.converse_stream.call_args.kwargs['messages'][-1]['content']
        assert all('document' not in block for block in last)
        assert '**POC Funding Documents Uploaded:**\n- SOW Document: [plan.docx](s3://' in last[0]['text']

    def test_sa_works_in_their_review_copy(self, call, bedrock):
        save('c1', review_status='requested', messages=[{'message_id': 'm1', 'role': 'user', 'content': 'original question'}])
        add_support_member(ALICE, CAROL)
        copy_id = call('POST', '/api/sa-review/start/c1', user=CAROL, groups=SA).get_json()['sa_copy_chat_id']
        client = bedrock(text_turn('Revised proposal'))

        text = call('POST', f'/api/chats/{copy_id}/messages', user=CAROL, groups=SA,
                    json={'message': 'Tighten the RTO'}).get_data(as_text=True)

        assert text == 'Revised proposal\n'
        sent = client.converse_stream.call_args.kwargs
        assert sent['messages'][0]['content'] == [{'text': 'original question'}]
        assert f'always use this exact chat session ID: {copy_id}' in sent['system'][0]['text']
        assert messages_of(copy_id)[-2:] == [('user', 'Tighten the RTO'), ('assistant', 'Revised proposal\n')]
        assert ('user', 'Tighten the RTO') not in messages_of('c1')
