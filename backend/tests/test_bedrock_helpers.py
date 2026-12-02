"""Tests for BedrockService helper methods and store_document_and_create_reference."""

import base64
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from backend.models import chat
from backend.services import bedrock_service
from backend.services.bedrock_service import BedrockService
from bedrock_fakes import ToolText


@pytest.fixture
def service(test_config):
    return BedrockService(MagicMock(), 'test-model', MagicMock())


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------

def test_token_logger_only_when_a_bucket_is_configured(test_config):
    test_config['S3_TOKEN_USAGE_DATA_BUCKET'] = 'usage-bucket'
    assert BedrockService(MagicMock(), 'm').token_usage_logger.bucket_name == 'usage-bucket'

    test_config['S3_TOKEN_USAGE_DATA_BUCKET'] = ''
    assert BedrockService(MagicMock(), 'm').token_usage_logger is None


# ---------------------------------------------------------------------------
# _determine_poc_file_type
# ---------------------------------------------------------------------------

class TestPOCFileType:
    def test_ui_classification_wins(self, service):
        service.current_file_metadata = [{'original_filename': 'notes', 'document_classification': 'pricing_calculator_csv'}]
        assert service._determine_poc_file_type('notes', {'notes': 'sow_document'}) == 'pricing_calculator_csv'

    def test_then_message_text_identification(self, service):
        service.current_file_metadata = []
        assert service._determine_poc_file_type('notes', {'notes': 'sow_document'}, default_type='architecture_diagram') == 'sow_document'

    def test_then_the_default(self, service):
        service.current_file_metadata = []
        assert service._determine_poc_file_type('notes', {}, default_type='architecture_diagram') == 'architecture_diagram'

    @pytest.mark.parametrize('name,expected', [
        ('Acme Statement of Work', 'sow_document'),
        ('POC proposal', 'sow_document'),
        ('system architecture', 'architecture_diagram'),
        ('monthly cost estimate', 'pricing_calculator_csv'),
    ])
    def test_then_keywords(self, service, name, expected):
        service.current_file_metadata = []
        assert service._determine_poc_file_type(name, {}) == expected

    @pytest.mark.parametrize('name,sow_exists,expected', [
        ('x.pdf', False, 'sow_document'),
        ('x.pdf', True, 'architecture_diagram'),
        ('x.png', False, 'architecture_diagram'),
        ('x.xlsx', False, 'pricing_calculator_csv'),
        ('x.txt', False, None),
    ])
    def test_then_extensions(self, service, name, sow_exists, expected):
        service.current_file_metadata = []
        assert service._determine_poc_file_type(name, {}, sow_file_exists=sow_exists) == expected


# ---------------------------------------------------------------------------
# _prepare_poc_funding_parameters
# ---------------------------------------------------------------------------

def document(name, data):
    return {'document': {'name': name, 'format': 'pdf', 'source': {'bytes': data}}}


def image(data, name=None):
    block = {'image': {'format': 'png', 'source': {'bytes': data}}}
    if name:
        block['image']['name'] = name
    return block


class TestPOCParameters:
    def test_files_identified_in_the_message_text(self, service):
        service.current_file_metadata = []
        message = {'role': 'user', 'content': [
            {'text': 'Please review\nSOW: plan A\nDiagram: layout\nCSV: numbers'},
            document('plan A', b'sow-bytes'), document('layout', b'diagram-bytes'), document('numbers', b'csv-bytes'),
        ]}

        params = service._prepare_poc_funding_parameters([message], {'extra': 1}, 'c1')

        assert params['extra'] == 1
        assert params['request_metadata'] == {'chat_id': 'c1', 'analysis_type': 'poc_funding_compliance'}
        assert (params['sow_filename'], params['diagram_filename'], params['csv_filename']) == ('plan A', 'layout', 'numbers')
        assert base64.b64decode(params['sow_document']) == b'sow-bytes'
        assert base64.b64decode(params['architecture_diagram']) == b'diagram-bytes'
        assert base64.b64decode(params['pricing_calculator_csv']) == b'csv-bytes'

    def test_images_default_to_the_diagram(self, service):
        service.current_file_metadata = []
        message = {'role': 'user', 'content': [{'text': 'x'}, document('Acme SOW', b's'), image(b'png')]}

        params = service._prepare_poc_funding_parameters([message], {}, 'c1')

        assert base64.b64decode(params['architecture_diagram']) == b'png'
        assert params['diagram_filename'] == 'image'

    def test_only_the_latest_message_is_used(self, service):
        service.current_file_metadata = []
        old = {'role': 'user', 'content': [{'text': 'x'}, document('old SOW', b'old')]}
        new = {'role': 'user', 'content': [{'text': 'x'}, document('new SOW', b'new')]}

        params = service._prepare_poc_funding_parameters([old, {'role': 'assistant', 'content': [{'text': 'ok'}]}, new], {}, 'c1')

        assert params['sow_filename'] == 'new SOW'

    def test_first_file_of_each_type_is_kept(self, service):
        service.current_file_metadata = []
        message = {'role': 'user', 'content': [{'text': 'x'}, document('SOW one', b'1'), document('SOW two', b'2')]}
        params = service._prepare_poc_funding_parameters([message], {}, 'c1')
        assert params['sow_filename'] == 'SOW one'

    def test_unrecognized_documents_are_skipped(self, service):
        service.current_file_metadata = []
        message = {'role': 'user', 'content': [{'text': 'x'}, document('readme', b'r')]}
        params = service._prepare_poc_funding_parameters([message], {}, 'c1')
        assert not {'sow_document', 'architecture_diagram', 'pricing_calculator_csv'} & set(params)

    def test_existing_request_metadata_is_kept(self, service):
        service.current_file_metadata = []
        params = service._prepare_poc_funding_parameters([], {'request_metadata': {'k': 'v'}}, 'c1')
        assert params['request_metadata'] == {'k': 'v'}


