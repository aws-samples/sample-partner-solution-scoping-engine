"""Tests for the cost report generator: cost parsing, tables, projections, and the stored report."""

import json

import pytest

from awslabs.cost_analysis_mcp_server.report_generator import (
    ServiceInfo,
    _calculate_base_cost,
    _create_cost_calculation_table,
    _create_unit_pricing_details_table,
    _extract_base_cost_from_table,
    _extract_key_factors,
    _extract_services_info,
    _generate_projected_costs_table,
    _parse_cost_value,
    generate_cost_report,
)

from conftest import BUCKET

SERVICES = {
    'services': {
        'AWS Lambda': {
            'estimated_cost': '$40', 'usage': '1M requests', 'calculation_details': '1M x $0.20',
            'unit_pricing': {'requests': '$0.20 per 1M requests'}, 'usage_quantities': {'requests': '1,000,000'},
            'free_tier_info': '1M free',
        },
        'Amazon S3': {'estimated_cost': '$10-20', 'usage': '100 GB'},
    },
    'recommendations': {'immediate': ['Tag everything']},
}


class TestParseCostValue:
    @pytest.mark.parametrize('text,expected', [
        ('$100', (100.0, 100.0)),
        ('$12.50', (12.5, 12.5)),
        ('$100-200', (100.0, 200.0)),
        ('~$45/month', (45.0, 45.0)),
        ('N/A', (0.0, 0.0)),
        ('Free', (0.0, 0.0)),
        ('', (0.0, 0.0)),
        (None, (0.0, 0.0)),
        (42, (0.0, 0.0)),
    ])
    def test_parse(self, text, expected):
        assert _parse_cost_value(text) == expected


class TestServicesInfo:
    def test_services_are_read_directly(self):
        info, names = _extract_services_info(SERVICES)

        assert names == ['AWS Lambda', 'Amazon S3']
        lambda_info = info['AWS Lambda']
        assert (lambda_info.estimated_cost, lambda_info.usage, lambda_info.free_tier_info) == ('$40', '1M requests', '1M free')
        assert info['Amazon S3'].estimated_cost == '$10-20' and info['Amazon S3'].unit_pricing is None

    def test_missing_cost_is_not_available(self):
        info, _ = _extract_services_info({'services': {'X': {}}})

        assert info['X'].estimated_cost == 'N/A'

    def test_custom_sections_are_used_when_there_are_no_services(self):
        data = {
            'project_name': 'ignored',
            'compute': {'web_server': {'monthly_cost': 120, 'description': 'two instances'}, 'notes': 'text', 'batch_jobs': {'price': '15'}},
        }

        info, names = _extract_services_info(data)

        assert names == ['Web Server', 'Batch Jobs']
        assert (info['Web Server'].estimated_cost, info['Web Server'].usage) == ('$120', 'two instances')
        assert info['Batch Jobs'].estimated_cost == '$15'


class TestCostTable:
    def test_a_single_cost_total(self):
        table, low, high, base = _create_cost_calculation_table({
            'a': ServiceInfo('Lambda', '$40', 'x'), 'b': ServiceInfo('S3', '$10', 'y')})

        assert table.splitlines()[-1] == '| **Total** | **All services** | **Sum of all calculations** | **$50.00/month** |'
        assert (low, high, base) == (50.0, 50.0, 50.0)

    def test_a_range_total_uses_the_midpoint_as_the_base(self):
        table, low, high, base = _create_cost_calculation_table({
            'a': ServiceInfo('Lambda', '$40', 'x'), 'b': ServiceInfo('S3', '$10-20', 'y')})

        assert table.splitlines()[-1].endswith('**$50.00-60.00/month** |')
        assert (low, high, base) == (50.0, 60.0, 55.0)

    def test_rows_show_usage_quantities_and_calculation(self):
        table, *_ = _create_cost_calculation_table({'a': ServiceInfo(
            'Lambda', '$40', 'requests', usage_quantities={'request_count': '1M'}, calculation_details='1M x $0.20')})

        assert '| Lambda | requests (Request Count: 1M) | 1M x $0.20 | $40 |' in table

    def test_no_services_and_no_costs(self):
        assert _create_cost_calculation_table({})[0] == 'No cost calculation details available.'
        table, low, high, base = _create_cost_calculation_table({'a': ServiceInfo('X', 'N/A', 'u')})
        assert 'Total' not in table and (low, high, base) == (0.0, 0.0, None)

    def test_unit_pricing_table_splits_price_and_unit(self):
        info, _ = _extract_services_info(SERVICES)

        table = _create_unit_pricing_details_table(info)

        assert '| AWS Lambda | Requests | 1,000,000 requests | $0.20 | 1M free |' in table

    def test_unit_pricing_table_without_prices(self):
        assert _create_unit_pricing_details_table({'a': ServiceInfo('X', '$1', 'u')}) == 'No detailed unit pricing information available.'


