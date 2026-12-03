"""Tests for the per-tool result handling inside BedrockService.send_message_stream.

Bedrock and MCP are scripted fakes (bedrock_fakes.py); DynamoDB and S3 are moto.
Each test scripts one tool call, then checks what the model is sent back and what
the user sees.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from backend.models import chat
from backend.services.bedrock_service import BedrockService
from bedrock_fakes import fake_client, fake_mcp, sent_messages, text_of, text_turn, tool_turn

USER = 'alice@example.com'
CHAT = 'c1'
HELLO = [{'role': 'user', 'content': 'hello'}]


@pytest.fixture(autouse=True)
def no_sleep():
    with patch('backend.services.bedrock_service.time.sleep'):
        yield


@pytest.fixture
def saved_chat(aws):
    chat.save_chat({'chat_id': CHAT, 'user_id': USER, 'assistant_persona': 'a', 'customer_persona': 'c',
                    'interaction_method': 'chat', 'timestamp': 't1', 'stage': 'INITIAL',
                    'created_at': 't1', 'updated_at': 't1'})


def run(tool, tool_input, result, **kwargs):
    """Script one tool call and its result; return (client, mcp, chunks)."""
    client = fake_client(tool_turn(tool, tool_input), text_turn('Done.'))
    mcp = fake_mcp(result)
    service = BedrockService(client, 'test-model', mcp)
    service.token_usage_logger = MagicMock()
    chunks = list(service.send_message_stream(HELLO, CHAT, user_id=USER, **kwargs))
    return client, mcp, chunks


def tool_result(client):
    """The toolResult block the model receives after the tool ran."""
    return sent_messages(client, 1)[-1]['content'][0]['toolResult']


# ---------------------------------------------------------------------------
# WAFR results are compressed so the conversation stays small
# ---------------------------------------------------------------------------
class TestArchitectureAnalysis:
    def test_the_model_gets_a_short_summary(self, test_config):
        services = [{'item': f'**Service {i}** - does a thing'} for i in range(11)]
        client, _, chunks = run('analyze_architecture_documents', {}, {
            'total_documents': 2, 'identified_services': services, 'architectural_patterns': ['a', 'b', 'c'],
            'big_blob': 'x' * 5000})

        text = tool_result(client)['content'][0]['text']
        assert text.startswith('Architecture analysis complete. Analyzed 2 documents. Identified 11 AWS services: ')
        assert 'Service 0, Service 1,' in text and 'Service 9 (+1 more)' in text and 'Service 10' not in text
        assert 'Detected 3 architectural patterns.' in text
        assert 'x' * 100 not in text
        assert 'Architecture analysis complete: 2 documents, 11 services identified' in text_of(chunks)

    def test_plain_string_services_are_listed_too(self, test_config):
        client, _, _ = run('analyze_architecture_documents', {}, {
            'total_documents': 1, 'identified_services': ['Amazon S3 - storage', '**AWS Lambda** - compute'],
            'architectural_patterns': []})

        assert 'Identified 2 AWS services: Amazon S3, AWS Lambda.' in tool_result(client)['content'][0]['text']


class TestPillarAssessment:
    def test_a_successful_assessment_is_summarised(self, test_config):
        client, _, chunks = run('assess_pillar_compliance', {'pillar': 'security'}, {
            'pillar': 'security', 'score': 72, 'risk_level': 'Medium Risk', 'success': True,
            'recommendations': [{'title': 'Enable MFA'}, {'title': 'Encrypt S3'}, 'Rotate keys regularly please',
                                {'title': 'Not shown'}]})

        result = tool_result(client)
        assert result['status'] == 'success'
        assert result['content'][0]['text'] == (
            'Pillar: security | Score: 72% | Risk: Medium Risk | Recommendations: 4 | '
            'Top: Enable MFA, Encrypt S3, Rotate keys regularly please')
        assert '✅ Security — Medium Risk ⚠' in text_of(chunks)

    def test_a_low_risk_pillar_has_no_warning_mark(self, test_config):
        _, _, chunks = run('assess_pillar_compliance', {}, {
            'pillar': 'cost_optimization', 'score': 90, 'risk_level': 'Low Risk', 'success': True})

        assert '✅ Cost Optimization — Low Risk\n' in text_of(chunks)

    def test_a_failed_assessment_is_reported_as_an_error(self, test_config):
        client, _, chunks = run('assess_pillar_compliance', {}, {
            'pillar': 'reliability', 'success': False, 'error': 'no data'})

        result = tool_result(client)
        assert result['status'] == 'error'
        assert result['content'][0]['text'] == 'Pillar: reliability | Assessment failed: no data'
        assert '❌ Reliability — Assessment failed' in text_of(chunks)


class TestComprehensiveAssessment:
    def test_the_overall_result_is_summarised(self, test_config):
        client, _, chunks = run('generate_comprehensive_wafr_assessment', {}, {
            'overall_score': 68, 'overall_risk_level': 'Medium Risk',
            'pillar_scores': {'security': 70, 'cost_optimization': 60}})

        assert tool_result(client)['content'][0]['text'] == (
            'WAFR Assessment Complete | Overall: 68% (Medium Risk) | Pillars: 2 | Scores: Sec: 70%, Cos: 60%')
        assert '✅ WAFR Assessment Complete — Medium Risk' in text_of(chunks)


# ---------------------------------------------------------------------------
# Pricing calculator
# ---------------------------------------------------------------------------
@pytest.mark.usefixtures('saved_chat')
class TestPricingInstructions:
    def test_instructions_are_stored_for_the_message(self):
        instructions = {'actions': [{'act': 'Click Add'}, {'act': 'Pick S3'}]}

        client, _, _ = run('generate_pricing_calculator_instructions', {},
                           {'instructions': instructions, 'services_count': 2}, message_id='m1')

        assert tool_result(client)['content'][0]['text'].startswith('Service configuration stored. Added 2 service(s) with 2 actions')
        assert chat.get_pricing_instructions(USER, CHAT, 'm1') == instructions

    def test_calls_in_one_message_accumulate(self):
        run('generate_pricing_calculator_instructions', {}, {'instructions': {'actions': [{'act': 'one'}]}},
            message_id='m1')
        run('generate_pricing_calculator_instructions', {}, {'instructions': {'actions': [{'act': 'two'}]}},
            message_id='m1')

        assert chat.get_pricing_instructions(USER, CHAT, 'm1')['actions'] == [{'act': 'one'}, {'act': 'two'}]
        assert chat.get_pricing_instructions(USER, CHAT, 'other') == {'actions': []}

    def test_a_result_without_instructions_is_passed_through(self):
        client, _, _ = run('generate_pricing_calculator_instructions', {}, 'Job started', message_id='m1')

        assert tool_result(client)['content'][0]['text'] == 'Job started'
        assert chat.get_pricing_instructions(USER, CHAT, 'm1') == {'actions': []}


@pytest.mark.usefixtures('saved_chat')
class TestPricingLink:
    def link(self, app, post, result=None, **kwargs):
        client = fake_client(tool_turn('create_pricing_calculator_link'), text_turn('Done.'))
        mcp = fake_mcp(result if result is not None else {'job_id': 'job-1'})
        service = BedrockService(client, 'test-model', mcp)
        service.token_usage_logger = MagicMock()
        with app.test_request_context(headers={'Cookie': 'session=abc'}), patch('requests.post', post):
            list(service.send_message_stream(HELLO, CHAT, user_id=USER, message_id='m1', **kwargs))
        return tool_result(client)

    def stored(self):
        chat.store_pricing_instructions(USER, CHAT, 'm1', {'actions': [{'act': 'Pick S3'}]})

    def test_the_stored_instructions_are_sent_to_the_browser_service(self, app):
        self.stored()
        post = MagicMock(return_value=MagicMock(status_code=200, json=lambda: {'job_id': 'nova-9'}))

        result = self.link(app, post)

        url = post.call_args.args[0]
        body = post.call_args.kwargs['json']
        assert url == 'http://localhost:5001/api/nova/execute'
        assert body['chat_id'] == CHAT
        acts = [a['act'] for a in body['instructions']['actions']]
        assert acts[0] == 'Pick S3' and acts[-1] == "Click 'Copy public link' button"
        assert "Click 'Share' to generate the shareable link" in acts
        assert post.call_args.kwargs['cookies'].get('session') == 'abc'
        assert post.call_args.kwargs['timeout'] == 10
        assert result['status'] == 'success'
        assert 'Job ID: nova-9' in result['content'][0]['text']

    def test_a_failing_service_is_reported(self, app):
        self.stored()
        post = MagicMock(return_value=MagicMock(status_code=500))

        result = self.link(app, post)

        assert result['status'] == 'error'
        assert result['content'][0]['text'] == 'Failed to start pricing calculator generation. API returned status 500'

    def test_an_unreachable_service_is_reported(self, app):
        self.stored()

        result = self.link(app, MagicMock(side_effect=ConnectionError('refused')))

        assert result['status'] == 'error'
        assert result['content'][0]['text'] == 'Error starting pricing calculator generation: refused'

    def test_a_result_without_a_job_is_rejected(self, app):
        post = MagicMock()

        result = self.link(app, post, result={'oops': True})

        assert result['status'] == 'error'
        assert result['content'][0]['text'] == 'Invalid response from pricing calculator link tool'
        post.assert_not_called()

    def test_an_unparseable_result_is_rejected(self, app):
        result = self.link(app, MagicMock(), result='not json')

        assert result['status'] == 'error'
        assert result['content'][0]['text'].startswith('Failed to parse pricing calculator link response')


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------
@pytest.mark.usefixtures('saved_chat')
class TestSow:
    DOC = {'s3_url': f's3://bucket/{CHAT}/sow.docx', 's3_key': f'{CHAT}/sow.docx', 'version_id': 'v1'}

    def test_a_generated_sow_is_stored_and_referenced(self):
        client, _, chunks = run('generate_sow_document', {}, self.DOC)

        documents = chat.get_chat_documents(CHAT)
        assert [d['document_type'] for d in documents.values()] == ['sow_document']
        assert 'Statement of Work generated successfully. See Documents section below.' in text_of(chunks)
        assert tool_result(client)['content'][0]['text'].startswith('Statement of Work generated successfully. [document_ref:')

    def test_a_successful_sow_is_remembered_for_review(self):
        with patch('backend.services.chat_service.store_sow_metadata_in_chat') as store:
            run('generate_sow_document', {}, {**self.DOC, 'status': 'success'})

        store.assert_called_once_with(CHAT, {**self.DOC, 'status': 'success'})

    def test_a_sow_that_did_not_succeed_is_not_remembered(self):
        with patch('backend.services.chat_service.store_sow_metadata_in_chat') as store:
            run('generate_sow_document', {}, {**self.DOC, 'status': 'pending'})

        store.assert_not_called()

    def test_a_result_without_a_file_is_not_stored(self):
        _, _, chunks = run('generate_sow_document', {}, {'status': 'error', 'message': 'no data'})

        assert chat.get_chat_documents(CHAT) == {}
        assert 'Statement of Work generated' not in text_of(chunks)


@pytest.mark.usefixtures('saved_chat')
class TestCloudFormation:
    FILES = {'files': [
        {'name': 'vpc.yaml', 's3_url': f's3://b/{CHAT}/vpc.yaml', 's3_key': f'{CHAT}/vpc.yaml', 'version_id': 'v1',
         'size': 10, 'validation_status': 'valid'},
        {'name': 'app.yaml', 's3_url': f's3://b/{CHAT}/app.yaml', 's3_key': f'{CHAT}/app.yaml', 'version_id': 'v2',
         'size': 20, 'validation_status': 'valid'}]}

    def test_validated_templates_are_stored_as_documents(self):
        _, _, chunks = run('validate_and_store_cloudformation_templates', {}, {**self.FILES, 'templates_validated': 2})

        documents = chat.get_chat_documents(CHAT)
        assert sorted(d['document_type'] for d in documents.values()) == ['cloudformation_template'] * 2
        assert ' Validated and stored 2 CloudFormation templates ' in text_of(chunks)

    def test_generated_templates_are_announced(self):
        _, _, chunks = run('generate_cloudformation_from_solution', {},
                           {**self.FILES, 'templates_created': 2, 'services_processed': 3})

        assert ' Generated 2 of 3 CloudFormation templates from recommended_solution ' in text_of(chunks)

    @pytest.mark.parametrize('tool', ['validate_and_store_cloudformation_templates',
                                      'generate_cloudformation_from_solution'])
    def test_a_result_without_files_says_nothing(self, tool):
        client, _, chunks = run(tool, {}, {'message': 'nothing to do'})

        assert 'CloudFormation' not in text_of(chunks).replace('Done.', '')
        assert chat.get_chat_documents(CHAT) == {}
        assert tool_result(client)['status'] == 'success'

    def test_an_unparseable_result_does_not_break_the_conversation(self):
        client, _, chunks = run('validate_and_store_cloudformation_templates', {}, 'not json')

        assert text_of(chunks).endswith('Done.')
        assert tool_result(client)['status'] == 'success'


# ---------------------------------------------------------------------------
# WAFR report content
# ---------------------------------------------------------------------------
class TestReportContent:
    ASSESSMENT = {'overall_score': 70, 'pillar_assessments': {}, 'chat_response': 'Summary'}

    def generate(self, *turns):
        import asyncio
        service = BedrockService(fake_client(*turns), 'test-model', fake_mcp())
        service.token_usage_logger = MagicMock()
        return asyncio.run(service.wafr_generate_report_content(CHAT, self.ASSESSMENT, {'services': ['s3']}))

    def test_the_model_content_is_returned(self, aws):
        content = {'executive_summary': 'Good', 'expected_benefits': {'cost_savings': '10%'},
                   'implementation_plan': {'quick_wins_0_30_days': ['MFA']}}

        result = self.generate(text_turn(json.dumps(content)))

        assert result['status'] == 'success'
        assert result['enhanced_content'] == content
        assert result['business_impact'] == {'cost_savings': '10%'}
        assert result['implementation_roadmap'] == {'quick_wins_0_30_days': ['MFA']}
        assert result['correlation_id'] == f'wafr-report-enhancement-{CHAT}'
        assert result['processing_metadata']['content_sections'] == list(content)

    def test_a_model_failure_returns_fallback_content(self, aws):
        from bedrock_fakes import client_error

        result = self.generate(client_error('ValidationException', 'bad request'))

        assert result['status'] == 'error'
        assert result['error']
        assert result['fallback_content']
