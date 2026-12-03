"""Tests for the CloudFormation server tools, with a stubbed validator and a moto S3 bucket."""

import pytest

from awslabs.aws_cloudformation_generation_mcp_server import server
from awslabs.aws_cloudformation_generation_mcp_server.models import ValidationError
from awslabs.aws_cloudformation_generation_mcp_server.s3_manager import CloudFormationS3Manager

from conftest import BUCKET

VPC = 'AWSTemplateFormatVersion: "2010-09-09"\nResources:\n  Vpc:\n    Type: AWS::EC2::VPC\n'
BUCKET_TEMPLATE = 'AWSTemplateFormatVersion: "2010-09-09"\nResources:\n  B:\n    Type: AWS::S3::Bucket\n'


class FakeValidator:
    """Rejects the templates named in `failing`; accepts everything else."""

    def __init__(self, failing=()):
        self.failing = set(failing)
        self.seen = []

    def validate_multiple_templates(self, templates):
        self.seen.append(dict(templates))
        return [ValidationError(template_name=name, error_type='aws_validation', error_message=f'{name} is invalid',
                                aws_error_code='ValidationError', suggestions=['fix it'])
                for name in templates if name in self.failing]


@pytest.fixture
def validator(monkeypatch):
    fake = FakeValidator()
    monkeypatch.setattr(server, 'validator', fake)
    return fake


@pytest.fixture
def stored(s3, monkeypatch):
    manager = CloudFormationS3Manager()
    monkeypatch.setattr(server, 's3_manager', manager)
    return manager


async def validate(templates, chat_id='c1'):
    return await server.validate_and_store_cloudformation_templates(
        chat_id=chat_id, project_name='Acme', infrastructure_description='web app', templates=templates)


class TestValidateAndStore:
    async def test_no_templates(self, validator, stored):
        result = await validate([])

        assert result['status'] == 'error' and result['error_message'] == 'No templates provided for validation'

    @pytest.mark.parametrize('template', [{'name': 'a.yaml'}, {'content': 'x'}, 'not a dict'])
    async def test_every_template_needs_a_name_and_content(self, validator, stored, template):
        result = await validate([template])

        assert result['status'] == 'error' and 'must have' in result['error_message']
        assert validator.seen == []

    async def test_valid_templates_are_stored_with_metadata(self, validator, stored, s3):
        result = await validate([{'name': 'vpc.yaml', 'content': VPC}, {'name': 's3.yaml', 'content': BUCKET_TEMPLATE}])

        assert result['status'] == 'success' and result['templates_validated'] == 2
        assert result['message'] == 'Validated and stored 2 CloudFormation templates'
        assert {f['name'] for f in result['files']} == {'vpc.yaml', 's3.yaml'}
        vpc = next(f for f in result['files'] if f['name'] == 'vpc.yaml')
        assert (vpc['s3_key'], vpc['s3_url'], vpc['file_size']) == ('c1/cloudformation/vpc.yaml', f's3://{BUCKET}/c1/cloudformation/vpc.yaml', len(VPC))
        stored_object = s3.get_object(Bucket=BUCKET, Key='c1/cloudformation/vpc.yaml')
        assert stored_object['Body'].read().decode() == VPC
        assert stored_object['Metadata']['project-name'] == 'Acme'
        assert stored_object['ServerSideEncryption'] == 'AES256'
        assert vpc['version_id'] == stored_object['VersionId']
        assert s3.head_object(Bucket=BUCKET, Key='c1/cloudformation/vpc.yaml.metadata.json')

    async def test_the_first_error_is_returned_and_nothing_is_stored(self, validator, stored, s3):
        validator.failing = {'bad.yaml', 'worse.yaml'}

        result = await validate([{'name': 'vpc.yaml', 'content': VPC}, {'name': 'bad.yaml', 'content': 'x'}, {'name': 'worse.yaml', 'content': 'y'}])

        assert result == {
            'status': 'error', 'template_name': 'bad.yaml', 'error_type': 'aws_validation', 'error_message': 'bad.yaml is invalid',
            'aws_error_code': 'ValidationError', 'line_number': None, 'suggestions': ['fix it'],
        }
        assert 'Contents' not in s3.list_objects_v2(Bucket=BUCKET)

    async def test_unexpected_failures_become_error_results(self, stored, monkeypatch):
        class Broken:
            def validate_multiple_templates(self, templates):
                raise RuntimeError('boom')

        monkeypatch.setattr(server, 'validator', Broken())

        result = await validate([{'name': 'vpc.yaml', 'content': VPC}])

        assert result['status'] == 'error' and result['error_message'] == 'Internal server error: boom'


class TestListAndDownload:
    async def test_list_shows_templates_without_their_metadata_files(self, validator, stored):
        await validate([{'name': 'vpc.yaml', 'content': VPC}, {'name': 's3.yaml', 'content': BUCKET_TEMPLATE}])

        result = await server.list_cloudformation_templates('c1')

        assert result['status'] == 'success' and result['template_count'] == 2
        assert {t['name'] for t in result['templates']} == {'vpc.yaml', 's3.yaml'}
        assert all(t['validation_status'] == 'aws_validated' for t in result['templates'])

    async def test_list_is_per_chat(self, validator, stored):
        await validate([{'name': 'vpc.yaml', 'content': VPC}], chat_id='c1')

        assert (await server.list_cloudformation_templates('c2'))['template_count'] == 0

    async def test_download_returns_the_content_and_key(self, validator, stored):
        await validate([{'name': 'vpc.yaml', 'content': VPC + '# ünïcode\n'}])

        result = await server.download_cloudformation_template('c1', 'vpc.yaml')

        assert result['status'] == 'success' and result['content'] == VPC + '# ünïcode\n'
        assert result['s3_key'] == 'c1/cloudformation/vpc.yaml'

    async def test_download_a_specific_version(self, validator, stored):
        first = (await validate([{'name': 'vpc.yaml', 'content': VPC}]))['files'][0]['version_id']
        await validate([{'name': 'vpc.yaml', 'content': VPC + '# v2\n'}])

        result = await server.download_cloudformation_template('c1', 'vpc.yaml', version_id=first)

        assert result['content'] == VPC and result['version_id'] == first

    async def test_download_of_an_unknown_template(self, validator, stored):
        result = await server.download_cloudformation_template('c1', 'missing.yaml')

        assert result['status'] == 'error'
        assert result['error_message'] == 'Failed to download template: Template missing.yaml not found for chat c1'
        assert 'Check that the template exists for this chat session' in result['suggestions']


class TestWorkflowInstructions:
    async def test_the_instructions_name_the_chat_project_and_storage_location(self):
        text = await server.generate_cloudformation_templates('chat-42', 'Acme Platform')

        assert '**Project:** Acme Platform' in text and '**Chat ID:** chat-42' in text
        assert '`chat-42/cloudformation/`' in text
        assert '"chat_id": "chat-42"' in text and '"project_name": "Acme Platform"' in text
        assert 'validate_and_store_cloudformation_templates' in text


def test_s3_access_check(s3, stored):
    assert stored.validate_s3_access() is True