class TestBaseCostAndProjections:
    def test_the_range_midpoint_is_used_first(self):
        assert _calculate_base_cost({}, {}, total_min=50, total_max=60) == 55

    def test_then_a_total_monthly_cost_in_the_data(self):
        assert _calculate_base_cost({'summary': {'total_monthly_cost': '123.5'}}, {}) == 123.5

    def test_then_the_service_estimates(self):
        info = {'a': ServiceInfo('A', '$40', ''), 'b': ServiceInfo('B', '$10-20', '')}

        assert _calculate_base_cost({}, info) == 55

    def test_then_numeric_price_fields_in_nested_data(self):
        data = {'compute': {'instance_price': 30, 'storage_cost': 12.5, 'note': 'x'}}

        assert _calculate_base_cost(data, {}) == 42.5

    def test_nothing_to_go_on(self):
        assert _calculate_base_cost({'notes': 'none'}, {}) is None

    def test_projections_apply_each_growth_rate(self):
        table = _generate_projected_costs_table(100.0, {'a': ServiceInfo('Lambda', '$100', '')})

        assert '| Lambda | $100.00 |' in table and '| **Total Monthly Cost** | **$100** |' in table
        assert '| Steady | $100/mo | $100/mo | $100/mo | $100/mo |' in table
        # Month 3, 6 and 12 grow for 2, 5 and 11 months: 100 * 1.05^2, 1.05^5, 1.05^11.
        assert '| Moderate | $100/mo | $110/mo | $127/mo | $171/mo |' in table
        assert '| Rapid | $100/mo | $121/mo | $161/mo | $285/mo |' in table
        assert '* Moderate: 5% monthly growth (1.05x)' in table

    def test_projections_without_a_base_cost(self):
        assert _generate_projected_costs_table(None, {}).startswith('Insufficient data')

    @pytest.mark.parametrize('table,expected', [
        ('| **Total Monthly Cost** | **$55** |', 55.0),
        ('Total $127.50 and $9', 127.5),
        ('$1,234.56 per month', 1234.56),
        ('no money here', None),
    ])
    def test_the_base_cost_is_read_back_from_a_table(self, table, expected):
        assert _extract_base_cost_from_table(table) == expected

    def test_key_factors_come_from_services_then_sections_then_defaults(self):
        info, _ = _extract_services_info(SERVICES)

        assert _extract_key_factors({}, info) == ['- **AWS Lambda**: 1M requests', '- **Amazon S3**: 100 GB']
        assert _extract_key_factors({'web_tier': {'description': 'two nodes'}}, {}) == ['- **Web Tier**: two nodes']
        assert _extract_key_factors({}, {})[0] == '- Request volume and frequency'


