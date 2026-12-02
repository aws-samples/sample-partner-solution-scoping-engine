"""Tests for helper functions in backend/services/chat_service.py.

The streaming conversation loop (process_user_message_stream) is covered with
bedrock_service in phase 3c.
"""

from unittest.mock import patch

import boto3
import pytest

from backend.models import chat
from backend.services import chat_service

ALICE = 'alice@example.com'


def save(chat_id='c1', user_id=ALICE, timestamp='t1', **extra):
    data = {'chat_id': chat_id, 'user_id': user_id, 'assistant_persona': 'a', 'customer_persona': 'c',
            'interaction_method': 'chat', 'timestamp': timestamp, 'stage': 'INITIAL',
            'created_at': timestamp, 'updated_at': timestamp}
    data.update(extra)
    chat.save_chat(data)


# ---------------------------------------------------------------------------
# ResponseDeduplicator
# ---------------------------------------------------------------------------

class TestDeduplicator:
    def test_same_start_within_30_seconds_is_duplicate(self):
        dedup = chat_service.ResponseDeduplicator()
        with patch('backend.services.chat_service.time.time', side_effect=[1000, 1010]):
            assert dedup.is_duplicate('c1', 'Hello, here is your plan') is False
            assert dedup.is_duplicate('c1', 'Hello, here is your plan') is True

    def test_after_30_seconds_is_not_duplicate(self):
        dedup = chat_service.ResponseDeduplicator()
        with patch('backend.services.chat_service.time.time', side_effect=[1000, 1031]):
            dedup.is_duplicate('c1', 'x')
            assert dedup.is_duplicate('c1', 'x') is False

    def test_only_the_first_50_characters_count(self):
        dedup = chat_service.ResponseDeduplicator()
        dedup.is_duplicate('c1', 'a' * 50 + 'first ending')
        assert dedup.is_duplicate('c1', 'a' * 50 + 'different ending') is True

    def test_chats_are_independent(self):
        dedup = chat_service.ResponseDeduplicator()
        dedup.is_duplicate('c1', 'x')
        assert dedup.is_duplicate('c2', 'x') is False

    def test_old_entries_are_pruned(self):
        dedup = chat_service.ResponseDeduplicator()
        dedup.recent_responses = {f'k{i}': 0 for i in range(101)}
        with patch('backend.services.chat_service.time.time', return_value=1000):
            dedup.is_duplicate('c1', 'x')
        assert list(dedup.recent_responses) == ['c1:x']


# ---------------------------------------------------------------------------
# Classification mapping
# ---------------------------------------------------------------------------

def test_normalize_filename():
    assert chat_service.normalize_filename_for_classification('My Report (1).pdf') == 'My_Report_1.pdf'


def test_classification_mapping_from_app_config(app):
    app.config['FILE_CLASSIFICATION_CONFIG'] = {'document_type_mapping': {'architecture_diagram': 'diagram'}}
    with app.app_context():
        assert chat_service.map_classification_to_document_type('architecture_diagram') == 'diagram'
        assert chat_service.map_classification_to_document_type('other') == 'user_upload'


@pytest.mark.parametrize('classification,expected', [
    ('sow_document', 'sow_document'), ('architecture_diagram', 'diagram'),
    ('pricing_calculator_csv', 'pricing_report'), ('contract', 'user_upload'), ('x', 'user_upload'),
])
def test_classification_mapping_fallback_without_app(classification, expected):
    assert chat_service.map_classification_to_document_type(classification) == expected


def test_no_classification_is_a_user_upload():
    assert chat_service.map_classification_to_document_type(None) == 'user_upload'


def test_template_mapping_targets_known_document_types():
    from conftest import TEMPLATE_PATH
    import json
    mapping = json.loads(TEMPLATE_PATH.read_text())['FILE_CLASSIFICATION_CONFIG'].get('document_type_mapping', {})
    known = {'sow_document', 'diagram', 'pricing_report', 'funding_document', 'user_upload',
             'cloudformation_template', 'wafr_report', 'calculator_link'}
    assert set(mapping.values()) <= known


