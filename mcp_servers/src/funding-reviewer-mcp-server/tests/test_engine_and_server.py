"""Tests for the Bedrock analysis engine (scripted model) and the funding review tools."""

import asyncio
import json
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from awslabs.funding_reviewer_mcp_server import server
from awslabs.funding_reviewer_mcp_server.bedrock_analysis_engine import SimplifiedAnalysisRequest, SimplifiedBedrockEngine
from awslabs.funding_reviewer_mcp_server.config import ConfigManager
from awslabs.funding_reviewer_mcp_server.models import UploadedFile
from awslabs.funding_reviewer_mcp_server.s3_manager import S3Manager

from conftest import BUCKET

PDF = b'%PDF-1.4\n% statement of work\n'
PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 8
SECTIONS = ['program_identification', 'eligibility_check', 'financial_assessment', 'document_review', 'document_correlation',
            'scope_verification', 'well_architected_validation', 'review_summary']
ANALYSIS = {
    'program_identification': {'program_name': 'Partner Proof of Concept (POC)', 'program_type': 'POC Funding', 'eligibility_confirmed': True},
    'eligibility_check': {'overall_eligibility': 'Eligible', 'eligibility_issues': [], 'missing_information': []},
    'financial_assessment': {'requested_amount': 15000, 'calculated_limit': 20000.0, 'within_limits': True, 'twelve_month_spend': 80000.0,
                             'percentage_of_spend': 18.75, 'cap_applied': False, 'funding_calculation_method': 'Percentage of spend'},
    'document_review': {'sow_analysis': {'key_requirements': ['Define success criteria']}, 'sow_complete': True},
    'document_correlation': {'correlation_score': 8, 'services_aligned': True, 'costs_aligned': True, 'scope_aligned': False},
    'scope_verification': {'scope_appropriate': True, 'includes_implementation': True, 'assessment_only': False},
    'well_architected_validation': {'overall_score': 7, 'compliance_status': 'Good', 'multi_az_detected': True,
                                    'security_pillar': {'score': 8, 'status': 'Strong', 'findings': ['Encryption at rest']}},
    'review_summary': {'status': 'Approved', 'key_findings': ['Scope is clear'], 'clarifying_questions': ['Who signs?'],
                       'action_items': [{'priority': 'High', 'description': 'Sign the SOW', 'category': 'Documents'},
                                        {'priority': 'Medium', 'description': 'Add a DR plan', 'category': 'Architecture'}],
                       'approval_confidence': 9, 'next_steps': ['Submit the request']},
}


def uploaded(name, content):
    return UploadedFile(filename=name, content_type='x', size=len(content), content=content)


def stream_of(*chunks):
    events = [{'contentBlockDelta': {'delta': {'text': chunk}, 'contentBlockIndex': 0}} for chunk in chunks]
    return {'stream': events + [{'contentBlockStop': {'contentBlockIndex': 0}}, {'messageStop': {'stopReason': 'end_turn'}}]}


class ScriptedBedrock:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def converse_stream(self, **kwargs):
        self.calls.append(kwargs)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


@pytest.fixture
def engine(monkeypatch):
    async def no_wait(seconds):
        return None

    monkeypatch.setattr(asyncio, 'sleep', no_wait)
    engine = SimplifiedBedrockEngine(ConfigManager())
    engine.config.bedrock.max_retries = 2
    return engine


class TestRequestContent:
    def test_the_message_lists_the_documents_and_metadata(self, engine):
        request = SimplifiedAnalysisRequest(sow_document=uploaded('plan.pdf', PDF), architecture_diagram=uploaded('arch.png', PNG),
                                            request_metadata={'partner_tier': 'select'})

        message = engine._build_user_message(request)

        assert '- SOW Document: plan.pdf' in message and '- Architecture Diagram: arch.png' in message
        assert '"partner_tier": "select"' in message and 'Return ONLY the JSON response' in message

    def test_the_content_blocks_follow_the_documents(self, engine):
        request = SimplifiedAnalysisRequest(sow_document=uploaded('Plan v2.pdf', PDF), architecture_diagram=uploaded('arch.png', PNG),
                                            pricing_calculator_csv=uploaded('cost.csv', b'service,cost\nS3,5\n'))

        blocks = engine._prepare_multimodal_content(request, 'hello')

        assert blocks[0] == {'text': 'hello'}
        assert blocks[1] == {'document': {'name': 'Plan v2', 'format': 'pdf', 'source': {'bytes': PDF}}}
        assert blocks[2] == {'image': {'format': 'png', 'source': {'bytes': PNG}}}
        assert blocks[3] == {'text': '\n\nCSV FILE CONTENT (cost.csv):\nservice,cost\nS3,5\n'}

    def test_a_csv_that_is_not_utf8_is_sent_as_a_text_document(self, engine):
        block = engine._prepare_text_content(uploaded('cost.csv', b'\xff\xfe\x00bad'))

        assert block['document']['format'] == 'txt' and block['document']['name'] == 'cost'

    @pytest.mark.parametrize('name,expected', [
        ('Cost: Q3 (final).pdf', 'Cost_ Q3 (final)'), ('  spaced   out .pdf', 'spaced out'), ('', 'document'), ('???.pdf', '___')])
    def test_file_names_are_made_safe_for_bedrock(self, engine, name, expected):
        assert engine._sanitize_filename_for_bedrock(name) == expected


