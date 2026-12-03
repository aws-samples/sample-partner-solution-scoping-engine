"""Tests for the Terraform and CDK project analyzers, run against small projects on disk."""

import pytest

from awslabs.cost_analysis_mcp_server.cdk_analyzer import CDKAnalyzer, analyze_cdk_project
from awslabs.cost_analysis_mcp_server.terraform_analyzer import TerraformAnalyzer, analyze_terraform_project


def names(result):
    return [service['name'] for service in result['services']]


class TestTerraform:
    async def test_resources_and_data_sources_become_services(self, tmp_path):
        (tmp_path / 'main.tf').write_text('''
provider "aws" {
  region = "us-east-1"
}

resource "aws_s3_bucket" "logs" {}
resource "aws_lambda_function" "api" {}
resource "aws_lambda_permission" "api" {}
data "aws_caller_identity" "me" {}
resource "awscc_bedrock_agent" "agent" {}
resource "google_compute_instance" "other" {}
# resource "aws_dynamodb_table" "commented_out" {}
''')

        result = await analyze_terraform_project(str(tmp_path))

        assert result['status'] == 'success'
        assert result['details']['analysis_type'] == 'terraform'
        assert names(result) == ['s3', 'lambda', 'caller', 'bedrock']
        assert [s['provider'] for s in result['services']] == ['aws', 'aws', 'aws', 'awscc']
        assert all(s['source'] == 'terraform' for s in result['services'])

    async def test_services_are_found_in_subfolders_and_hcl_files(self, tmp_path):
        (tmp_path / 'modules' / 'db').mkdir(parents=True)
        (tmp_path / 'modules' / 'db' / 'rds.tf').write_text('resource "aws_rds_cluster" "db" {}\n')
        (tmp_path / 'live.hcl').write_text('resource "aws_sqs_queue" "q" {}\n')
        (tmp_path / 'notes.txt').write_text('resource "aws_ec2_instance" "ignored" {}\n')

        assert sorted(names(await analyze_terraform_project(str(tmp_path)))) == ['rds', 'sqs']

    async def test_each_service_is_listed_once(self, tmp_path):
        (tmp_path / 'a.tf').write_text('resource "aws_s3_bucket" "one" {}\nresource "aws_s3_bucket_policy" "two" {}\n')
        (tmp_path / 'b.tf').write_text('resource "aws_s3_bucket" "three" {}\n')

        assert names(await analyze_terraform_project(str(tmp_path))) == ['s3']

    @pytest.mark.parametrize('source,expected', [
        ('terraform-aws-modules/vpc/aws', 'vpc'),
        ('terraform-aws-modules/rds-aurora/aws', 'rds'),
        ('aws-ia/eks-blueprints/aws', 'eks'),
        ('someone/lambda-layer/aws', 'lambda'),
    ])
    async def test_registry_modules_map_to_a_service(self, tmp_path, source, expected):
        (tmp_path / 'main.tf').write_text(f'module "net" {{\n  source = "{source}"\n  name = "x"\n}}\n')

        result = await analyze_terraform_project(str(tmp_path))

        assert names(result) == [expected]
        assert result['services'][0]['source'] == 'terraform-module'
        assert result['services'][0]['module_source'] == source

    async def test_unknown_modules_are_listed_by_their_own_name(self, tmp_path):
        (tmp_path / 'main.tf').write_text('module "custom" {\n  source = "git::https://example.com/x.git"\n}\n')

        service = (await analyze_terraform_project(str(tmp_path)))['services'][0]

        assert (service['name'], service['provider'], service['module_name']) == ('custom', 'unknown', 'custom')

    async def test_local_modules_are_followed(self, tmp_path):
        (tmp_path / 'modules' / 'queue').mkdir(parents=True)
        (tmp_path / 'modules' / 'queue' / 'main.tf').write_text('resource "aws_sqs_queue" "q" {}\n')
        (tmp_path / 'main.tf').write_text('module "jobs" {\n  source = "./modules/queue"\n}\n')

        result = await analyze_terraform_project(str(tmp_path))

        assert ('sqs', 'terraform-module') in {(s['name'], s['source']) for s in result['services']}

    def test_module_blocks_are_read_up_to_the_closing_brace(self, tmp_path):
        content = 'module "a" {\n  source = "terraform-aws-modules/s3-bucket/aws"\n  versioning = "true",\n}\nmodule "b" {\n  source = "x"\n}\n'

        source, variables = TerraformAnalyzer(str(tmp_path))._extract_module_info(content, 0)

        assert source == 'terraform-aws-modules/s3-bucket/aws'
        assert variables == {'versioning': 'true'}

    async def test_a_missing_path_is_an_error(self, tmp_path):
        result = await analyze_terraform_project(str(tmp_path / 'nope'))

        assert result['status'] == 'error' and result['services'] == []
        assert result['details']['error'] == 'Path not found'

    async def test_an_empty_project_has_no_services(self, tmp_path):
        result = await TerraformAnalyzer(str(tmp_path)).analyze_project()

        assert result['status'] == 'success' and result['services'] == []


class TestCdk:
    async def test_python_imports(self, tmp_path):
        (tmp_path / 'app.py').write_text('''
from aws_cdk import (
    aws_s3 as s3,
    aws_lambda as _lambda,
    Duration,
)
from aws_cdk.aws_dynamodb import Table
import aws_cdk as cdk
''')
        (tmp_path / '__init__.py').write_text('from aws_cdk.aws_sqs import Queue\n')

        result = await analyze_cdk_project(str(tmp_path))

        assert result['status'] == 'success' and result['details']['analysis_type'] == 'cdk'
        assert names(result) == ['s3', 'lambda', 'dynamodb']
        assert all(s['source'] == 'cdk' for s in result['services'])

    async def test_typescript_imports(self, tmp_path):
        (tmp_path / 'stack.ts').write_text('''
import * as s3 from 'aws-cdk-lib/aws-s3';
import { Function } from "aws-cdk-lib/aws-lambda";
import * as cdk from 'aws-cdk-lib';
''')

        assert names(await analyze_cdk_project(str(tmp_path))) == ['s3', 'lambda']

    async def test_each_service_is_listed_once_across_files(self, tmp_path):
        (tmp_path / 'a.py').write_text('from aws_cdk.aws_s3 import Bucket\n')
        (tmp_path / 'b.py').write_text('from aws_cdk.aws_s3 import BucketPolicy\n')

        assert names(await CDKAnalyzer(str(tmp_path)).analyze_project()) == ['s3']

    async def test_a_missing_path_is_an_error(self, tmp_path):
        result = await analyze_cdk_project(str(tmp_path / 'nope'))

        assert result['status'] == 'error' and result['details']['error'] == 'Path not found'
