"""Tests for the diagram S3 helpers, the examples and icon catalog, and the request model."""

import pytest
from pydantic import ValidationError

from awslabs.aws_diagram_mcp_server import s3_manager
from awslabs.aws_diagram_mcp_server.diagrams_tools import get_diagram_examples, list_diagram_icons
from awslabs.aws_diagram_mcp_server.models import DiagramGenerateRequest, DiagramType

from conftest import BUCKET, REGION

PNG = b'\x89PNG\r\n\x1a\nfake'


class TestConfig:
    def test_settings_come_from_the_environment_without_sera_config(self):
        assert s3_manager.get_s3_config() == {'bucket': BUCKET, 'region': REGION}

    def test_sera_config_wins_when_it_loads(self, monkeypatch):
        import sys
        import types

        class Config:
            _config = {'loaded': True}
            get_sow_s3_bucket = staticmethod(lambda: 'sera-docs')
            get_aws_region = staticmethod(lambda: 'eu-west-1')

        stub = types.ModuleType('config.app_config')
        stub.CustomerConfig = Config
        monkeypatch.setitem(sys.modules, 'config.app_config', stub)

        assert s3_manager.get_s3_config() == {'bucket': 'sera-docs', 'region': 'eu-west-1'}


class TestS3:
    @pytest.fixture
    def png(self, tmp_path):
        path = tmp_path / 'diagram.png'
        path.write_bytes(PNG)
        return path

    async def test_upload_then_download_round_trip(self, s3, png, tmp_path):
        uploaded = await s3_manager.upload_diagram_to_s3('c1', str(png))

        assert uploaded['s3_key'] == 'c1/diagram/diagram.png'
        assert uploaded['file_size'] == str(len(PNG))
        target = tmp_path / 'back.png'
        assert await s3_manager.download_diagram_from_s3('c1', str(target)) == str(target)
        assert target.read_bytes() == PNG

    async def test_download_of_a_missing_diagram_fails(self, s3, tmp_path):
        with pytest.raises(Exception, match='S3 download failed'):
            await s3_manager.download_diagram_from_s3('nope', str(tmp_path / 'x.png'))

    async def test_upload_failure_is_reported(self, s3, png, monkeypatch):
        monkeypatch.setenv('S3_UPLOAD_BUCKET', 'no-such-bucket')

        with pytest.raises(Exception, match='S3 upload failed'):
            await s3_manager.upload_diagram_to_s3('c1', str(png))

    async def test_list_versions_newest_first(self, s3, png):
        await s3_manager.upload_diagram_to_s3('c1', str(png))
        png.write_bytes(PNG + b'-v2')
        await s3_manager.upload_diagram_to_s3('c1', str(png))

        listing = await s3_manager.list_diagram_versions('c1')

        assert (listing['chat_id'], listing['version_count']) == ('c1', 2)
        assert [v['is_latest'] for v in listing['versions']] == [True, False]
        assert listing['versions'][0]['size'] == len(PNG) + 3

    async def test_list_versions_of_an_empty_chat(self, s3):
        listing = await s3_manager.list_diagram_versions('empty')

        assert (listing['version_count'], listing['versions']) == (0, [])

    def test_access_check(self, s3, monkeypatch):
        assert s3_manager.validate_s3_access() is True
        monkeypatch.setenv('S3_UPLOAD_BUCKET', 'no-such-bucket')
        assert s3_manager.validate_s3_access() is False


class TestExamples:
    def test_all_examples_cover_every_diagram_type(self):
        examples = get_diagram_examples(DiagramType.ALL).examples

        assert {'aws_basic', 'aws_bedrock', 'sequence', 'flow', 'class', 'k8s_stateful', 'onprem_web_service'} <= set(examples)

    def test_filtering_by_type(self):
        aws = get_diagram_examples(DiagramType.AWS).examples

        assert set(aws) == {'aws_basic', 'aws_grouped_workers', 'aws_clustered_web_services', 'aws_event_processing', 'aws_bedrock'}
        assert all('Diagram(' in code for code in aws.values())


class TestIcons:
    def test_without_filters_only_providers_are_listed(self):
        result = list_diagram_icons()

        assert result.filtered is False
        assert {'aws', 'gcp', 'k8s', 'onprem'} <= set(result.providers)
        assert all(services == {} for services in result.providers.values())

    def test_a_provider_lists_its_services(self):
        result = list_diagram_icons(provider_filter='aws')

        assert result.filtered is True
        assert {'compute', 'database', 'network', 'storage'} <= set(result.providers['aws'])

    def test_a_service_lists_its_icons(self):
        icons = list_diagram_icons(provider_filter='aws', service_filter='compute').providers['aws']['compute']

        assert {'EC2', 'Lambda', 'Batch'} <= set(icons)

    def test_unknown_names_explain_what_was_not_found(self):
        assert list_diagram_icons(provider_filter='nope').filter_info == {'provider': 'nope', 'error': 'Provider not found'}
        assert list_diagram_icons(provider_filter='aws', service_filter='nope').filter_info == {
            'provider': 'aws', 'service': 'nope', 'error': 'Service not found'}


class TestRequestModel:
    def test_code_must_define_a_diagram(self):
        with pytest.raises(ValidationError, match='Diagram'):
            DiagramGenerateRequest(code='x = 1')

    def test_timeout_is_limited(self):
        with pytest.raises(ValidationError):
            DiagramGenerateRequest(code='with Diagram("x"): pass', timeout=301)
        assert DiagramGenerateRequest(code='with Diagram("x"): pass').timeout == 90