class TestResponseParsing:
    def test_a_complete_json_answer_is_returned_as_is(self, engine):
        assert engine._parse_bedrock_response(json.dumps(ANALYSIS)) == ANALYSIS

    def test_a_json_code_fence_is_removed(self, engine):
        assert engine._parse_bedrock_response('```json\n' + json.dumps(ANALYSIS) + '\n```')['review_summary']['status'] == 'Approved'

    def test_missing_sections_are_marked(self, engine):
        parsed = engine._parse_bedrock_response(json.dumps({'review_summary': {'status': 'Approved'}}))

        assert parsed['eligibility_check'] == {'error': "Analysis section 'eligibility_check' not provided"}
        assert parsed['review_summary'] == {'status': 'Approved'}

    def test_an_answer_that_is_not_json_becomes_an_error_result(self, engine):
        parsed = engine._parse_bedrock_response('Sorry, I cannot do that.')

        assert parsed['review_summary']['status'] == 'Error' and parsed['review_summary']['approval_confidence'] == 0.0
        assert parsed['raw_response'] == 'Sorry, I cannot do that.'
        assert set(SECTIONS) <= set(parsed)

    def test_the_narrative_includes_the_status_and_findings(self, engine):
        text = engine.format_comprehensive_response(ANALYSIS)

        assert text.startswith('# POC Funding Compliance Analysis Results')
        assert '- **Eligibility Status**: ✅ Confirmed' in text and '**Current Status**: Eligible' in text
        assert '- **Requested Amount**: $15,000' in text and '- **Percentage of Spend**: 18.75%' in text
        assert '- **Scope Aligned**: ❌ Needs improvement' in text and '**Overall Score**: 7/10 - Good' in text
        assert '- **Security**: 8/10 - Strong' in text and '  - Encryption at rest' in text
        assert '**Status**: Approved' in text and '- Scope is clear' in text
        assert '1. **Sign the SOW** (Documents)' in text and '2. **Add a DR plan** (Architecture)' in text
        assert '**Approval Confidence**: 9/10' in text

    def test_a_missing_eligibility_answer_is_called_out(self, engine):
        text = engine.format_comprehensive_response({'eligibility_check': {'overall_eligibility': 'Missing Information'}, 'review_summary': {}})

        assert '**Current Status**: Missing Information' in text and '(pending required eligibility information)' in text


class TestAnalysis:
    def request(self):
        return SimplifiedAnalysisRequest(sow_document=uploaded('plan.pdf', PDF), architecture_diagram=uploaded('arch.png', PNG),
                                         request_metadata={'partner_tier': 'select'})

    async def test_a_successful_analysis(self, engine):
        engine.bedrock_client = ScriptedBedrock(stream_of(json.dumps(ANALYSIS)[:50], json.dumps(ANALYSIS)[50:]))

        result = await engine.analyze_poc_funding_request(self.request(), 'corr-1')

        assert (result.status, result.correlation_id) == ('success', 'corr-1')
        assert result.analysis == ANALYSIS and '**Status**: Approved' in result.formatted_response
        call = engine.bedrock_client.calls[0]
        assert call['modelId'] == engine.config.bedrock.model_id
        assert call['inferenceConfig'] == {'maxTokens': 4000, 'temperature': 0.1}
        assert call['messages'][0]['role'] == 'user' and len(call['messages'][0]['content']) == 3
        assert 'POC' in call['system'][0]['text']

    async def test_a_request_without_documents_is_refused(self, engine):
        result = await engine.analyze_poc_funding_request(SimplifiedAnalysisRequest(), 'corr-1')

        assert result.status == 'error' and result.error == 'At least one document must be provided for analysis'

    async def test_a_failed_call_is_retried(self, engine):
        throttled = ClientError({'Error': {'Code': 'ThrottlingException', 'Message': 'slow down'}}, 'ConverseStream')
        engine.bedrock_client = ScriptedBedrock(throttled, stream_of(json.dumps(ANALYSIS)))

        result = await engine.analyze_poc_funding_request(self.request())

        assert result.status == 'success' and len(engine.bedrock_client.calls) == 2

    async def test_the_retries_run_out(self, engine):
        failure = ClientError({'Error': {'Code': 'ThrottlingException', 'Message': 'slow down'}}, 'ConverseStream')
        engine.bedrock_client = ScriptedBedrock(failure, failure, failure)

        result = await engine.analyze_poc_funding_request(self.request())

        assert result.status == 'error' and 'failed after 3 attempts' in result.error and 'ThrottlingException' in result.error
        assert len(engine.bedrock_client.calls) == 3

    async def test_an_empty_answer_counts_as_a_failure(self, engine):
        engine.bedrock_client = ScriptedBedrock(stream_of('  '), stream_of(json.dumps(ANALYSIS)))

        assert (await engine.analyze_poc_funding_request(self.request())).status == 'success'

    def test_the_result_dictionary(self, engine):
        from awslabs.funding_reviewer_mcp_server.bedrock_analysis_engine import SimplifiedAnalysisResult

        result = SimplifiedAnalysisResult(status='error', analysis={}, processing_time=1.5, correlation_id='c', error='boom')

        assert result.to_dict() == {'status': 'error', 'analysis': {}, 'processing_time': 1.5, 'correlation_id': 'c', 'error': 'boom'}


