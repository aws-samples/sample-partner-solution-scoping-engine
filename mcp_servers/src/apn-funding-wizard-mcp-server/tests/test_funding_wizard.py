"""Tests for the funding wizard: scenario detection, the eligibility checks, and the funding document tools."""

import json

import pytest

from awslabs.apn_funding_wizard_mcp_server import server
from awslabs.apn_funding_wizard_mcp_server.server import detect_isv_scenario, detect_spi_flag_from_context

from conftest import BUCKET


class TestIsvDetection:
    @pytest.mark.parametrize('services,context', [
        ('EC2, RDS', 'The customer is an ISV'),
        ('Lambda, DynamoDB', 'They run a SaaS product'),
        ('EC2', 'a multi-tenant platform'),
        ('EC2', 'software vendor migrating to AWS'),
        ('hosted solution on EC2', ''),
    ])
    def test_isv_keywords(self, services, context):
        assert detect_isv_scenario(services, context) is True

    @pytest.mark.parametrize('services,context', [('EC2, RDS, S3', ''), ('Lambda', 'a retailer moving its web store'), ('', '')])
    def test_other_scenarios(self, services, context):
        assert detect_isv_scenario(services, context) is False

    def test_matching_ignores_case(self):
        assert detect_isv_scenario('EC2', 'SAAS') is True


class TestSpiDetection:
    @pytest.mark.parametrize('text,flag', [
        ('VMware Cloud on AWS, vSphere', 'vmware'),
        ('Fargate, Lambda', 'modernization'),
        ('app modernization', 'modernization'),
        ('a greenfield build', 'greenfield'),
        ('they have never used AWS', 'greenfield'),
    ])
    def test_flags_from_services(self, text, flag):
        assert detect_spi_flag_from_context(text, '') == flag

    def test_context_counts_too(self):
        assert detect_spi_flag_from_context('EC2', 'Moving from vCenter') == 'vmware'

    def test_vmware_wins_over_modernization_and_greenfield(self):
        assert detect_spi_flag_from_context('VMware, Lambda', 'greenfield') == 'vmware'
        assert detect_spi_flag_from_context('Lambda', 'greenfield') == 'modernization'

    def test_nothing_to_flag(self):
        assert detect_spi_flag_from_context('EC2, RDS', 'a retailer') is None


async def eligibility(**overrides):
    args = dict(estimated_annual_solution_cost=50_000.0, aws_services='EC2, RDS, S3', partner_name='Globex',
                end_customer_name='Acme', partner_tier='select', is_new_customer=False, spi_flag=None, isv_flag=None,
                isv_saas_on_aws=None, isv_ftr_completed=None, isv_persistent_workload=None, marketplace_flag=None, ctx=None)
    args.update(overrides)
    return await server.get_funding_eligibility(**args)


class TestEligibility:
    async def test_the_four_required_answers_are_asked_for_together(self):
        result = await eligibility(partner_name=None, end_customer_name='  ', partner_tier=None, is_new_customer=None)

        assert result['status'] == 'error' and result['error_type'] == 'missing_required_fields'
        assert result['missing_fields'] == ['partner_name', 'end_customer_name', 'partner_tier', 'is_new_customer']
        assert result['action_required'] == 'Please provide the following information: partner_name, end_customer_name, partner_tier, is_new_customer'

    async def test_a_new_customer_answer_of_false_counts_as_an_answer(self):
        result = await eligibility(is_new_customer=False)

        assert result['status'] == 'success'

    async def test_a_cost_that_is_not_a_number_is_an_error(self):
        result = await eligibility(estimated_annual_solution_cost='a lot')

        assert result['status'] == 'error' and 'must be a number' in result['message']

    async def test_an_isv_scenario_asks_for_the_isv_details_first(self):
        result = await eligibility(aws_services='EC2, SaaS platform on RDS')

        assert result['status'] == 'error' and result['error_type'] == 'isv_clarification_needed'
        assert result['detected_keywords'] == ['saas']
        assert result['if_isv_confirmed']['required_isv_fields'] == ['isv_saas_on_aws', 'isv_ftr_completed', 'isv_persistent_workload']

    async def test_the_isv_details_let_the_assessment_continue(self):
        result = await eligibility(aws_services='EC2, SaaS platform on RDS', isv_saas_on_aws=True, isv_ftr_completed=False,
                                   isv_persistent_workload=True)

        assert result['status'] == 'success' and result['message'].startswith('Found ')

    async def test_partial_isv_details_are_not_enough(self):
        result = await eligibility(aws_services='SaaS on EC2', isv_saas_on_aws=True, isv_ftr_completed=True)

        assert result['error_type'] == 'isv_clarification_needed'

    async def test_a_successful_answer_has_a_program_list_and_a_timing(self):
        result = await eligibility()

        assert isinstance(result['eligible_programs'], list) and result['generation_time'] >= 0


