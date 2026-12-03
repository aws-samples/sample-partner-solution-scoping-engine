"""Tests for the infrastructure-as-code evidence extractor that feeds the pillar scores."""

import json

import pytest

from awslabs.aws_well_architected_framework_mcp_server.core.iac_evidence_extractor import IaCEvidenceExtractor, IaCType

CFN = '''AWSTemplateFormatVersion: "2010-09-09"
Resources:
  Bucket:
    Type: AWS::S3::Bucket
    Properties:
      BucketEncryption:
        ServerSideEncryptionConfiguration:
          - ServerSideEncryptionByDefault:
              SSEAlgorithm: aws:kms
      VersioningConfiguration:
        Status: Enabled
  Db:
    Type: AWS::RDS::DBInstance
    Properties:
      MultiAZ: true
      StorageEncrypted: true
      BackupRetentionPeriod: 7
  Fn:
    Type: AWS::Lambda::Function
    Properties:
      Runtime: python3.12
'''

TERRAFORM = '''resource "aws_s3_bucket" "logs" {
  bucket = "logs"
}
resource "aws_db_instance" "db" {
  multi_az = true
  storage_encrypted = true
}
resource "aws_lambda_function" "fn" {
  runtime = "python3.12"
}
'''


@pytest.fixture(scope='module')
def extractor():
    return IaCEvidenceExtractor()


class TestCloudFormation:
    def test_resources_and_services_are_found(self, extractor):
        result = extractor.extract_from_document(CFN)

        assert result.iac_type == IaCType.CLOUDFORMATION
        assert [(r.resource_type, r.service_name, r.resource_name) for r in result.resources] == [
            ('AWS::S3::Bucket', 'S3', 'Bucket'), ('AWS::RDS::DBInstance', 'RDS', 'Db'), ('AWS::Lambda::Function', 'Lambda', 'Fn')]
        assert result.services == {'S3', 'RDS', 'Lambda'}
        assert result.extraction_metadata == {'resource_count': 3, 'service_count': 3, 'extraction_method': 'yaml_parse'}

    def test_configuration_evidence_is_collected(self, extractor):
        result = extractor.extract_from_document(CFN)

        assert result.security_features['kms_encryption'] is True
        assert result.reliability_features['multi_az_enabled'] is True and result.reliability_features['backup_configured'] is True

    def test_patterns_follow_from_the_services(self, extractor):
        patterns = extractor.extract_from_document(CFN).architecture_patterns

        assert {'Serverless', 'Multi-AZ Deployment', 'Infrastructure as Code'} <= set(patterns)

    def test_a_json_template_is_read_too(self, extractor):
        template = json.dumps({'Resources': {'Q': {'Type': 'AWS::SQS::Queue', 'Properties': {}}}})

        result = extractor.extract_from_document(template)

        assert result.iac_type == IaCType.CLOUDFORMATION and result.services == {'SQS'}

    def test_a_template_without_encryption_has_no_encryption_evidence(self, extractor):
        template = 'Resources:\n  Bucket:\n    Type: AWS::S3::Bucket\n    Properties: {}\n'

        result = extractor.extract_from_document(template)

        assert not result.security_features.get('kms_encryption')


class TestTerraform:
    def test_resources_and_services_are_found(self, extractor):
        result = extractor.extract_from_document(TERRAFORM)

        assert result.iac_type == IaCType.TERRAFORM
        assert [(r.resource_type, r.service_name) for r in result.resources] == [
            ('aws_s3_bucket', 'S3'), ('aws_db_instance', 'RDS'), ('aws_lambda_function', 'Lambda')]
        assert result.extraction_metadata['extraction_method'] == 'regex_parse'

    def test_multi_az_is_detected(self, extractor):
        assert extractor.extract_from_document(TERRAFORM).reliability_features['multi_az_enabled'] is True


class TestOtherText:
    @pytest.mark.parametrize('text', ['We use some servers and a database.', '', 'Resources are limited this quarter.'])
    def test_text_that_is_not_infrastructure_code_gives_an_empty_result(self, extractor, text):
        result = extractor.extract_from_document(text)

        assert result.iac_type == IaCType.UNKNOWN and result.resources == [] and result.services == set()
        assert result.extraction_metadata['extraction_method'] == 'none'