@pytest.fixture
def tool(s3, monkeypatch, engine):
    """The server tool with a moto S3 manager and a scripted model."""
    monkeypatch.setattr(server, 's3_manager', S3Manager())
    monkeypatch.setattr(server, 'bedrock_engine', engine)
    s3.put_object(Bucket=BUCKET, Key='c1/uploads/plan.pdf', Body=PDF)
    s3.put_object(Bucket=BUCKET, Key='c1/uploads/arch.png', Body=PNG)
    s3.put_object(Bucket=BUCKET, Key='c1/uploads/cost.csv', Body=b'service,cost\nS3,5\n')
    engine.bedrock_client = ScriptedBedrock(stream_of(json.dumps(ANALYSIS)))
    return engine


async def analyze_urls(**overrides):
    args = dict(sow_document_url=f's3://{BUCKET}/c1/uploads/plan.pdf', sow_filename='plan.pdf',
                architecture_diagram_url=f's3://{BUCKET}/c1/uploads/arch.png', diagram_filename='arch.png',
                pricing_calculator_csv_url=None, csv_filename=None,
                request_metadata={'partner_tier': 'select', 'opportunity_stage': 'Prospect', 'opportunity_probability': 60,
                                  'aws_account_id': '123456789012'}, ctx=None)
    args.update(overrides)
    return await server.analyze_poc_funding_request_urls(**args)


class TestUrlAnalysisTool:
    async def test_documents_are_read_from_s3_and_analyzed(self, tool):
        result = await analyze_urls(pricing_calculator_csv_url=f's3://{BUCKET}/c1/uploads/cost.csv', csv_filename='cost.csv')

        assert result['status'] == 'success' and result['analysis_result'] == ANALYSIS
        assert result['request_id'] and result['correlation_id'] and '- Scope is clear' in result['formatted_response']
        blocks = tool.bedrock_client.calls[0]['messages'][0]['content']
        assert [next(iter(b)) for b in blocks] == ['text', 'document', 'image', 'text']
        assert blocks[1]['document']['source']['bytes'] == PDF

    async def test_metadata_in_other_spellings_is_normalized(self, tool):
        await analyze_urls(request_metadata={'partnerTier': 'select', 'stage': 'Prospect', 'probability': 60, 'accountId': '123456789012'})

        text = tool.bedrock_client.calls[0]['messages'][0]['content'][0]['text']
        assert '"partner_tier": "select"' in text and '"opportunity_stage": "Prospect"' in text
        assert '"aws_account_id": "123456789012"' in text and '_missing_eligibility_fields' not in text

    async def test_missing_eligibility_fields_are_passed_to_the_model(self, tool):
        await analyze_urls(request_metadata={'partner_tier': 'select'})

        text = tool.bedrock_client.calls[0]['messages'][0]['content'][0]['text']
        assert '"_missing_eligibility_fields"' in text and 'opportunity_probability' in text and 'aws_account_id' in text

    async def test_a_launched_opportunity_is_flagged_ineligible(self, tool):
        await analyze_urls(request_metadata={'partner_tier': 'select', 'opportunity_stage': 'Launched', 'opportunity_probability': 60,
                                             'aws_account_id': '123456789012'})

        text = tool.bedrock_client.calls[0]['messages'][0]['content'][0]['text']
        assert "Opportunity stage 'Launched' is not eligible for funding" in text

    async def test_a_missing_file_is_an_error_result_that_says_why(self, tool):
        result = await analyze_urls(sow_document_url=f's3://{BUCKET}/c1/uploads/missing.pdf')

        assert result['status'] == 'error' and result['error']['code'] == 'analysis_failed'
        assert 'File not found in S3' in result['error']['message']
        assert result['analysis_result']['review_summary']['status'] == 'Need More Information'
        assert tool.bedrock_client.calls == []

    async def test_a_file_that_is_not_a_supported_type_is_refused(self, tool, s3):
        s3.put_object(Bucket=BUCKET, Key='c1/uploads/notes.txt', Body=b'hello world')

        result = await analyze_urls(sow_document_url=f's3://{BUCKET}/c1/uploads/notes.txt', sow_filename='notes.txt')

        assert result['status'] == 'error' and 'not supported' in result['error']['message']

    async def test_the_urls_are_required(self, tool):
        with pytest.raises(ValueError, match='sow_document_url'):
            await analyze_urls(sow_document_url='')

    async def test_a_model_failure_is_reported_in_the_analysis_result(self, tool):
        tool.bedrock_client = ScriptedBedrock(*[RuntimeError('model down')] * 3)

        result = await analyze_urls()

        assert result['status'] == 'error' and result['analysis_result'] == {}