async def save(**overrides):
    args = dict(chat_id='c1', document_content='# Funding\n\nPOC funding applies.', document_title='Funding analysis',
                partner_name='Globex', end_customer_name='Acme', ctx=None)
    args.update(overrides)
    return json.loads(await server.generate_funding_document(**args))


class TestFundingDocuments:
    async def test_the_document_is_stored_in_the_chat_folder(self, s3):
        result = await save()

        assert result['status'] == 'success' and result['document_title'] == 'Funding analysis'
        assert (result['s3_bucket'], result['s3_key']) == (BUCKET, 'c1/funding/funding_plan.md')
        assert result['message'].startswith('Funding document saved successfully for Globex & Acme')
        stored = s3.get_object(Bucket=BUCKET, Key='c1/funding/funding_plan.md')
        assert stored['Body'].read().decode() == '# Funding\n\nPOC funding applies.'
        assert stored['ContentType'] == 'text/markdown' and stored['Metadata']['document-type'] == 'funding-plan'
        assert stored['VersionId'] == result['s3_file_version_id']
        assert s3.head_object(Bucket=BUCKET, Key='c1/funding/funding_plan.metadata.json')

    async def test_read_returns_what_was_saved(self, s3):
        await save()

        result = json.loads(await server.read_funding_document(chat_id='c1', ctx=None))

        assert result['status'] == 'success' and result['document_content'] == '# Funding\n\nPOC funding applies.'
        assert result['content_length'] == len(result['document_content'])

    async def test_read_before_anything_is_saved(self, s3):
        result = json.loads(await server.read_funding_document(chat_id='nope', ctx=None))

        assert result['status'] == 'error' and 'generate_funding_document' in result['suggestion']

    async def test_edit_replaces_the_document_and_keeps_the_old_version(self, s3):
        first = await save()

        edited = json.loads(await server.edit_funding_document(chat_id='c1', document_content='# Funding v2', ctx=None))

        assert edited['status'] == 'success' and edited['message'].startswith('Funding document updated successfully')
        assert edited['s3_key'] == 'c1/funding/funding_plan.md'
        assert json.loads(await server.read_funding_document(chat_id='c1', ctx=None))['document_content'] == '# Funding v2'
        old = s3.get_object(Bucket=BUCKET, Key='c1/funding/funding_plan.md', VersionId=first['s3_file_version_id'])
        assert old['Body'].read().decode().startswith('# Funding\n')

    async def test_each_chat_has_its_own_document(self, s3):
        await save(chat_id='c1', document_content='one')
        await save(chat_id='c2', document_content='two')

        assert json.loads(await server.read_funding_document(chat_id='c2', ctx=None))['document_content'] == 'two'

    async def test_an_s3_failure_is_reported(self, s3, monkeypatch):
        monkeypatch.setenv('S3_UPLOAD_BUCKET', 'no-such-bucket')

        result = await save()

        assert result['status'] == 'error' and result['message'].startswith('Failed to save funding document')