# ---------------------------------------------------------------------------
# System messages and chat fields
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures('aws')
class TestSystemMessages:
    def test_appends_a_system_message(self):
        save(messages=[{'role': 'user', 'content': 'hi'}])

        chat_service.add_system_message_to_chat('c1', 'Review requested')

        last = chat.get_chat_by_chat_id('c1')['messages'][-1]['M']
        assert last['role'] == {'S': 'system'}
        assert last['content'] == {'S': 'Review requested'}
        assert last['message_id']['S'] and last['message_timestamp']['S']

    def test_uses_the_given_message_id(self):
        save()
        chat_service.add_system_message_to_chat('c1', 'x', message_id='shared-1')
        assert chat.get_chat_by_chat_id('c1')['messages'][-1]['M']['message_id'] == {'S': 'shared-1'}

    def test_unknown_chat_is_ignored(self):
        chat_service.add_system_message_to_chat('nope', 'x')


# ---------------------------------------------------------------------------
# Variable extraction and diagram code
# ---------------------------------------------------------------------------

RESPONSE = '''
{{recommended-solution}}: "Use AWS Backup with S3 Glacier"
{{sales-pitch}} = 'Protect 60TB for less'
{{high-level-questions}} [What is the RPO?
What is the RTO?]
{{pricing}} {"monthly": 1200}
{{diagram}}
```python
with Diagram("Backup"):
    S3("vault")
```
'''


def test_extract_variables_from_response(aws, test_config):
    variables = chat_service.extract_variables_from_response(RESPONSE)

    assert variables['recommended-solution'] == 'Use AWS Backup with S3 Glacier'
    assert variables['sales-pitch'] == 'Protect 60TB for less'
    assert variables['high-level-questions'] == 'What is the RPO?\nWhat is the RTO?'
    assert variables['pricing'] == '"monthly": 1200'
    assert variables['diagram'].startswith('with Diagram("Backup"):')
    assert 'aws-managed-solution' not in variables


def test_extracted_diagram_code_is_saved_to_s3(aws, test_config):
    chat_service.extract_variables_from_response(RESPONSE, chat_id='c1')

    body = boto3.client('s3').get_object(Bucket=test_config['S3_UPLOAD_BUCKET'], Key='c1/diagram_code.py')['Body']
    assert body.read().decode().startswith('with Diagram("Backup"):')


def test_no_variables_in_plain_text():
    assert chat_service.extract_variables_from_response('Just a normal answer.') == {}


# ---------------------------------------------------------------------------
# Chat listing helpers
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures('aws')
class TestChatListing:
    def test_get_chat_session_for_owner(self):
        save()
        session = chat_service.get_chat_session(ALICE, 'c1')
        assert session['chat_id'] == 'c1' and session['is_sa_copy'] is False

    def test_get_chat_session_marks_sa_copies(self):
        save('copy', source_chat_id='c1')
        assert chat_service.get_chat_session(ALICE, 'copy')['is_sa_copy'] is True

    def test_get_chat_session_other_user(self):
        save()
        assert chat_service.get_chat_session('bob@example.com', 'c1') is None

    def test_get_chat_session_without_id_lists_all(self):
        save('c1', timestamp='t1')
        save('c2', timestamp='t2')
        assert {c['chat_id'] for c in chat_service.get_chat_session(ALICE)} == {'c1', 'c2'}

    @pytest.mark.parametrize('status,hidden', [
        ('merged', True), ('dismissed', True), ('complete_no_changes', True), ('reassigned', True),
        ('in_progress', False), ('ready_for_user', False), ('rejected', False),
    ])
    def test_finished_sa_copies_are_hidden(self, status, hidden):
        save('orig', timestamp='t1')
        save('copy', timestamp='t2', source_chat_id='x', review_status=status)

        visible = {c['chat_id'] for c in chat_service.get_all_chats(ALICE)}
        everything = {c['chat_id'] for c in chat_service.get_all_chats(ALICE, include_completed_sa_reviews=True)}

        assert ('copy' not in visible) is hidden
        assert everything == {'orig', 'copy'}

    def test_original_chats_are_never_hidden(self):
        save(review_status='merged')
        assert [c['chat_id'] for c in chat_service.get_all_chats(ALICE)] == ['c1']

    def test_get_chat_session_any_user(self):
        save(user_id='bob@example.com', source_chat_id='orig')
        session = chat_service.get_chat_session_any_user('c1')
        assert session['user_id'] == 'bob@example.com' and session['is_sa_copy'] is True
        assert chat_service.get_chat_session_any_user('nope') is None

    def test_review_queue(self):
        save('a', review_status='requested')
        save('b', timestamp='t2')
        assert [c['chat_id'] for c in chat_service.get_all_chats_for_review()] == ['a']

    def test_update_chat_stage(self):
        save()
        assert chat_service.update_chat_stage(ALICE, 'c1', 'SOLUTION_PROPOSED')['stage'] == 'SOLUTION_PROPOSED'
