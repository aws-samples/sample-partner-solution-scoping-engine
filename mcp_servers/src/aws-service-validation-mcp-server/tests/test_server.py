"""Unit tests for the AWS Service Validation MCP server.

All boto3 lookups and network calls are patched, so these tests need no AWS
credentials and no internet access.
"""

from unittest.mock import AsyncMock, patch

import pytest
from mcp.server.fastmcp import Context

from awslabs.aws_service_validation_mcp_server import server

# Importing the server puts backend/ on sys.path, so its config package resolves.
from config.app_config import ConfigurationError  # noqa: E402

MODULE = 'awslabs.aws_service_validation_mcp_server.server'

VALIDATIONS = {
    'evs': {'replaces': ['vmc', 'vmware-cloud-on-aws'], 'has_new_features': []},
    'datazone': {'replaces': [], 'has_new_features': ['Regional expansion', 'SageMaker governance']},
}


@pytest.fixture
def ctx():
    return AsyncMock(spec=Context)


@pytest.fixture
def validations():
    with patch(f'{MODULE}.SERVICE_VALIDATIONS', VALIDATIONS):
        yield VALIDATIONS


def lookups(boto3_exists, available_exists):
    """Patch both service-existence checks."""
    return (
        patch(f'{MODULE}.validate_service_boto3', return_value=boto3_exists),
        patch(f'{MODULE}.is_service_available', return_value=available_exists),
    )


class TestFindReplacementService:
    def test_returns_replacement_when_listed(self):
        name, config = server.find_replacement_service('vmc', VALIDATIONS)
        assert name == 'evs'
        assert config is VALIDATIONS['evs']

    def test_returns_none_when_not_listed(self):
        assert server.find_replacement_service('lambda', VALIDATIONS) == (None, None)

    def test_empty_validations(self):
        assert server.find_replacement_service('vmc', {}) == (None, None)


class TestHasNewFeatures:
    def test_true_when_features_listed(self):
        assert server.has_new_features('datazone', VALIDATIONS) is True

    def test_false_when_feature_list_empty(self):
        assert server.has_new_features('evs', VALIDATIONS) is False

    def test_false_for_unknown_service(self):
        assert server.has_new_features('lambda', VALIDATIONS) is False


class TestIsServiceAvailable:
    def test_known_service(self):
        assert server.is_service_available('s3') is True

    def test_unknown_service(self):
        assert server.is_service_available('not-a-real-service') is False


