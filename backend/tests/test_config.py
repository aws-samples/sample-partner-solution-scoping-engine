"""Tests for backend/config/app_config.py (CustomerConfig)."""

import json

import pytest

from backend.config import app_config
from backend.config.app_config import ConfigurationError, CustomerConfig

# Captured at import time, before the autouse test_config fixture stubs it out.
REAL_LOAD_CONFIG = CustomerConfig.__dict__['load_config']


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    """Point load_config at tmp_path/config.json and restore the real loader."""
    monkeypatch.setattr(app_config, '__file__', str(tmp_path / 'app_config.py'))
    monkeypatch.setattr(CustomerConfig, 'load_config', REAL_LOAD_CONFIG)
    return tmp_path


def write_config(directory, data):
    (directory / 'config.json').write_text(json.dumps(data) if not isinstance(data, str) else data)


def complete_config(**overrides):
    config = {key: f'value-{key}' for key in CustomerConfig.REQUIRED_KEYS}
    config.update(overrides)
    return config


# ---------------------------------------------------------------------------
# load_config
# ---------------------------------------------------------------------------

def test_loads_a_complete_config(config_dir):
    write_config(config_dir, complete_config(AWS_REGION='eu-west-1'))

    CustomerConfig.load_config()

    assert CustomerConfig.get_value('AWS_REGION') == 'eu-west-1'


def test_customer_id_is_added(config_dir):
    write_config(config_dir, complete_config())

    CustomerConfig.load_config(customer_id='acme')

    assert CustomerConfig.get_value('CUSTOMER_ID') == 'acme'


def test_missing_file_raises(config_dir):
    with pytest.raises(ConfigurationError, match='not found'):
        CustomerConfig.load_config()


def test_invalid_json_raises(config_dir):
    write_config(config_dir, '{not json')
    with pytest.raises(ConfigurationError, match='parsing'):
        CustomerConfig.load_config()


def test_missing_required_keys_are_listed(config_dir):
    config = complete_config()
    del config['AWS_REGION'], config['DYNAMODB_TABLE_NAME']
    write_config(config_dir, config)

    with pytest.raises(ConfigurationError) as error:
        CustomerConfig.load_config()

    assert 'AWS_REGION' in str(error.value)
    assert 'DYNAMODB_TABLE_NAME' in str(error.value)


def test_template_has_every_required_key():
    """config-template.json is what deployments copy to config.json."""
    from conftest import TEMPLATE_PATH
    template = json.loads(TEMPLATE_PATH.read_text())
    assert [key for key in CustomerConfig.REQUIRED_KEYS if key not in template] == []


# ---------------------------------------------------------------------------
# Getters
# ---------------------------------------------------------------------------

def test_get_value_default(test_config):
    assert CustomerConfig.get_value('NOT_SET', 'fallback') == 'fallback'


@pytest.mark.parametrize('getter,key', [
    (CustomerConfig.get_aws_region, 'AWS_REGION'),
    (CustomerConfig.get_bedrock_model_id, 'BEDROCK_MODEL_ID'),
    (CustomerConfig.get_bedrock_aws_profile, 'BEDROCK_AWS_PROFILE'),
])
def test_required_getters_raise_when_unset(test_config, getter, key):
    test_config[key] = ''
    with pytest.raises(ConfigurationError):
        getter()


@pytest.mark.parametrize('mode,expected', [('DEV', True), ('dev', True), ('PROD', False), ('', False)])
def test_is_development_mode(test_config, mode, expected):
    test_config['RUN_MODE'] = mode
    assert CustomerConfig.is_development_mode() is expected


def test_run_mode_defaults_to_prod(test_config):
    del test_config['RUN_MODE']
    assert CustomerConfig.get_run_mode() == 'PROD'
    assert CustomerConfig.is_development_mode() is False


def test_bedrock_retry_defaults(test_config):
    test_config.pop('BEDROCK_RETRY_CONFIG', None)
    assert CustomerConfig.get_bedrock_max_retries() == 20
    assert CustomerConfig.get_bedrock_throttle_delay() == 30


def test_bedrock_retry_from_config(test_config):
    test_config['BEDROCK_RETRY_CONFIG'] = {'max_retries': 3, 'throttle_delay_seconds': 5}
    assert CustomerConfig.get_bedrock_max_retries() == 3
    assert CustomerConfig.get_bedrock_throttle_delay() == 5


def test_dev_test_user_default(test_config):
    test_config.pop('DEV_TEST_USER', None)
    assert CustomerConfig.get_dev_test_user_config()['groups'] == ['sera_sales_person']


@pytest.mark.parametrize('extension,expected', [
    ('pdf', True), ('.pdf', True), ('.PDF', True), ('Pdf', True),
    ('exe', False), ('.exe', False), ('', False), ('pdf.exe', False),
])
def test_is_extension_allowed(test_config, extension, expected):
    test_config['FILE_CLASSIFICATION_CONFIG'] = {'allowed_extensions': ['pdf', 'docx']}
    assert CustomerConfig.is_extension_allowed(extension) is expected


def test_extension_allowlist_may_include_dots(test_config):
    test_config['FILE_CLASSIFICATION_CONFIG'] = {'allowed_extensions': ['.csv']}
    assert CustomerConfig.is_extension_allowed('csv') is True


def test_no_allowlist_allows_nothing(test_config):
    test_config['FILE_CLASSIFICATION_CONFIG'] = {}
    assert CustomerConfig.is_extension_allowed('pdf') is False


def test_sow_defaults_when_unconfigured(test_config):
    test_config['SOW_CONFIG'] = {}
    assert CustomerConfig.is_sow_enabled() is False
    assert CustomerConfig.get_sow_labor_rates() == {}
    assert CustomerConfig.get_sow_default_partner()['name'] == 'ExamplePartner'
    assert CustomerConfig.get_sow_s3_settings()['folder_structure'] == '{chat_id}/sow/'
    assert CustomerConfig.get_sow_template_config('missing') == {}


@pytest.mark.parametrize('role,expected', [
    ('sera_solutions_architect', True), ('sera_sa_manager', True), ('sera_sales_person', False),
])
def test_can_user_review_sow_default_roles(test_config, role, expected):
    test_config['SOW_CONFIG'] = {}
    assert CustomerConfig.can_user_review_sow(role) is expected


def test_aws_service_validations_load_from_their_own_file():
    rules = CustomerConfig.get_aws_service_validations()
    assert isinstance(rules, dict) and rules
    for rule in rules.values():
        assert isinstance(rule.get('replaces', []), list)
        assert isinstance(rule.get('has_new_features', []), list)


def test_readable_saml_group_name(test_config):
    test_config['SAML_GROUP_MAPPINGS'] = {'guid-1': 'sera_solutions_architect'}
    assert CustomerConfig.get_readable_saml_group_name('guid-1') == 'sera_solutions_architect'
    assert CustomerConfig.get_readable_saml_group_name('guid-2') == 'guid-2'
