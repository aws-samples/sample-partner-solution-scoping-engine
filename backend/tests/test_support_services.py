"""Tests for token usage logging, audit logging, notifications, db_service,
the file reader and the ElastiCache IAM credential provider."""

import datetime
import json
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import boto3
import botocore.auth
import botocore.awsrequest
import botocore.credentials
import pytest

from backend.services import audit_service, db_service
from backend.services.notification_service import NotificationService
from backend.services.token_usage_logger import TokenUsageLogger
from backend.utils.file_reader import FileContentReader
from backend.utils.redis_credential_provider import ElastiCacheIAMProvider
from conftest import CHATS_TABLE


# ---------------------------------------------------------------------------
# TokenUsageLogger
# ---------------------------------------------------------------------------

def test_token_usage_is_written_to_a_date_partition(aws, test_config):
    bucket = test_config['S3_UPLOAD_BUCKET']
    fixed = datetime.datetime(2026, 3, 7, 9, 30, 15, 123456)
    with patch('backend.services.token_usage_logger.datetime') as clock:
        clock.utcnow.return_value = fixed
        TokenUsageLogger(bucket).log_usage('alice', 'c1', 100, 40, 'model-x')

    key = 'year=2026/month=03/day=07/20260307_093015_123456.json'
    obj = boto3.client('s3').get_object(Bucket=bucket, Key=key)
    assert obj['ContentType'] == 'application/json'
    assert json.loads(obj['Body'].read()) == {
        'timestamp': '2026-03-07T09:30:15.123456Z', 'user_id': 'alice', 'chat_id': 'c1',
        'input_tokens': 100, 'output_tokens': 40, 'total_tokens': 140, 'model_id': 'model-x'}


def test_token_usage_defaults_model_and_never_raises(aws):
    TokenUsageLogger('missing-bucket').log_usage('alice', 'c1', 1, 1)


# ---------------------------------------------------------------------------
# audit_service
# ---------------------------------------------------------------------------

def test_audit_log_accepts_complete_records():
    assert audit_service.log_token_usage('cust', 'alice', 'c1', 'model', {'input_tokens': 1, 'output_tokens': 2}) is True


@pytest.mark.parametrize('missing', ['customer_id', 'user_id', 'chat_id', 'model_invoked'])
def test_audit_log_rejects_missing_identifiers(missing):
    args = {'customer_id': 'cust', 'user_id': 'alice', 'chat_id': 'c1', 'model_invoked': 'model'}
    args[missing] = ''
    assert audit_service.log_token_usage(usage_data={}, **args) is False


# ---------------------------------------------------------------------------
# NotificationService
# ---------------------------------------------------------------------------

@pytest.fixture
def ses():
    client = MagicMock()
    with patch('backend.services.notification_service.boto3.client', return_value=client):
        yield client


def test_review_request_email_goes_to_each_sa(ses, test_config):
    test_config.update(SES_FROM_EMAIL='noreply@sera.example.com', APP_BASE_URL='https://sera.example.com')

    NotificationService.send_sa_review_notification('c1', 'Acme backup', 'alice@example.com',
                                                     ['carol@example.com', 'dave@example.com'])

    recipients = [call.kwargs['Destination']['ToAddresses'] for call in ses.send_email.call_args_list]
    assert recipients == [['carol@example.com'], ['dave@example.com']]
    message = ses.send_email.call_args.kwargs
    assert message['Source'] == 'noreply@sera.example.com'
    assert message['Message']['Subject']['Data'] == 'New SA Review Request: Acme backup'
    assert 'https://sera.example.com/sa-review' in message['Message']['Body']['Html']['Data']
    assert 'alice@example.com' in message['Message']['Body']['Text']['Data']


def test_review_ready_email_links_to_the_chat(ses, test_config):
    test_config['APP_BASE_URL'] = 'https://sera.example.com'

    NotificationService.send_review_ready_notification('c1', 'Acme backup', 'alice@example.com', 'carol@example.com')

    message = ses.send_email.call_args.kwargs
    assert message['Destination'] == {'ToAddresses': ['alice@example.com']}
    assert message['Message']['Subject']['Data'] == 'SA Review Complete: Acme backup'
    assert 'https://sera.example.com/chat/c1' in message['Message']['Body']['Html']['Data']


