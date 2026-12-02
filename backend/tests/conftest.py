"""Shared pytest fixtures for the SERA backend.

Everything here runs offline:
- AWS calls go to moto (DynamoDB, S3, Secrets Manager) with fake credentials.
- Redis is replaced by fakeredis.
- MCP servers are never started; MCPServerManager.initialize is stubbed.
- Configuration comes from config-template.json plus TEST_OVERRIDES, so the
  git-ignored backend/config/config.json is never read.
"""

import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import boto3
import fakeredis
import jwt
import pytest
from moto import mock_aws

BACKEND_DIR = Path(__file__).resolve().parent.parent
TEMPLATE_PATH = BACKEND_DIR / 'config' / 'config-template.json'

REGION = 'us-east-1'
CHATS_TABLE = 'sera-test-chats-data'
SUPPORT_TABLE = 'sera-test-support-relationship-data'
UPLOAD_BUCKET = 'sera-test-uploads'
STACK_PREFIX = 'sera-test'

TEST_OVERRIDES = {
    'AWS_REGION': REGION,
    'RUN_MODE': 'PROD',
    'AUTH_MODE': 'alb',
    'AUTH_TYPE': 'oauth2',
    # Take groups from the ALB JWT instead of calling Cognito.
    'ENABLE_EXTERNAL_IDP': 'true',
    'ENABLE_DEV_AUTH_BYPASS': 'false',
    'STACK_PREFIX': STACK_PREFIX,
    'DYNAMODB_TABLE_NAME': CHATS_TABLE,
    'DYNAMODB_RELATIONSHIPS_TABLE_NAME': SUPPORT_TABLE,
    'S3_UPLOAD_BUCKET': UPLOAD_BUCKET,
    'S3_DOCUMENTS_BUCKET': UPLOAD_BUCKET,
    'REDIS_HOST': 'localhost',
    'REDIS_PORT': '6379',
    'LOG_LEVEL': 'WARNING',
}

# Roles, mirroring backend/middleware/auth_middleware.py VALID_ROLES.
SELLER = 'sera_sales_person'
SALES_MANAGER = 'sera_sales_manager'
SA = 'sera_solutions_architect'
SA_MANAGER = 'sera_sa_manager'


def build_test_config(tmp_path, **overrides):
    config = json.loads(TEMPLATE_PATH.read_text())
    config.update(TEST_OVERRIDES)
    config['LOG_FILE'] = str(tmp_path / 'backend.log')
    config.update(overrides)
    return config


# ---------------------------------------------------------------------------
# Isolation (autouse)
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def fake_aws_credentials(monkeypatch):
    """Make sure no test can reach a real AWS account."""
    for key in ('AWS_PROFILE', 'AWS_SESSION_TOKEN', 'AWS_SECURITY_TOKEN'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'testing')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'testing')
    monkeypatch.setenv('AWS_DEFAULT_REGION', REGION)
    monkeypatch.setenv('AWS_CONFIG_FILE', os.devnull)
    monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', os.devnull)


@pytest.fixture(autouse=True)
def test_config(tmp_path, monkeypatch):
    """Load the test configuration into CustomerConfig.

    Returns the live config dict; tests may mutate it to change behavior.
    Both import names of the config module are patched (see
    reset_module_singletons for why there are two).
    """
    import importlib

    config = build_test_config(tmp_path)
    for module_name in ('backend.config.app_config', 'config.app_config'):
        customer_config = importlib.import_module(module_name).CustomerConfig
        monkeypatch.setattr(customer_config, '_config', config)
        monkeypatch.setattr(customer_config, 'load_config', classmethod(lambda cls, customer_id=None: None))
    return config


@pytest.fixture(autouse=True)
def reset_module_singletons():
    """Clear module-level caches so state never leaks between tests.

    Some modules are imported under two names (`backend.services.x` and
    `services.x`), which gives two separate module objects with separate
    caches, so both copies are reset.
    """
    import sys

    def reset():
        for prefix in ('backend.', ''):
            for name, attrs in (
                ('models.chat', ('_dynamodb_client', '_table_name')),
                ('models.support_relationship', ('_dynamodb_client', '_support_table_name')),
                ('services.db_service', ('_dynamodb_client', '_table_name')),
                ('services.auth_service', ('_auth_service',)),
            ):
                module = sys.modules.get(prefix + name)
                for attr in attrs if module else ():
                    setattr(module, attr, None)

    reset()
    yield
    reset()


