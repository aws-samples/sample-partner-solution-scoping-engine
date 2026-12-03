"""Tests for the SOW configuration helpers: what they return without, and with, a SERA configuration."""

import pytest

from awslabs.sow_generator_mcp_server import config_utils


@pytest.fixture
def no_config(monkeypatch):
    monkeypatch.setattr(config_utils, 'get_sera_config', lambda: None)


@pytest.mark.usefixtures('no_config')
class TestDefaults:
    def test_labor_rates(self):
        rates = config_utils.get_labor_rates()

        assert rates['Cloud Architect'] == 265.0 and rates['Project Manager'] == 195.0

    def test_default_partner(self):
        assert config_utils.get_default_partner() == {'name': 'ExamplePartner', 'logo_url': '', 'contact_email': 'info@example.com'}

    def test_template_settings(self):
        assert config_utils.get_template_config('aws_map')['default_sprints'] == 3
        assert config_utils.get_template_config('aws_modernization')['default_duration_weeks'] == 8
        assert config_utils.get_template_config('unknown') == {}

    def test_assumptions_and_exclusions(self):
        assert len(config_utils.get_default_assumptions()) == 4 and len(config_utils.get_default_exclusions()) == 4

    def test_sow_generation_is_on_without_a_configuration(self):
        assert config_utils.is_sow_enabled() is True


def test_sow_generation_follows_the_enabled_setting(monkeypatch):
    monkeypatch.setattr(config_utils, 'get_sera_config', lambda: {'enabled': True})
    assert config_utils.is_sow_enabled() is True
    monkeypatch.setattr(config_utils, 'get_sera_config', lambda: {'enabled': False})
    assert config_utils.is_sow_enabled() is False


def test_the_configuration_comes_from_sera_config_sow_settings(monkeypatch):
    import sys
    import types

    class Config:
        _config = {'SOW_CONFIG': {'enabled': False, 'technical_personnel': {'X': {}}}, 'AWS_REGION': 'eu-west-1',
                   'S3_UPLOAD_BUCKET': 'docs', 'DYNAMODB_TABLE_NAME': 'chats'}

    stub = types.ModuleType('config.app_config')
    stub.CustomerConfig = Config
    monkeypatch.setitem(sys.modules, 'config.app_config', stub)

    assert config_utils.get_sera_config() == {
        'enabled': False, 'SOW_CONFIG': {'enabled': False, 'technical_personnel': {'X': {}}}, 'AWS_REGION': 'eu-west-1',
        'S3_UPLOAD_BUCKET': 'docs', 'DYNAMODB_TABLE_NAME': 'chats'}


def test_a_missing_configuration_gives_none(monkeypatch):
    # The shared fixture installs a CustomerConfig whose load always fails.
    assert config_utils.get_sera_config() is None
