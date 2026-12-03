"""Fixtures for the funding reviewer tests. Everything runs offline: S3 is moto and Bedrock is scripted."""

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
    for key in ('BEDROCK_MODEL_ID', 'BEDROCK_MAX_RETRIES', 'MAX_FILE_SIZE_MB', 'DEBUG_MODE', 'LOG_LEVEL'):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def s3():
    """A moto bucket holding the files a POC funding request refers to."""
    with mock_aws():
        client = boto3.client('s3', region_name=REGION)
        client.create_bucket(Bucket=BUCKET)
        yield client