# ---------------------------------------------------------------------------
# AWS (moto)
# ---------------------------------------------------------------------------

def _create_chats_table(client):
    client.create_table(
        TableName=CHATS_TABLE,
        BillingMode='PAY_PER_REQUEST',
        AttributeDefinitions=[
            {'AttributeName': name, 'AttributeType': 'S'}
            for name in ('user_id', 'timestamp', 'chat_id', 'stage', 'updated_at')
        ],
        KeySchema=[
            {'AttributeName': 'user_id', 'KeyType': 'HASH'},
            {'AttributeName': 'timestamp', 'KeyType': 'RANGE'},
        ],
        GlobalSecondaryIndexes=[
            {
                'IndexName': 'chat-id-gsi',
                'KeySchema': [
                    {'AttributeName': 'chat_id', 'KeyType': 'HASH'},
                    {'AttributeName': 'timestamp', 'KeyType': 'RANGE'},
                ],
                'Projection': {'ProjectionType': 'ALL'},
            },
            {
                'IndexName': 'stage-updated_at-index',
                'KeySchema': [
                    {'AttributeName': 'stage', 'KeyType': 'HASH'},
                    {'AttributeName': 'updated_at', 'KeyType': 'RANGE'},
                ],
                'Projection': {'ProjectionType': 'ALL'},
            },
        ],
    )


def _create_support_table(client):
    client.create_table(
        TableName=SUPPORT_TABLE,
        BillingMode='PAY_PER_REQUEST',
        AttributeDefinitions=[
            {'AttributeName': 'seller_id', 'AttributeType': 'S'},
            {'AttributeName': 'support_member_id', 'AttributeType': 'S'},
        ],
        KeySchema=[
            {'AttributeName': 'seller_id', 'KeyType': 'HASH'},
            {'AttributeName': 'support_member_id', 'KeyType': 'RANGE'},
        ],
    )


@pytest.fixture
def aws():
    """Mocked AWS with the SERA tables, upload bucket and Flask secret.

    Schemas mirror cloudformation/07-dynamodb.yaml.
    """
    with mock_aws():
        dynamodb = boto3.client('dynamodb', region_name=REGION)
        _create_chats_table(dynamodb)
        _create_support_table(dynamodb)

        boto3.client('s3', region_name=REGION).create_bucket(Bucket=UPLOAD_BUCKET)

        boto3.client('secretsmanager', region_name=REGION).create_secret(
            Name=f'{STACK_PREFIX}-flask-secret-key',
            SecretString=json.dumps({'secret_key': 'test-secret-key'}),
        )
        yield


# ---------------------------------------------------------------------------
# Flask app
# ---------------------------------------------------------------------------

@pytest.fixture
def fake_mcp():
    """Stub out MCP server startup and tool execution."""
    from backend.services.mcp_server_manager import MCPServerManager

    manager = MCPServerManager.get_instance()
    with patch.object(MCPServerManager, 'initialize', AsyncMock(return_value=[])), \
         patch.object(MCPServerManager, 'execute_tool', AsyncMock(return_value={'content': []})):
        yield manager


@pytest.fixture
def app(aws, fake_mcp):
    """A fully configured app from create_app(), with CSRF disabled.

    Use the `csrf_app` fixture for tests that need CSRF enforcement.
    """
    from backend.app import create_app

    with patch('redis.Redis', fakeredis.FakeRedis):
        flask_app = create_app('testing')

    flask_app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    yield flask_app


@pytest.fixture
def csrf_app(app):
    app.config['WTF_CSRF_ENABLED'] = True
    return app


@pytest.fixture
def client(app):
    return app.test_client()


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------

def alb_headers(email='seller@example.com', groups=(SELLER,), first_name='Test', last_name='User'):
    """Headers the ALB adds after Cognito sign-in (x-amzn-oidc-data)."""
    claims = {
        'email': email,
        'given_name': first_name,
        'family_name': last_name,
        'cognito:username': email,
        'custom:groups': json.dumps(list(groups)),
    }
    token = jwt.encode(claims, 'test-signing-key-at-least-32-bytes-long', algorithm='HS256')
    return {'x-amzn-oidc-data': token, 'Accept': 'application/json'}


@pytest.fixture
def as_user():
    """Factory: as_user(email, groups) -> request headers for that user."""
    return alb_headers