def test_email_failures_do_not_raise(ses):
    ses.send_email.side_effect = RuntimeError('SES throttled')
    NotificationService.send_review_ready_notification('c1', 'n', 'alice@example.com', 'carol@example.com')
    NotificationService.send_sa_review_notification('c1', 'n', 'alice@example.com', ['carol@example.com'])


# ---------------------------------------------------------------------------
# db_service
# ---------------------------------------------------------------------------

KEY = {'user_id': {'S': 'alice'}, 'timestamp': {'S': 't1'}}


@pytest.mark.usefixtures('aws')
class TestDBService:
    def test_crud(self):
        assert db_service.ddb_save_item({**KEY, 'chat_id': {'S': 'c1'}}) is True
        assert db_service.ddb_get_item(KEY)['chat_id'] == {'S': 'c1'}

        assert db_service.ddb_update_item(KEY, 'SET stage = :s', {':s': {'S': 'X'}}) is True
        assert db_service.ddb_get_item(KEY)['stage'] == {'S': 'X'}

        assert db_service.ddb_update_item(KEY, 'SET #n = :v', {':v': {'S': 'name'}}, {'#n': 'chat_name'}) is True
        assert db_service.ddb_get_item(KEY)['chat_name'] == {'S': 'name'}

        assert db_service.ddb_delete_item(KEY) is True
        assert db_service.ddb_get_item(KEY) is None

    def test_query_and_scan(self):
        for ts in ('t1', 't2', 't3'):
            db_service.ddb_save_item({'user_id': {'S': 'alice'}, 'timestamp': {'S': ts}, 'chat_id': {'S': ts}})
        db_service.ddb_save_item({'user_id': {'S': 'bob'}, 'timestamp': {'S': 't9'}, 'chat_id': {'S': 'b'}})

        newest_first = db_service.ddb_query('user_id = :u', {':u': {'S': 'alice'}}, scan_index_forward=False)
        assert [i['timestamp']['S'] for i in newest_first] == ['t3', 't2', 't1']

        assert {i['chat_id']['S'] for i in db_service.ddb_scan('chat_id = :c', {':c': {'S': 'b'}})} == {'b'}
        assert len(db_service.ddb_scan()) == 4

    def test_scan_follows_pagination(self):
        client = MagicMock()
        client.scan.side_effect = [{'Items': [{'a': 1}], 'LastEvaluatedKey': {'k': 1}}, {'Items': [{'a': 2}]}]
        with patch.object(db_service, '_get_dynamodb_client', return_value=client):
            assert db_service.ddb_scan() == [{'a': 1}, {'a': 2}]
        assert client.scan.call_args_list[1].kwargs['ExclusiveStartKey'] == {'k': 1}

    def test_coach_config_round_trip(self):
        assert db_service.get_coach_config('alice') is None
        db_service.save_coach_config('alice', {'userName': 'Alice', 'userRole': 'seller', 'insights': 'x',
                                               'debounceSeconds': 5, 'maxWaitSeconds': 40})
        assert db_service.get_coach_config('alice') == {
            'userName': 'Alice', 'userRole': 'seller', 'insights': 'x', 'debounceSeconds': 5, 'maxWaitSeconds': 40}

    def test_user_id_from_chat_id(self):
        db_service.ddb_save_item({'user_id': {'S': 'alice@example.com'}, 'timestamp': {'S': 't1'}, 'chat_id': {'S': 'c1'}})
        db_service.ddb_save_item({'user_id': {'S': 'bot_123'}, 'timestamp': {'S': 't2'}, 'chat_id': {'S': 'c2'}})

        assert db_service.get_user_id_from_chat_id('c1') == 'alice@example.com'
        assert db_service.get_user_id_from_chat_id('c2') is None
        assert db_service.get_user_id_from_chat_id('nope') is None

    def test_table_name_comes_from_config(self):
        assert db_service._get_table_name() == CHATS_TABLE


# ---------------------------------------------------------------------------
# FileContentReader
# ---------------------------------------------------------------------------

