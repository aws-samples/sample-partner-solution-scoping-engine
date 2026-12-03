"""Tests for the pricing helpers and the pricing report S3 functions."""

import pytest

from awslabs.cost_analysis_mcp_server import s3_manager
from awslabs.cost_analysis_mcp_server.helpers import CostAnalysisHelper

from conftest import BUCKET

WEB_PAGE = {
    'data': (
        'Amazon Foo is a fully managed service that stores objects. '
        'Pricing: $0.023 per GB-month for storage. Requests cost $0.005. '
        'Free Tier: 5 GB of storage each month. Features: durable'
    )
}


class TestParsePricingData:
    def test_web_text_gives_a_description_prices_and_free_tier(self):
        structure = CostAnalysisHelper.parse_pricing_data(WEB_PAGE, 'foo')

        assert structure['service_name'] == 'foo'
        assert structure['service_description'] == 'stores objects'
        assert structure['unit_pricing'][0] == {'unit': 'GB-month for storage', 'price': '0.023'}
        assert any(item['price'].startswith('0.005') for item in structure['unit_pricing'])
        assert '5 GB of storage each month' in structure['free_tier']

    def test_a_description_is_made_up_when_the_page_has_none(self):
        structure = CostAnalysisHelper.parse_pricing_data({'data': 'nothing useful'}, 'widget')

        assert structure['service_description'] == 'provides widget functionality in the AWS cloud'

    def test_a_page_without_a_free_tier_section_says_so(self):
        structure = CostAnalysisHelper.parse_pricing_data({'data': 'nothing useful'}, 'widget')

        assert structure['free_tier'] == 'No free tier information found.'
        assert structure['key_cost_factors'] == ['Usage volume', 'Resource allocation', 'Data transfer']

    def test_api_data_points_to_the_aws_free_tier_page(self):
        structure = CostAnalysisHelper.parse_pricing_data({'status': 'success', 'data': []}, 'widget')

        assert structure['free_tier'] == 'Please check the AWS Free Tier page for current offers.'


class TestCostTable:
    def test_tables_are_built_from_the_unit_pricing(self):
        structure = CostAnalysisHelper.parse_pricing_data(WEB_PAGE, 'foo')

        tables = CostAnalysisHelper.generate_cost_table(structure)

        assert list(tables) == ['unit_pricing_details_table', 'cost_calculation_table', 'usage_cost_table', 'projected_costs_table']
        rows = tables['unit_pricing_details_table'].splitlines()
        assert rows[0] == '| Service | Resource Type | Unit | Price | Free Tier |'
        assert any(row.startswith('| foo |') and '$0.023' in row for row in rows)


class TestRecommendations:
    def test_every_architecture_gets_the_basics(self):
        recommendations = CostAnalysisHelper.generate_well_architected_recommendations([])

        assert recommendations['immediate'][0] == 'Right-size resources based on actual usage patterns'
        assert len(recommendations['immediate']) == 3 and len(recommendations['best_practices']) == 3

    @pytest.mark.parametrize('service,advice', [
        ('Amazon Bedrock', 'Optimize prompt engineering to reduce token usage in Bedrock models'),
        ('Lambda', 'Optimize Lambda memory settings based on function requirements'),
        ('S3', 'Implement S3 lifecycle policies to transition older data to cheaper storage tiers'),
        ('DynamoDB', 'Use DynamoDB on-demand capacity for unpredictable workloads'),
    ])
    def test_services_add_their_own_advice(self, service, advice):
        recommendations = CostAnalysisHelper.generate_well_architected_recommendations([service])

        assert advice in recommendations['immediate'] + recommendations['best_practices']

    def test_bedrock_advice_comes_first(self):
        recommendations = CostAnalysisHelper.generate_well_architected_recommendations(['bedrock', 'lambda', 's3', 'dynamodb'])

        assert recommendations['immediate'][0].startswith('Optimize prompt engineering')
        assert len(recommendations['immediate']) <= 5 and len(recommendations['best_practices']) <= 5


class TestPricingReportStorage:
    async def test_reports_round_trip_with_versions(self, s3, tmp_path):
        first = await s3_manager.upload_pricing_report_to_s3('c1', '# v1', format='markdown')
        await s3_manager.upload_pricing_report_to_s3('c1', '# v2', format='markdown')

        assert first['s3_key'] == 'c1/pricing/pricing.md' and first['bucket'] == BUCKET
        assert await s3_manager.download_pricing_report_from_s3('c1') == '# v2'
        assert await s3_manager.download_pricing_report_from_s3('c1', version_id=first['version_id']) == '# v1'

    async def test_csv_reports_use_their_own_extension_and_type(self, s3):
        result = await s3_manager.upload_pricing_report_to_s3('c1', 'a,b', format='csv')

        stored = s3.get_object(Bucket=BUCKET, Key='c1/pricing/pricing.csv')
        assert result['s3_key'] == 'c1/pricing/pricing.csv' and stored['ContentType'] == 'text/csv'
        assert stored['Metadata']['document-type'] == 'cost-analysis'

    async def test_the_listing_names_each_report_and_hides_metadata(self, s3):
        await s3_manager.upload_pricing_report_to_s3('c1', '# md', format='markdown')
        await s3_manager.upload_pricing_report_to_s3('c1', 'a,b', format='csv')

        listing = await s3_manager.list_pricing_reports('c1')

        assert listing['report_count'] == 2
        assert {(r['filename'], r['format']) for r in listing['reports']} == {('pricing', 'markdown'), ('pricing', 'csv')}

    async def test_an_empty_chat_has_no_reports(self, s3):
        assert (await s3_manager.list_pricing_reports('none'))['report_count'] == 0

    async def test_a_missing_report_fails_to_download(self, s3):
        with pytest.raises(Exception):
            await s3_manager.download_pricing_report_from_s3('none')

    def test_the_s3_settings_come_from_the_environment(self):
        assert s3_manager.get_s3_config() == {'bucket': BUCKET, 'region': 'us-east-1'}
