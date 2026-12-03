"""Fixtures for the WAFR server tests. Everything runs offline: S3 is moto, Bedrock and the WAFR API are faked."""

import sys
import types

import boto3
import pytest
from moto import mock_aws

REGION = 'us-east-1'
BUCKET = 'sera-test-uploads'


@pytest.fixture(autouse=True)
def offline_env(monkeypatch):
    for key in ('AWS_PROFILE', 'AWS_SESSION_TOKEN'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'testing')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'testing')
    monkeypatch.setenv('AWS_DEFAULT_REGION', REGION)
    monkeypatch.setenv('AWS_REGION', REGION)
    # Some code paths still call AWS APIs; with the network blocked, retrying them only adds waiting.
    monkeypatch.setenv('AWS_MAX_ATTEMPTS', '1')
    monkeypatch.setenv('AWS_RETRY_MODE', 'standard')
    # Without SERA's CustomerConfig, the S3 settings come from these variables.
    monkeypatch.setenv('S3_UPLOAD_BUCKET', BUCKET)

    class NoCustomerConfig:
        _config = None

        @classmethod
        def load_config(cls, *args, **kwargs):
            raise RuntimeError('no SERA config in tests')

    stub = types.ModuleType('config.app_config')
    stub.CustomerConfig = NoCustomerConfig
    monkeypatch.setitem(sys.modules, 'config.app_config', stub)


@pytest.fixture
def s3():
    """A versioned moto bucket, like the SERA document bucket."""
    with mock_aws():
        client = boto3.client('s3', region_name=REGION)
        client.create_bucket(Bucket=BUCKET)
        client.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={'Status': 'Enabled'})
        yield client