class TestValidateAwsServices:
    async def test_valid_service(self, ctx, validations):
        p1, p2 = lookups(True, True)
        with p1, p2:
            result = await server.validate_aws_services(['lambda'], ctx)

        entry = result['results']['lambda']
        assert entry['status'] == 'valid'
        assert entry['action_required'] is None
        assert entry['alternatives'] is None
        assert result['valid_services'] == 1

    async def test_valid_service_with_new_features_asks_for_doc_search(self, ctx, validations):
        p1, p2 = lookups(True, True)
        with p1, p2:
            result = await server.validate_aws_services(['datazone'], ctx)

        entry = result['results']['datazone']
        assert entry['status'] == 'valid'
        assert 'Regional expansion' in entry['action_required']
        assert 'search_aws_documentation' in entry['action_required']

    @pytest.mark.parametrize('boto3_exists,available_exists', [(True, False), (False, True)])
    async def test_valid_when_only_one_check_passes(self, ctx, validations, boto3_exists, available_exists):
        p1, p2 = lookups(boto3_exists, available_exists)
        with p1, p2:
            result = await server.validate_aws_services(['ec2'], ctx)

        assert result['results']['ec2']['status'] == 'valid'

    async def test_deprecated_service_points_to_replacement(self, ctx, validations):
        p1, p2 = lookups(False, False)
        with p1, p2:
            result = await server.validate_aws_services(['vmc'], ctx)

        entry = result['results']['vmc']
        assert entry['status'] == 'deprecated'
        assert entry['alternatives'] == ['evs']
        assert 'Use evs instead' in entry['action_required']
        assert result['deprecated_services'] == 1

    async def test_input_is_trimmed_and_lowercased(self, ctx, validations):
        p1, p2 = lookups(False, False)
        with p1, p2:
            result = await server.validate_aws_services(['  VMC '], ctx)

        # Results are keyed by the raw input; the normalized name is in 'service'.
        entry = result['results']['  VMC ']
        assert entry['service'] == 'vmc'
        assert entry['status'] == 'deprecated'

    async def test_invalid_service_searches_for_alternatives(self, ctx, validations):
        p1, p2 = lookups(False, False)
        search = AsyncMock(return_value='Use search_aws_documentation tool')
        with p1, p2, patch(f'{MODULE}.search_aws_for_alternatives', search):
            result = await server.validate_aws_services(['made-up-service'], ctx)

        entry = result['results']['made-up-service']
        assert entry['status'] == 'invalid'
        assert entry['action_required'] == 'Use search_aws_documentation tool'
        search.assert_awaited_once_with('made-up-service')
        assert result['invalid_services'] == 1

    async def test_lookup_exception_is_reported_per_service(self, ctx, validations):
        with patch(f'{MODULE}.validate_service_boto3', side_effect=RuntimeError('boom')), \
             patch(f'{MODULE}.is_service_available', return_value=True):
            result = await server.validate_aws_services(['s3'], ctx)

        entry = result['results']['s3']
        assert entry['status'] == 'error'
        assert 'boom' in entry['error']

    async def test_summary_counts_mixed_batch(self, ctx, validations):
        def exists(name):
            return name in {'s3', 'lambda'}

        search = AsyncMock(return_value='search')
        with patch(f'{MODULE}.validate_service_boto3', side_effect=exists), \
             patch(f'{MODULE}.is_service_available', side_effect=exists), \
             patch(f'{MODULE}.search_aws_for_alternatives', search):
            result = await server.validate_aws_services(['s3', 'lambda', 'vmc', 'nope'], ctx)

        assert result['total_validated'] == 4
        assert result['valid_services'] == 2
        assert result['deprecated_services'] == 1
        assert result['invalid_services'] == 1


class TestGetAvailableAwsServices:
    async def test_returns_sorted_service_list(self, ctx):
        result = await server.get_available_aws_services(ctx)

        assert result['status'] == 'success'
        assert result['total_services'] == len(result['services']) > 0
        assert result['services'] == sorted(result['services'])
        assert 's3' in result['services']


class TestWithoutBackendConfig:
    """The server must work when backend/config/config.json is absent."""

    @pytest.fixture
    def no_config_json(self):
        with patch('config.app_config.CustomerConfig.load_config', side_effect=ConfigurationError('missing')):
            yield

    async def test_valid_service(self, ctx, validations, no_config_json):
        with patch.object(server, 'is_service_available', return_value=True):
            result = await server.validate_aws_services(['s3'], ctx)

        assert result['results']['s3']['status'] == 'valid'

    def test_unknown_service_still_detected(self, no_config_json):
        assert server.validate_service_boto3('not-a-real-service') is False

    def test_region_falls_back_to_environment(self, no_config_json, monkeypatch):
        monkeypatch.delenv('AWS_REGION', raising=False)
        monkeypatch.setenv('AWS_DEFAULT_REGION', 'eu-west-1')
        assert server.get_region() == 'eu-west-1'

    def test_region_default(self, no_config_json, monkeypatch):
        monkeypatch.delenv('AWS_REGION', raising=False)
        monkeypatch.delenv('AWS_DEFAULT_REGION', raising=False)
        assert server.get_region() == 'us-east-1'

    def test_validation_rules_still_load(self, no_config_json):
        rules = server.load_service_validations()
        assert 'vmc' in server.find_replacement_service('vmc', rules)[1]['replaces']


def test_region_comes_from_backend_config_when_present():
    with patch('config.app_config.CustomerConfig.load_config'), \
         patch('config.app_config.CustomerConfig.get_aws_region', return_value='ap-southeast-2'):
        assert server.get_region() == 'ap-southeast-2'