class TestFileSources:
    async def test_base64_content_is_decoded(self):
        import base64

        content, name, content_type = await server._get_file_content_and_metadata(
            base64_content=base64.b64encode(PDF).decode(), filename='plan.pdf')

        assert (content, name, content_type) == (PDF, 'plan.pdf', 'application/pdf')

    @pytest.mark.parametrize('kwargs,message', [
        ({}, 'Either base64_content or url must be provided'),
        ({'base64_content': 'eA==', 'url': 's3://b/k'}, 'Only one of base64_content or url should be provided'),
    ])
    async def test_exactly_one_source_is_needed(self, kwargs, message):
        with pytest.raises(ValueError, match=message):
            await server._get_file_content_and_metadata(**kwargs)

    async def test_the_filename_defaults_to_the_end_of_the_s3_key(self, tool):
        content, name, content_type = await server._get_file_content_and_metadata(url=f's3://{BUCKET}/c1/uploads/plan.pdf')

        assert (content, name, content_type) == (PDF, 'plan.pdf', 'application/pdf')

    async def test_public_urls_are_downloaded_in_chunks(self, tool, monkeypatch):
        response = MagicMock(headers={'content-length': str(len(PNG))})
        response.iter_content.return_value = [PNG[:6], PNG[6:]]
        monkeypatch.setattr('awslabs.funding_reviewer_mcp_server.s3_manager.requests.get', lambda *a, **k: response)

        content, name, content_type = await server._get_file_content_and_metadata(url='https://example.com/files/arch.png',
                                                                                   content_type_func=server._get_image_content_type)

        assert (content, name, content_type) == (PNG, 'arch.png', 'image/png')

    @pytest.mark.parametrize('name,expected', [('a.PNG', 'image/png'), ('a.jpg', 'image/jpeg'), ('a.webp', 'image/webp'), ('a', 'image/png')])
    def test_image_content_types(self, name, expected):
        assert server._get_image_content_type(name) == expected

    @pytest.mark.parametrize('name,expected', [('a.pdf', 'application/pdf'), ('a.docx', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document')])
    def test_document_content_types(self, name, expected):
        assert server._get_document_content_type(name) == expected


class TestS3Manager:
    def test_s3_urls_are_split_into_bucket_and_key(self, s3):
        assert S3Manager().parse_s3_url('s3://my-bucket/a/b/c.pdf') == ('my-bucket', 'a/b/c.pdf')

    @pytest.mark.parametrize('url', ['https://x/y', 's3://bucket-only', 's3:///key'])
    def test_other_urls_are_not_s3_urls(self, s3, url):
        with pytest.raises(ValueError):
            S3Manager().parse_s3_url(url)

    def test_other_schemes_are_refused(self, s3):
        with pytest.raises(ValueError, match='Unsupported URL scheme: ftp'):
            S3Manager().download_file_content('ftp://example.com/file.pdf')

    def test_missing_objects_and_buckets_are_explained(self, s3):
        manager = S3Manager()

        with pytest.raises(ValueError, match='File not found in S3'):
            manager.download_file_content(f's3://{BUCKET}/nope.pdf')
        with pytest.raises(ValueError, match='S3 bucket not found'):
            manager.download_file_content('s3://no-such-bucket/nope.pdf')


class TestHealthCheck:
    async def test_a_healthy_server(self):
        result = await server.health_check(include_details=True, ctx=None)

        assert result['status'] == 'healthy' and result['checks'] == {'bedrock_engine': True, 'document_processor': True, 'configuration': True}
        assert result['details']['aws_region'] == 'us-east-1'

    async def test_a_missing_component_makes_it_unhealthy(self, monkeypatch):
        monkeypatch.setattr(server, 'bedrock_engine', None)

        result = await server.health_check(include_details=False, ctx=None)

        assert result['status'] == 'unhealthy' and result['failed_checks'] == ['bedrock_engine'] and 'details' not in result