# ---------------------------------------------------------------------------
# Conversation size management
# ---------------------------------------------------------------------------

def text_message(role, chars):
    return {'role': role, 'content': [{'text': 'x' * chars}]}


class TestTruncation:
    def test_under_the_limit_is_unchanged(self, service):
        messages = [text_message('user', 10)]
        assert service._truncate_conversation_if_needed(messages, bedrock_service.MAX_SAFE_TOKENS) is messages

    def test_keeps_the_newest_messages_within_the_target(self, service):
        # Each message is ~25K tokens (100K chars / 4); the target is 80K.
        messages = [text_message('user' if i % 2 == 0 else 'assistant', 100_000) for i in range(6)]
        messages[-1] = text_message('user', 40)

        kept = service._truncate_conversation_if_needed(messages, 200_000)

        assert kept[-1] is messages[-1]
        assert kept == messages[-len(kept):]
        assert 1 < len(kept) < len(messages)
        assert sum(len(str(m['content'])) for m in kept[:-1]) // 4 <= bedrock_service.TOKEN_TRUNCATION_TARGET

    def test_file_blocks_count_as_1000_tokens(self, service):
        newest = {'role': 'user', 'content': [{'text': 'see file'}, document('a', b'x' * 10_000_000)]}
        older = text_message('assistant', 4 * (bedrock_service.TOKEN_TRUNCATION_TARGET - 1100))

        kept = service._truncate_conversation_if_needed([older, newest], 500_000)

        assert kept == [older, newest]


def test_token_usage_tracking_is_per_chat_and_prunes_after_an_hour(service):
    service._track_token_usage('c1', 100)
    service.token_usage_history['c1'].insert(0, (datetime.now() - timedelta(hours=2), 999))
    service._track_token_usage('c1', 200)
    service._track_token_usage('c2', 50)

    assert [t for _, t in service.token_usage_history['c1']] == [100, 200]
    assert [t for _, t in service.token_usage_history['c2']] == [50]


def test_friendly_wait_animates_for_the_whole_delay(service):
    with patch('backend.services.bedrock_service.time.sleep') as sleep, \
         patch('backend.services.bedrock_service.random.uniform', return_value=2.0), \
         patch('backend.services.bedrock_service.random.randint', return_value=2):
        chunks = list(service._animated_wait_with_friendly_message(5))

    assert sum(call.args[0] for call in sleep.call_args_list) == pytest.approx(5)
    assert chunks[0]['type'] == 'info' and chunks[0]['content'].startswith('\n')
    assert chunks[0]['content'].rstrip('.').strip() in bedrock_service.FRIENDLY_WAITING_MESSAGES
    assert [c['content'] for c in chunks[1:]] == ['..', '..']


# ---------------------------------------------------------------------------
# Tool result validation and error messages
# ---------------------------------------------------------------------------

def result(text, status='success'):
    return {'status': status, 'content': [ToolText(text)]}


