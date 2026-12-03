"""Fixtures for the diagram server tests. Everything runs offline: S3 is moto."""

import sys
import types

import boto3
import pytest
from moto import mock_aws

BUCKET = 'sera-test-uploads'
REGION = 'us-east-1'


@pytest.fixture(autouse=True)
def offline_env(monkeypatch):
    for key in ('AWS_PROFILE', 'AWS_SESSION_TOKEN'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'testing')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'testing')
    monkeypatch.setenv('AWS_DEFAULT_REGION', REGION)
    monkeypatch.delenv('UPLOAD_TO_S3', raising=False)
    # Without SERA's CustomerConfig, the S3 settings come from these variables.
    monkeypatch.setenv('S3_UPLOAD_BUCKET', BUCKET)
    monkeypatch.setenv('AWS_REGION', REGION)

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
