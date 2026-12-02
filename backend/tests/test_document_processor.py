"""Tests for DocumentProcessor: Bedrock content blocks, signed URLs and local uploads.

Upload validation for files sent with chat messages is in test_uploads.py.
"""

import base64
import json
import time
from urllib.parse import parse_qs, urlparse

import boto3
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from backend.services.document_processor import DocumentProcessor as DP


# ---------------------------------------------------------------------------
# format_file_for_bedrock
# ---------------------------------------------------------------------------

def file_obj(name, content_type, content=b'data', too_large=False):
    return {'name': name, 'content': content, 'content_type': content_type,
            'size': len(content), 'too_large': too_large}


@pytest.mark.parametrize('content_type,fmt', [
    ('image/jpeg', 'jpeg'), ('image/jpg', 'jpeg'), ('image/png', 'png'),
    ('image/gif', 'gif'), ('image/webp', 'webp'), ('image/bmp', 'jpeg'),
])
def test_images_become_image_blocks(content_type, fmt):
    block = DP.format_file_for_bedrock(file_obj('pic', content_type, b'\x89PNG'))
    assert block == {'image': {'format': fmt, 'source': {'bytes': b'\x89PNG'}}}


@pytest.mark.parametrize('name,content_type,fmt', [
    ('a.pdf', 'application/pdf', 'pdf'),
    ('a.docx', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document', 'docx'),
    ('a.doc', 'application/msword', 'docx'),
    ('a.xlsx', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'xlsx'),
    ('a.pptx', 'application/vnd.openxmlformats-officedocument.presentationml.presentation', 'pptx'),
    ('a.rtf', 'application/rtf', 'rtf'),
    ('a.txt', 'text/plain', 'txt'),
    ('a.csv', 'text/csv', 'txt'),
    ('a.json', 'application/json', 'txt'),
    ('notes.md', 'application/octet-stream', 'txt'),
])
def test_documents_become_document_blocks(name, content_type, fmt):
    block = DP.format_file_for_bedrock(file_obj(name, content_type))
    assert block['document']['format'] == fmt
    assert block['document']['source'] == {'bytes': b'data'}
    assert block['document']['name'] == name.rsplit('.', 1)[0]


def test_document_names_are_sanitized_for_bedrock():
    block = DP.format_file_for_bedrock(file_obj('Q3 report_v2.final.pdf', 'application/pdf'))
    assert block['document']['name'] == 'Q3 report_v2_final'


def test_citations_are_added_only_when_enabled(test_config):
    test_config['BEDROCK_CITATIONS_ENABLED'] = False
    assert 'citations' not in DP.format_file_for_bedrock(file_obj('a.pdf', 'application/pdf'))['document']

    test_config['BEDROCK_CITATIONS_ENABLED'] = True
    document = DP.format_file_for_bedrock(file_obj('a.pdf', 'application/pdf'))['document']
    assert document['citations'] == {'enabled': True}
    assert "'a.pdf'" in document['context']


def test_too_large_files_become_a_text_note():
    block = DP.format_file_for_bedrock(
        {'name': 'big.pdf', 'content': b'', 'content_type': 'application/pdf', 'size': 30 * 1024 * 1024, 'too_large': True})
    assert set(block) == {'text'}
    assert 'big.pdf (30.00MB)' in block['text'] and 'too large' in block['text']


def test_unsupported_types_become_a_description():
    block = DP.format_file_for_bedrock(file_obj('a.zip', 'application/zip'))
    assert set(block) == {'text'}
    assert 'a.zip (application/zip' in block['text']


@pytest.mark.parametrize('content_type', ['image/png', 'application/pdf', 'text/plain'])
def test_empty_files_are_skipped(content_type):
    assert DP.format_file_for_bedrock(file_obj('a', content_type, b'')) is None


# ---------------------------------------------------------------------------
# S3 presigned URLs
# ---------------------------------------------------------------------------

def test_s3_signed_url_uses_the_configured_bucket(aws, test_config):
    url = urlparse(DP.generate_s3_signed_url('s3://some-other-bucket/chat-1/diagram.png'))

    assert test_config['S3_UPLOAD_BUCKET'] in url.netloc + url.path
    assert url.path.endswith('/chat-1/diagram.png')
    assert 'some-other-bucket' not in url.geturl()


@pytest.mark.parametrize('minutes,expected', [('5', '300'), ('60', '3600'), ('not-a-number', '3600')])
def test_s3_signed_url_expiry(aws, test_config, minutes, expected):
    test_config['SINGED_URL_TIME'] = minutes
    query = parse_qs(urlparse(DP.generate_s3_signed_url('chat-1/a.pdf')).query)
    # boto3 presigns S3 with SigV2 by default, so expiry is an absolute epoch time.
    remaining = int(query['Expires'][0]) - time.time()
    assert int(expected) - 5 <= remaining <= int(expected) + 1


# ---------------------------------------------------------------------------
# CloudFront signed URLs
# ---------------------------------------------------------------------------

@pytest.fixture(scope='module')
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def cloudfront(tmp_path, test_config, rsa_key):
    key_path = tmp_path / 'cf.pem'
    key_path.write_bytes(rsa_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
    test_config.update(CLOUDFRONT_DOMAIN='https://docs.example.com', CLOUDFRONT_KEY_PAIR_ID='K2TESTKEY',
                       CLOUDFRONT_PRIVATE_KEY_PATH=str(key_path), SINGED_URL_TIME='30')
    return rsa_key.public_key()


def cf_b64decode(value):
    return base64.b64decode(value.replace('-', '+').replace('_', '=').replace('~', '/'))


def assert_valid_canned_signature(signed_url, public_key, resource):
    query = parse_qs(urlparse(signed_url).query)
    expires = int(query['Expires'][0])
    policy = json.dumps({'Statement': [{'Resource': resource, 'Condition': {'DateLessThan': {'AWS:EpochTime': expires}}}]},
                        separators=(',', ':'))
    public_key.verify(cf_b64decode(query['Signature'][0]), policy.encode(), padding.PKCS1v15(), hashes.SHA1())
    assert query['Key-Pair-Id'] == ['K2TESTKEY']
    return expires


def test_cloudfront_url_is_signed_for_the_object(cloudfront):
    url = DP.get_cloudfront_signed_url('s3://bucket/chat-1/uploads/a.pdf')

    assert url.startswith('https://docs.example.com/chat-1/uploads/a.pdf?')
    expires = assert_valid_canned_signature(url, cloudfront, 'https://docs.example.com/chat-1/uploads/a.pdf')
    assert 29 * 60 <= expires - time.time() <= 30 * 60 + 5


def test_cloudfront_url_with_version_signs_the_version(cloudfront):
    url = DP.get_cloudfront_signed_url_with_version('s3://bucket/chat-1/a.pdf', 'v123')

    assert url.startswith('https://docs.example.com/chat-1/a.pdf?versionId=v123&')
    assert_valid_canned_signature(url, cloudfront, 'https://docs.example.com/chat-1/a.pdf?versionId=v123')


def test_cloudfront_url_without_version(cloudfront):
    url = DP.get_cloudfront_signed_url_with_version('chat-1/a.pdf', None)
    assert url.startswith('https://docs.example.com/chat-1/a.pdf?Expires=')


def test_cloudfront_signature_does_not_cover_other_objects(cloudfront):
    from cryptography.exceptions import InvalidSignature
    url = DP.get_cloudfront_signed_url('chat-1/a.pdf')
    with pytest.raises(InvalidSignature):
        assert_valid_canned_signature(url, cloudfront, 'https://docs.example.com/chat-2/a.pdf')


@pytest.mark.parametrize('missing', ['CLOUDFRONT_DOMAIN', 'CLOUDFRONT_KEY_PAIR_ID', 'CLOUDFRONT_PRIVATE_KEY_PATH'])
def test_cloudfront_requires_configuration(cloudfront, test_config, missing):
    test_config[missing] = ''
    with pytest.raises(Exception):
        DP.get_cloudfront_signed_url('chat-1/a.pdf')


# ---------------------------------------------------------------------------
# upload_local_file_to_s3
# ---------------------------------------------------------------------------

@pytest.fixture
def local_png(tmp_path):
    path = tmp_path / 'diagram.png'
    path.write_bytes(b'png')
    return path


@pytest.mark.parametrize('setting,deleted', [('True', True), ('true', True), ('False', False), (False, False), (True, True)])
def test_local_upload(aws, test_config, local_png, setting, deleted):
    test_config['DELETE_LOCAL_FILE_AFTER_BACKUP_S3'] = setting
    bucket = test_config['S3_UPLOAD_BUCKET']

    result = DP.upload_local_file_to_s3(bucket, str(local_png), 'chat-1')

    assert result == {'status': 'success', 'message': 'File uploaded successfully',
                      's3_uri': f's3://{bucket}/chat-1/diagram.png'}
    obj = boto3.client('s3').get_object(Bucket=bucket, Key='chat-1/diagram.png')
    assert obj['Body'].read() == b'png' and obj['ServerSideEncryption'] == 'AES256'
    assert local_png.exists() is not deleted


def test_local_upload_missing_file(aws, test_config, tmp_path):
    with pytest.raises(FileNotFoundError):
        DP.upload_local_file_to_s3(test_config['S3_UPLOAD_BUCKET'], str(tmp_path / 'nope.png'), 'chat-1')