class TestGenerateCostReport:
    async def test_the_report_is_stored_in_the_chat_folder(self, s3, ctx):
        result = json.loads(await generate_cost_report(
            pricing_data={'raw': 1}, service_name='Web app', detailed_cost_data=SERVICES, chat_id='c1', ctx=ctx))

        report = result.pop('report_content')
        assert result['status'] == 'success' and result['chat_id'] == 'c1'
        assert (result['s3_bucket'], result['s3_key']) == (BUCKET, 'c1/pricing/pricing.md')
        assert result['metadata_key'] == 'c1/pricing/pricing.metadata.json'
        stored = s3.get_object(Bucket=BUCKET, Key='c1/pricing/pricing.md')
        assert stored['Body'].read().decode() + '\n\n---\n**📊 [View this cost analysis report](/api/chats/c1/documents/pricing/cf_signedurl/pricing.md)**\n' == report
        assert stored['VersionId'] == result['s3_file_version_id']

    async def test_the_markdown_report_has_every_section(self, s3, ctx):
        result = json.loads(await generate_cost_report(
            pricing_data={}, service_name='Web app', detailed_cost_data=SERVICES, chat_id='c1', ctx=ctx,
            assumptions=['Traffic is steady'], exclusions=['Support plan'], pricing_model='SAVINGS PLAN'))
        report = result['report_content']

        assert report.startswith('# Web app Cost Analysis Estimate Report')
        assert '| AWS Lambda | 1M requests (Requests: 1,000,000) | 1M x $0.20 | $40 |' in report
        assert '| **Total** | **All services** | **Sum of all calculations** | **$50.00-60.00/month** |' in report
        assert '| Moderate | $55/mo | $60/mo | $70/mo | $94/mo |' in report
        assert '- Tag everything' in report
        assert '## Conclusion' in report

    async def test_without_a_chat_the_report_text_is_returned(self, ctx):
        report = await generate_cost_report(pricing_data={}, service_name='Web app', detailed_cost_data=SERVICES, ctx=ctx)

        assert report.startswith('# Web app Cost Analysis Estimate Report')
        assert 'View this cost analysis report' not in report

    async def test_the_report_can_be_written_to_a_file(self, tmp_path, ctx):
        target = tmp_path / 'out' / 'report.md'

        report = await generate_cost_report(pricing_data={}, service_name='Web app', detailed_cost_data=SERVICES,
                                            output_file=str(target), ctx=ctx)

        assert target.read_text() == report

    async def test_csv_format(self, ctx):
        report = await generate_cost_report(pricing_data={}, service_name='Web app', detailed_cost_data=SERVICES, format='csv', ctx=ctx)

        lines = report.splitlines()  # the csv module ends rows with \r\n
        assert lines[:5] == ['AWS Cost Analysis Report', '', 'Project Information', 'Name,Web app', 'Pricing Model,ON DEMAND']
        assert 'AWS Lambda,Requests,"1,000,000 requests",$0.20,1M free' in lines
        assert 'AWS Lambda,"1M requests (Requests: 1,000,000)",1M x $0.20,$40' in lines

    async def test_an_unknown_format_falls_back_to_markdown_with_a_warning(self, ctx):
        report = await generate_cost_report(pricing_data={}, service_name='Web app', detailed_cost_data=SERVICES, format='pdf', ctx=ctx)

        assert report.startswith('# Web app Cost Analysis Estimate Report')
        ctx.warning.assert_awaited_once_with("Invalid format 'pdf'. Using 'markdown' as default.")


class TestReportFromPricingData:
    PAGE = {'status': 'success', 'data': (
        'Amazon Foo is a fully managed service that stores objects. Pricing: $0.023 per GB-month for storage. '
        'Requests cost $0.005. Free Tier: 5 GB of storage each month. Features: durable')}

    async def test_a_report_is_built_from_the_scraped_pricing_page(self, ctx):
        report = await generate_cost_report(pricing_data=self.PAGE, service_name='foo', exclusions=['Support plan'], ctx=ctx)

        assert report.startswith('# Foo Cost Analysis Estimate Report')
        assert '- Support plan' in report
        assert '| foo | GB-month | GB-month for storage | $0.023 |' in report
        assert '| foo | Medium usage level | See pricing details | $0.23 |' in report
        assert '| foo | $0.02/month | $0.23/month | $2.30/month |' in report
        assert '| Steady | $0.23 | $0.23 | $0.23 | $0.23 |' in report
