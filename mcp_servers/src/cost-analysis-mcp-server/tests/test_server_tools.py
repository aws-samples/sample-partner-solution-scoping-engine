"""Tests for the cost analysis server tools: analyzer wrappers, the Price List API and the Bedrock patterns."""

import json
from unittest.mock import AsyncMock, MagicMock

import boto3
import pytest
from botocore.stub import Stubber

from awslabs.cost_analysis_mcp_server import server
from awslabs.cost_analysis_mcp_server.server import (
    PricingFilter,
    analyze_cdk_project_wrapper,
    analyze_terraform_project_wrapper,
    generate_cost_report_wrapper,
    get_bedrock_patterns,
    get_pricing_from_api,
)


@pytest.fixture
def pricing(monkeypatch):
    """A Price List client with scripted responses, installed where the tool creates its own."""
    client = boto3.client('pricing', region_name='us-east-1')
    with Stubber(client) as stubber:
        session = MagicMock()
        session.client.return_value = client
        monkeypatch.setattr(server.boto3, 'Session', MagicMock(return_value=session))
        stubber.client = client
        stubber.session = session
        yield stubber


class TestAnalyzerWrappers:
    async def test_terraform(self, tmp_path, ctx):
        (tmp_path / 'main.tf').write_text('resource "aws_s3_bucket" "b" {}\n')

        result = await analyze_terraform_project_wrapper(str(tmp_path), ctx)

        assert result['status'] == 'success' and [s['name'] for s in result['services']] == ['s3']

    async def test_cdk(self, tmp_path, ctx):
        (tmp_path / 'app.py').write_text('from aws_cdk.aws_sqs import Queue\n')

        result = await analyze_cdk_project_wrapper(str(tmp_path), ctx)

        assert result['status'] == 'success' and [s['name'] for s in result['services']] == ['sqs']

    async def test_a_missing_project_is_reported_by_the_analyzer(self, tmp_path, ctx):
        result = await analyze_terraform_project_wrapper(str(tmp_path / 'nope'), ctx)

        assert result['status'] == 'error'

    async def test_unexpected_failures_are_logged_and_return_nothing(self, ctx, monkeypatch):
        monkeypatch.setattr(server, 'analyze_cdk_project', AsyncMock(side_effect=RuntimeError('boom')))

        assert await analyze_cdk_project_wrapper('/x', ctx) is None
        ctx.error.assert_awaited_once_with('Failed to analyze CDK project: boom')


class TestPriceListApi:
    async def test_api_failures_come_back_as_a_structured_error(self, pricing, ctx):
        pricing.add_client_error('get_products', service_error_code='InvalidParameterException', service_message='Unknown service')

        result = await get_pricing_from_api('Nope', 'us-east-1', ctx)

        assert (result['status'], result['error_type'], result['service_code'], result['region']) == ('error', 'api_error', 'Nope', 'us-east-1')
        assert result['message']
        assert 'AmazonES' in result['note']
        assert ctx.error.await_count == 1

    def test_filters_accept_either_key_style_from_the_model(self):
        by_alias = PricingFilter.model_validate({'Field': 'instanceType', 'Type': 'TERM_MATCH', 'Value': 'm5.large'})
        by_name = PricingFilter(field='instanceType', value='m5.large')

        assert by_alias == by_name
        assert by_name.type == 'TERM_MATCH'


class TestOtherTools:
    async def test_bedrock_patterns_are_returned_as_markdown(self):
        patterns = await get_bedrock_patterns()

        assert isinstance(patterns, str) and 'Bedrock' in patterns

    async def test_the_report_tool_returns_the_report_for_chats_without_storage(self, ctx):
        report = await generate_cost_report_wrapper(
            pricing_data={}, service_name='Web app', ctx=ctx,
            detailed_cost_data={'services': {'AWS Lambda': {'estimated_cost': '$40', 'usage': '1M requests'}}})

        assert 'Web app Cost Analysis Estimate Report' in report
        assert json.dumps(report)  # plain text, not an error object
