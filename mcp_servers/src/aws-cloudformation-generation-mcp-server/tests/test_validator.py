"""Tests for the CloudFormation validator, against a stubbed CloudFormation API."""

import pytest
from botocore.exceptions import BotoCoreError
from botocore.stub import Stubber

from awslabs.aws_cloudformation_generation_mcp_server.aws_validator import CloudFormationValidator

TEMPLATE = 'AWSTemplateFormatVersion: "2010-09-09"\nResources:\n  Bucket:\n    Type: AWS::S3::Bucket\n'


@pytest.fixture
def validator():
    return CloudFormationValidator()


@pytest.fixture
def stub(validator):
    with Stubber(validator.cfn_client) as stubber:
        yield stubber


def reject(stub, code, message, body=TEMPLATE):
    stub.add_client_error('validate_template', service_error_code=code, service_message=message,
                          expected_params={'TemplateBody': body})


class TestValidateTemplate:
    def test_a_valid_template_returns_nothing(self, validator, stub):
        stub.add_response('validate_template', {'Parameters': []}, {'TemplateBody': TEMPLATE})

        assert validator.validate_template('s3.yaml', TEMPLATE) is None
        stub.assert_no_pending_responses()

    def test_a_rejected_template_carries_the_aws_error(self, validator, stub):
        reject(stub, 'ValidationError', 'Template format error: Unresolved resource dependencies [Vpc] in the Resources block')

        error = validator.validate_template('ec2.yaml', TEMPLATE)

        assert (error.template_name, error.error_type, error.aws_error_code) == ('ec2.yaml', 'aws_validation', 'ValidationError')
        assert error.error_message == 'Template format error: Template format error: Unresolved resource dependencies [Vpc] in the Resources block'
        assert error.suggestions[0] == 'Check that referenced resources are defined in the template'

    def test_credential_and_network_failures_are_reported_separately(self, validator, monkeypatch):
        def fail(**kwargs):
            raise BotoCoreError()

        monkeypatch.setattr(validator.cfn_client, 'validate_template', fail)

        error = validator.validate_template('s3.yaml', TEMPLATE)

        assert error.error_type == 'aws_api_error'
        assert error.error_message.startswith('AWS API error:')
        assert 'Check AWS credentials and network connectivity' in error.suggestions

    def test_several_templates_report_each_failure(self, validator, stub):
        stub.add_response('validate_template', {}, {'TemplateBody': 'good'})
        reject(stub, 'ValidationError', 'Invalid template property or properties [Foo]', body='bad-1')
        reject(stub, 'AccessDenied', 'not allowed', body='bad-2')

        errors = validator.validate_multiple_templates({'a.yaml': 'good', 'b.yaml': 'bad-1', 'c.yaml': 'bad-2'})

        assert [(e.template_name, e.aws_error_code) for e in errors] == [('b.yaml', 'ValidationError'), ('c.yaml', 'AccessDenied')]


class TestSuggestions:
    @pytest.mark.parametrize('message,first', [
        ('Unresolved resource dependencies [Vpc] in the Resources block', 'Check that referenced resources are defined in the template'),
        ('Template format error: AWS::Foo::Bar is not supported', 'Check AWS documentation for supported resource types'),
        ('Invalid template property or properties [Foo]', 'Check AWS documentation for valid resource properties'),
        ('Template parameter Env must have a value', 'Provide a default value for the parameter'),
        ('Circular dependency between resources: [A, B]', 'Review resource dependencies to identify circular references'),
    ])
    def test_known_error_messages_get_specific_advice(self, validator, message, first):
        suggestions = validator._generate_error_suggestions('SomeCode', message)

        assert suggestions[0] == first
        assert len(suggestions) == 3

    @pytest.mark.parametrize('code,expected', [
        ('AccessDenied', 'Check AWS IAM permissions for CloudFormation'),
        ('InvalidParameterValue', 'Verify parameter values match expected formats'),
        ('LimitExceeded', 'Check AWS service limits for resources in the template'),
    ])
    def test_error_codes_add_their_own_advice(self, validator, code, expected):
        assert expected in validator._generate_error_suggestions(code, 'something else')

    def test_message_advice_comes_before_code_advice(self, validator):
        suggestions = validator._generate_error_suggestions('ValidationError', 'Circular dependency between resources')

        assert suggestions[0].startswith('Review resource dependencies')
        assert suggestions[-1] == 'Check AWS documentation for the specific error'

    def test_unknown_errors_get_general_advice(self, validator):
        assert validator._generate_error_suggestions('Odd', 'strange') == [
            'Review the CloudFormation template syntax',
            'Check AWS documentation for the resource types used',
            'Validate template parameters and their values',
            'Ensure proper IAM permissions for CloudFormation',
        ]


class TestSummaryAndCost:
    def test_summary_maps_the_aws_fields(self, validator, stub):
        stub.add_response('get_template_summary', {
            'Description': 'A bucket', 'Parameters': [{'ParameterKey': 'Env'}],
            'ResourceTypes': ['AWS::S3::Bucket', 'AWS::IAM::Role'], 'Capabilities': ['CAPABILITY_IAM'],
        }, {'TemplateBody': TEMPLATE})

        assert validator.get_template_summary(TEMPLATE) == {
            'description': 'A bucket', 'parameters': [{'ParameterKey': 'Env'}],
            'resources': ['AWS::S3::Bucket', 'AWS::IAM::Role'], 'capabilities': ['CAPABILITY_IAM'], 'resource_count': 2,
        }

    def test_summary_failure_gives_an_empty_result(self, validator, stub):
        stub.add_client_error('get_template_summary', service_error_code='ValidationError')

        assert validator.get_template_summary(TEMPLATE) == {}

    def test_cost_estimate_sends_parameters_as_strings(self, validator, stub):
        stub.add_response('estimate_template_cost', {'Url': 'https://calculator.example/estimate'}, {
            'TemplateBody': TEMPLATE,
            'Parameters': [{'ParameterKey': 'Count', 'ParameterValue': '3'}, {'ParameterKey': 'Env', 'ParameterValue': 'prod'}],
        })

        assert validator.estimate_template_cost(TEMPLATE, {'Count': 3, 'Env': 'prod'}) == 'https://calculator.example/estimate'

    def test_cost_estimate_failure_gives_none(self, validator, stub):
        stub.add_client_error('estimate_template_cost', service_error_code='ValidationError')

        assert validator.estimate_template_cost(TEMPLATE) is None