@pytest.fixture
def reader(aws, test_config):
    s3 = boto3.client('s3')
    bucket = test_config['S3_UPLOAD_BUCKET']
    s3.put_object(Bucket=bucket, Key='c1/notes.txt', Body='hello wörld'.encode('utf-8'))
    s3.put_object(Bucket=bucket, Key='c1/latin.txt', Body='café'.encode('latin-1'))
    s3.put_object(Bucket=bucket, Key='c1/big.txt', Body=b'x' * 2000)
    s3.put_object(Bucket=bucket, Key='c1/blob.bin', Body=b'\x00\x01')
    return FileContentReader(s3), bucket


def test_reads_utf8_and_latin1_text(reader):
    r, bucket = reader
    assert r.read_file_content(f's3://{bucket}/c1/notes.txt', 'text/plain') == 'hello wörld'
    assert r.read_file_content(f's3://{bucket}/c1/latin.txt', 'text/plain') == 'café'


def test_large_files_are_not_read(reader):
    r, bucket = reader
    assert r.read_file_content(f's3://{bucket}/c1/big.txt', 'text/plain', max_size=1000) == '[File too large to read: 2000 bytes]'


def test_binary_files_are_described(reader):
    r, bucket = reader
    assert r.read_file_content(f's3://{bucket}/c1/blob.bin', 'application/octet-stream') == '[Binary file: application/octet-stream]'


@pytest.mark.parametrize('url', ['https://example.com/x', 's3://bucket-only', 's3://bucket/missing.txt'])
def test_invalid_or_missing_files_return_none(reader, url):
    r, _ = reader
    assert r.read_file_content(url, 'text/plain') is None


def test_file_summary(reader):
    r, bucket = reader
    summary = r.get_file_summary({'original_filename': 'notes.txt', 'type': 'text/plain', 'file_size': '12',
                                  's3_url': f's3://{bucket}/c1/notes.txt'})
    assert summary.startswith('\n--- File: notes.txt ---\nType: text/plain\nSize: 12 bytes\n')
    assert 'Content:\nhello wörld\n' in summary and summary.endswith('--- End of File ---\n')


# ---------------------------------------------------------------------------
# ElastiCacheIAMProvider
# ---------------------------------------------------------------------------

def botocore_token(now, cluster, user, region, access_key, secret_key, session_token=None):
    """The reference: botocore's own SigV4 query signer."""
    creds = botocore.credentials.Credentials(access_key, secret_key, session_token)
    request = botocore.awsrequest.AWSRequest(method='GET', url=f'http://{cluster}/',
                                             params={'Action': 'connect', 'User': user})
    with patch('botocore.auth.get_current_datetime', return_value=now):
        botocore.auth.SigV4QueryAuth(creds, 'elasticache', region, expires=900).add_auth(request)
    return parse_qs(urlsplit(request.url).query)


@pytest.mark.parametrize('now', [datetime.datetime(2026, 1, 1, 0, 5), datetime.datetime(2026, 6, 15, 12, 0)])
def test_token_matches_botocore_sigv4(now):
    provider = ElastiCacheIAMProvider('sera-user', 'sera-redis', 'eu-west-1')
    token = provider._get_auth_token('AKIDEXAMPLE', 'secret', now, {'Action': 'connect', 'User': 'sera-user'})

    assert token.startswith('sera-redis/?')
    ours = parse_qs(token.split('?', 1)[1])
    reference = botocore_token(now, 'sera-redis', 'sera-user', 'eu-west-1', 'AKIDEXAMPLE', 'secret')
    assert ours == reference


def test_credentials_include_the_session_token(monkeypatch):
    monkeypatch.setenv('AWS_SESSION_TOKEN', 'session-token-123')

    token = ElastiCacheIAMProvider('sera-user', 'sera-redis', 'us-east-1')._generate_iam_auth_token()

    query = parse_qs(token.split('?', 1)[1])
    assert query['X-Amz-Security-Token'] == ['session-token-123']
    assert query['Action'] == ['connect'] and query['User'] == ['sera-user']
    assert query['X-Amz-Expires'] == ['900']


def test_get_credentials_returns_user_and_token():
    provider = ElastiCacheIAMProvider('sera-user', 'sera-redis', 'us-east-1')
    user, token = provider.get_credentials()
    assert user == 'sera-user' and token.startswith('sera-redis/?')


def test_region_defaults_to_config(test_config):
    test_config['AWS_REGION'] = 'ap-southeast-2'
    assert ElastiCacheIAMProvider('u', 'c').region == 'ap-southeast-2'