@pytest.mark.parametrize('tool_result,valid', [
    (None, False),
    ({}, False),
    (result('boom', status='error'), False),
    (result('{"price": 1}'), True),
    ({'status': 'success', 'content': []}, True),
])
def test_validate_regular_tools(service, tool_result, valid):
    assert service._validate_tool_execution('get_pricing_from_web', tool_result)['is_valid'] is valid


@pytest.mark.parametrize('tool_result,valid', [
    ({'status': 'success', 'content': []}, False),
    (result('   '), False),
    (result('Error fetching documents from backend'), False),
    (result('No documents found for chat'), False),
    (result('{"services": ["s3"], "patterns": []}'), True),
])
def test_validate_critical_wafr_tools(service, tool_result, valid):
    assert service._validate_tool_execution('analyze_architecture_documents', tool_result)['is_valid'] is valid


def test_validation_explains_the_error(service):
    outcome = service._validate_tool_execution('x', result('disk full', status='error'))
    assert 'disk full' in outcome['error_message'] and outcome['user_message']


@pytest.mark.parametrize('tool,phrase', [
    ('analyze_architecture_documents', 'Check your document upload'),
    ('assess_pillar_compliance', 'Ensure document analysis completed'),
    ('generate_comprehensive_wafr_assessment', 'Ensure document analysis completed'),
    ('generate_professional_report', 'Complete the assessment first'),
])
def test_friendly_error_messages_for_wafr_tools(service, tool, phrase):
    message = service._generate_user_friendly_error_message(tool, {})
    assert message.startswith(f'I encountered an issue while trying to execute the {tool} tool.')
    assert phrase in message


def test_friendly_error_message_for_other_tools(service):
    message = service._generate_user_friendly_error_message('get_pricing_from_web', {
        'user_message': 'Timed out', 'error_message': 'socket timeout'})
    assert '**Error details:** Timed out' in message
    assert "Tool 'get_pricing_from_web' failed with: socket timeout" in message


@pytest.mark.parametrize('text,failed,expected', [
    ('Your security score is 75', ['analyze_architecture_documents'], True),
    ('Overall 65.4% compliance', ['x'], True),
    ('The report generated successfully', ['generate_professional_report'], True),
    ('Here are my recommendations', ['assess_pillar_compliance'], True),
    ('Please upload your document again.', ['analyze_architecture_documents'], False),
    ('Your security score is 75', [], False),
    ('', ['analyze_architecture_documents'], False),
])
def test_fabricated_wafr_content_detection(service, text, failed, expected):
    assert service._contains_fabricated_wafr_content(text, failed) is expected


def test_citation_formatting(service):
    text = service._format_citations_for_display([
        {'title': 'Guide', 'location': {'page': 3}, 'sourceContent': ['x' * 200]},
        {'location': {'chunk': 2}},
    ])
    assert text.startswith('\n\n**Sources:**\n1. **Guide** (Page 3)\n   *"' + 'x' * 150 + '..."*\n')
    assert '2. **Document 2** (Section 2)\n' in text
    assert service._format_citations_for_display([]) == ''


# ---------------------------------------------------------------------------
# store_document_and_create_reference
# ---------------------------------------------------------------------------

def test_store_document_and_create_reference(aws):
    chat.save_chat({'chat_id': 'c1', 'user_id': 'alice', 'assistant_persona': 'a', 'customer_persona': 'c',
                    'interaction_method': 'chat', 'timestamp': 't1', 'stage': 'S', 'created_at': 't1', 'updated_at': 't1'})

    reference = bedrock_service.store_document_and_create_reference('c1', 'diagram', {
        's3_url': 's3://b/c1/d.png', 's3_key': 'c1/d.png', 's3_file_version_id': 'v9', 'file_size': '10'}, 'generate_diagram')

    assert reference.startswith('[document_ref:') and reference.endswith(':diagram]')
    document_id = reference.split(':')[1]
    stored = chat.get_chat_document('c1', document_id)
    assert (stored['s3_key'], stored['version_id'], stored['tool_name'], stored['approved']) == ('c1/d.png', 'v9', 'generate_diagram', False)


def test_store_document_uses_version_id_fallback(aws):
    chat.save_chat({'chat_id': 'c1', 'user_id': 'alice', 'assistant_persona': 'a', 'customer_persona': 'c',
                    'interaction_method': 'chat', 'timestamp': 't1', 'stage': 'S', 'created_at': 't1', 'updated_at': 't1'})
    reference = bedrock_service.store_document_and_create_reference('c1', 'sow_document', {'s3_key': 'k', 'version_id': 'v1'}, 't')
    assert chat.get_chat_document('c1', reference.split(':')[1])['version_id'] == 'v1'
