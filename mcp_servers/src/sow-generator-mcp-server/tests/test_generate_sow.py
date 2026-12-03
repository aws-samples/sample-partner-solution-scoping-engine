"""Tests for the SOW tools end to end: validation, storage in S3, appendices, DynamoDB metadata, read and modify."""

import io
import json
from pathlib import Path

import boto3
import pytest
from docx import Document

from awslabs.sow_generator_mcp_server import server

from conftest import BUCKET, REGION

TEMPLATE = Path(__file__).resolve().parents[4] / 'backend' / 'config' / 'config-template.json'
SOW_CONFIG = json.loads(TEMPLATE.read_text())['SOW_CONFIG']
TABLE = 'sera-test-chats-data'

PNG = (b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc`\x00'
       b'\x02\x00\x00\x05\x00\x01\x0b\xe4\xcc\x00\x00\x00\x00IEND\xaeB`\x82')


@pytest.fixture(autouse=True)
def sera_config(monkeypatch):
    """The SOW settings come from the shipped config template, as for a fresh install."""
    config = {'enabled': True, 'SOW_CONFIG': SOW_CONFIG, 'AWS_REGION': REGION, 'S3_UPLOAD_BUCKET': BUCKET, 'DYNAMODB_TABLE_NAME': TABLE}
    monkeypatch.setattr(server, 'get_sera_config', lambda: config)
    return config


@pytest.fixture
def chats(s3):
    """The chats table with the real key schema, holding one chat."""
    client = boto3.client('dynamodb', region_name=REGION)
    client.create_table(
        TableName=TABLE, BillingMode='PAY_PER_REQUEST',
        AttributeDefinitions=[{'AttributeName': 'user_id', 'AttributeType': 'S'}, {'AttributeName': 'timestamp', 'AttributeType': 'S'}],
        KeySchema=[{'AttributeName': 'user_id', 'KeyType': 'HASH'}, {'AttributeName': 'timestamp', 'KeyType': 'RANGE'}])
    client.put_item(TableName=TABLE, Item={'user_id': {'S': 'alice@example.com'}, 'timestamp': {'S': 't1'}, 'chat_id': {'S': 'c1'}})
    return client


PERSONNEL = [{'role': 'Solutions Architect', 'name': 'Carol', 'hours_per_sprint': 38, 'responsibility': 'Design the platform'},
             {'role': 'DevOps Engineer', 'hours_per_sprint': 30}]
DELIVERABLES = [{'name': 'Design document', 'description': 'The target architecture'}]
TIMELINE = [{'name': 'Discovery', 'duration': 'weeks 1-2', 'description': 'Interviews'}]


async def generate(**overrides):
    args = dict(chat_id='c1', partner_name='Globex', customer_name='Acme', project_title='Platform migration',
                solution_description='A platform', executive_summary='Move the platform to AWS.', project_objective='Reduce cost',
                project_timeline=TIMELINE, project_personnel=PERSONNEL, project_deliverables=DELIVERABLES,
                template_type='standard_migration', project_assumptions=None, project_exclusions=None, ctx=None)
    args.update(overrides)
    return json.loads(await server.generate_sow_document(**args))


class TestValidation:
    async def test_every_missing_field_is_listed_with_the_reference_data(self):
        result = await generate(partner_name='  ', customer_name=None, project_title='', executive_summary=None,
                                project_objective=None, project_timeline=None, project_personnel=None, project_deliverables=None,
                                template_type=None)

        assert result['status'] == 'error' and result['error_type'] == 'missing_required_fields'
        assert result['missing_fields'] == ['partner_name', 'customer_name', 'project_title', 'executive_summary', 'project_objective',
                                            'project_timeline', 'project_personnel', 'project_deliverables', 'template_type']
        assert 'Solutions Architect' in result['available_personnel_data']
        assert set(result['available_template_types']) == {'aws_map', 'aws_modernization', 'standard_migration'}
        assert set(result['terms_and_conditions']) == {'payment_and_execution', 'liability_and_confidentiality'}

    async def test_an_unknown_template_lists_the_valid_ones(self):
        result = await generate(template_type='custom')

        assert result['error_type'] == 'invalid_template_type'
        assert result['valid_templates'] == ['aws_map', 'aws_modernization', 'standard_migration']

    async def test_unknown_roles_are_refused_with_the_valid_roles(self):
        result = await generate(project_personnel=[{'role': 'Wizard', 'hours_per_sprint': 10}, {'role': 'Cloud Poet', 'hours_per_sprint': 5}])

        assert result['error_type'] == 'invalid_personnel_roles'
        assert result['invalid_roles'] == ['Wizard', 'Cloud Poet'] and 'Solutions Architect' in result['valid_roles']

    @pytest.mark.parametrize('personnel', ['not json', '[]', [{'role': 'Solutions Architect'}]])
    async def test_malformed_personnel_is_explained(self, personnel):
        result = await generate(project_personnel=personnel)

        assert result['error_type'] == 'invalid_personnel_data'

    @pytest.mark.parametrize('field,value,error', [
        ('project_deliverables', [{'name': 'Only a name'}], 'invalid_deliverables_data'),
        ('project_deliverables', 'nope', 'invalid_deliverables_data'),
        ('project_timeline', [{'name': 'Phase', 'duration': 'week 1'}], 'invalid_timeline_data'),
        ('project_timeline', '[]', 'invalid_timeline_data'),
    ])
    async def test_malformed_deliverables_and_timeline_are_explained(self, field, value, error):
        result = await generate(**{field: value})

        assert result['error_type'] == error and result['action_required']

    async def test_nothing_is_stored_when_validation_fails(self, s3):
        await generate(template_type='custom')

        assert 'Contents' not in s3.list_objects_v2(Bucket=BUCKET)


class TestGeneration:
    async def test_the_sow_is_stored_as_docx_and_html_with_costs(self, s3, chats):
        result = await generate(project_assumptions='Access on day one, Weekly meetings', project_exclusions=['Refactoring'])

        assert result['status'] == 'success' and result['used_template_type'] == 'standard_migration'
        assert (result['s3_bucket'], result['s3_key']) == (BUCKET, 'c1/sow/StatementOfWork.docx')
        details = result['project_details']
        # 38 h x 3 sprints x $190 and 30 h x 3 sprints x $180, with the rates from the configuration.
        assert [(p['role'], p['total_hours'], p['total_cost']) for p in details['selected_personnel']] == [
            ('Solutions Architect', 114, 21_660.0), ('DevOps Engineer', 90, 16_200.0)]
        assert (details['total_per_sprint'], details['total_project_team_costs']) == (12_620.0, 37_860.0)
        assert details['assumptions'] == ['Access on day one', 'Weekly meetings'] and details['exclusions'] == ['Refactoring']
        assert details['selected_personnel'][0]['responsibility'] == 'Design the platform'
        keys = {o['Key'] for o in s3.list_objects_v2(Bucket=BUCKET)['Contents']}
        assert {'c1/sow/StatementOfWork.docx', 'c1/sow/StatementOfWork.html', 'c1/sow/StatementOfWork.metadata.json'} <= keys

    async def test_the_stored_docx_is_a_document_for_this_customer(self, s3, chats):
        result = await generate(customer_name='Acme Corp')

        body = s3.get_object(Bucket=BUCKET, Key=result['s3_key'])['Body'].read()
        text = '\n'.join(p.text for p in Document(io.BytesIO(body)).paragraphs)
        assert 'Statement of Work' in text and 'Acme Corp' in text and result['file_size'] == len(body)

    async def test_missing_responsibilities_come_from_the_configuration(self, s3, chats):
        result = await generate()

        devops = result['project_details']['selected_personnel'][1]
        assert devops['responsibility'] == '; '.join(SOW_CONFIG['technical_personnel']['DevOps Engineer']['responsibilities'])
        assert devops['name'] == SOW_CONFIG['technical_personnel']['DevOps Engineer']['name']

    async def test_personnel_timeline_and_deliverables_can_be_json_strings(self, s3, chats):
        result = await generate(project_personnel=json.dumps(PERSONNEL), project_timeline=json.dumps(TIMELINE),
                                project_deliverables=json.dumps(DELIVERABLES))

        assert result['status'] == 'success'

    async def test_the_metadata_is_saved_on_the_chat(self, s3, chats):
        result = await generate()

        item = chats.get_item(TableName=TABLE, Key={'user_id': {'S': 'alice@example.com'}, 'timestamp': {'S': 't1'}})['Item']
        metadata = item['sow_metadata']['M']
        assert metadata['status']['S'] == 'generated' and metadata['customer_name']['S'] == 'Acme'
        assert metadata['s3_key']['S'] == result['s3_key'] and metadata['version_id']['S'] == result['s3_file_version_id']

    async def test_existing_documents_become_appendices(self, s3, chats):
        s3.put_object(Bucket=BUCKET, Key='c1/diagram/diagram.png', Body=PNG)
        s3.put_object(Bucket=BUCKET, Key='c1/pricing/pricing.md', Body=b'# Costs\n\n| Service | Cost |\n|---|---|\n| S3 | $5 |\n')

        await generate()

        html = s3.get_object(Bucket=BUCKET, Key='c1/sow/StatementOfWork.html')['Body'].read().decode()
        assert 'Appendix A: Architecture Diagram' in html and 'Appendix B: Cost Analysis Report' in html
        assert 'data:image/png;base64,' in html and '<td>$5</td>' in html

    async def test_a_chat_without_documents_has_no_appendices(self, s3, chats):
        await generate()

        html = s3.get_object(Bucket=BUCKET, Key='c1/sow/StatementOfWork.html')['Body'].read().decode()
        assert 'class="appendices-section"' not in html

    async def test_a_second_run_is_a_new_version(self, s3, chats):
        first = await generate()
        second = await generate(customer_name='Acme Corp')

        assert first['s3_file_version_id'] != second['s3_file_version_id']


class TestReadAndModify:
    async def test_read_returns_the_stored_html(self, s3, chats):
        await generate()

        result = json.loads(await server.read_sow_document(chat_id='c1', ctx=None))

        assert result['status'] == 'success' and 'Platform migration' in result['html_content']
        assert result['content_length'] == len(result['html_content'])

    async def test_read_before_generation_explains(self, s3):
        result = json.loads(await server.read_sow_document(chat_id='nope', ctx=None))

        assert result['status'] == 'error' and 'may not exist yet' in result['message']

    async def test_modify_stores_the_new_html_and_a_new_docx(self, s3, chats):
        await generate()
        html = '<html><body><h1>Revised scope</h1><p>Only the database.</p></body></html>'

        result = json.loads(await server.modify_sow_document(chat_id='c1', modified_html=html, modification_notes='Narrowed', ctx=None))

        assert result['status'] == 'success' and result['modification_notes'] == 'Narrowed'
        assert s3.get_object(Bucket=BUCKET, Key='c1/sow/StatementOfWork.html')['Body'].read().decode() == html
        body = s3.get_object(Bucket=BUCKET, Key='c1/sow/StatementOfWork.docx')['Body'].read()
        assert 'Only the database.' in '\n'.join(p.text for p in Document(io.BytesIO(body)).paragraphs)
        versions = s3.list_object_versions(Bucket=BUCKET, Prefix='c1/sow/StatementOfWork.docx')['Versions']
        assert len(versions) == 2


class TestTemplatesTool:
    async def test_without_configured_templates_the_built_in_ones_are_described(self):
        result = (await server.get_sow_templates(ctx=None))['templates']

        assert set(result) == {'aws_map', 'aws_modernization', 'custom'}
        assert (result['aws_map']['default_sprints'], result['aws_map']['default_duration_weeks']) == (3, 6)
        assert 'Executive Readout' in result['aws_map']['key_deliverables']
        assert result['aws_modernization']['use_case'].startswith('AWS application modernization')

    async def test_configured_templates_get_their_use_case_and_deliverables(self, monkeypatch):
        config = {'templates': {'aws_map': {'name': 'Mine'}, 'other': {'name': 'Other'}}}
        monkeypatch.setattr(server, 'get_sera_config', lambda: config)

        result = (await server.get_sow_templates(ctx=None))['templates']

        assert result['aws_map']['name'] == 'Mine' and 'use_case' in result['aws_map'] and result['aws_map']['key_deliverables']
        assert result['other'] == {'name': 'Other'}
