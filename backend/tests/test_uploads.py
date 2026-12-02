"""Upload validation.

The UI uploads files with a chat message; the backend stores them with
DocumentProcessor.upload_file_objects_to_s3. These tests call that function
against moto S3 and check what ends up in the bucket.
"""

import io

import boto3
import pytest
from werkzeug.datastructures import FileStorage

from backend.services.document_processor import DocumentProcessor

CHAT = 'chat-123'


@pytest.fixture
def bucket(aws, test_config):
    return test_config['S3_UPLOAD_BUCKET']


def upload(*files, classifications=None):
    return DocumentProcessor.upload_file_objects_to_s3(list(files), CHAT, classifications)


def make_file(name, content=b'%PDF-1.4 test', content_type='application/octet-stream'):
    return FileStorage(stream=io.BytesIO(content), filename=name, content_type=content_type)


def stored_keys(bucket):
    response = boto3.client('s3').list_objects_v2(Bucket=bucket)
    return sorted(obj['Key'] for obj in response.get('Contents', []))


def tags(bucket, key):
    tag_set = boto3.client('s3').get_object_tagging(Bucket=bucket, Key=key)['TagSet']
    return {t['Key']: t['Value'] for t in tag_set}


# ---------------------------------------------------------------------------
# What gets stored
# ---------------------------------------------------------------------------

def test_allowed_file_is_stored_under_the_chat_uploads_prefix(bucket):
    processed, for_bedrock = upload(make_file('Architecture Notes.pdf', b'%PDF-1.4 hello'))

    key = f'{CHAT}/uploads/Architecture_Notes.pdf'
    assert stored_keys(bucket) == [key]
    obj = boto3.client('s3').get_object(Bucket=bucket, Key=key)
    assert obj['Body'].read() == b'%PDF-1.4 hello'
    assert obj['ServerSideEncryption'] == 'AES256'
    assert obj['ContentType'] == 'application/pdf'

    assert processed[0]['s3_key'] == key
    assert processed[0]['original_display_filename'] == 'Architecture Notes.pdf'
    assert processed[0]['file_size'] == str(len(b'%PDF-1.4 hello'))
    assert for_bedrock[0]['content'] == b'%PDF-1.4 hello'
    assert for_bedrock[0]['too_large'] is False


def test_s3_tags_identify_the_chat_and_file(bucket):
    upload(make_file('Report (final).pdf'), classifications={'Report (final).pdf': 'architecture_doc'})

    stored = tags(bucket, f'{CHAT}/uploads/Report_final.pdf')
    assert stored.pop('UploadDate')
    assert stored == {
        'ChatId': CHAT,
        'OriginalFilename': 'Report _final_.pdf',
        'DocumentType': 'architecture_doc',
    }


def test_classification_falls_back_to_the_secure_filename(bucket):
    processed, _ = upload(make_file('my report.pdf'), classifications={'my_report.pdf': 'sow'})
    assert processed[0]['document_classification'] == 'sow'


def test_unclassified_file_has_no_document_type(bucket):
    processed, _ = upload(make_file('notes.txt', b'hi'))
    assert processed[0]['document_classification'] is None
    assert 'DocumentType' not in tags(bucket, f'{CHAT}/uploads/notes.txt')


@pytest.mark.parametrize('name,expected', [
    ('notes.md', 'text/markdown'),
    ('notes.txt', 'text/plain'),
    ('data.csv', 'text/csv'),
    ('data.json', 'application/json'),
    ('deck.pptx', 'application/vnd.openxmlformats-officedocument.presentationml.presentation'),
    ('photo.JPG', 'image/jpeg'),
])
def test_content_type_comes_from_the_extension_not_the_browser(bucket, name, expected):
    processed, _ = upload(make_file(name, b'x', content_type='application/octet-stream'))
    assert processed[0]['type'] == expected


# ---------------------------------------------------------------------------
# What gets rejected
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('name', [
    'malware.exe',
    'report.pdf.exe',
    'page.html',
    'script.js',
    'archive.zip',
    'noextension',
    '.pdf',
])
def test_disallowed_extensions_are_skipped(bucket, name):
    processed, for_bedrock = upload(make_file(name))

    assert processed == [] and for_bedrock == []
    assert stored_keys(bucket) == []


def test_extension_check_is_case_insensitive(bucket):
    processed, _ = upload(make_file('REPORT.PDF'))
    assert processed[0]['s3_key'] == f'{CHAT}/uploads/REPORT.PDF'


def test_extension_allowlist_comes_from_config(bucket, test_config):
    test_config['FILE_CLASSIFICATION_CONFIG'] = {**test_config['FILE_CLASSIFICATION_CONFIG'],
                                                 'allowed_extensions': ['txt']}
    processed, _ = upload(make_file('a.pdf'), make_file('b.txt', b'b'))
    assert [p['original_filename'] for p in processed] == ['b.txt']


def test_file_without_a_name_is_skipped(bucket):
    processed, _ = upload(make_file(''))
    assert processed == []
    assert stored_keys(bucket) == []


def test_only_allowed_files_are_kept_from_a_mixed_batch(bucket):
    processed, _ = upload(make_file('ok.pdf'), make_file('bad.exe'), make_file('ok2.csv', b'a,b'))
    assert stored_keys(bucket) == [f'{CHAT}/uploads/ok.pdf', f'{CHAT}/uploads/ok2.csv']
    assert len(processed) == 2


# ---------------------------------------------------------------------------
# Filenames can't escape the chat prefix
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('name', [
    '../../etc/passwd.pdf',
    '..\\..\\windows\\system.pdf',
    '/absolute/path/file.pdf',
    'a/../../b.pdf',
    f'../{CHAT}-other/uploads/x.pdf',
    '....//....//x.pdf',
    'name\x00.pdf',
])
def test_filenames_cannot_escape_the_chat_uploads_prefix(bucket, name):
    processed, _ = upload(make_file(name))

    for key in stored_keys(bucket):
        assert key.startswith(f'{CHAT}/uploads/')
        stored_name = key[len(f'{CHAT}/uploads/'):]
        # A single path segment: '..' inside a name like 'a_.._b.pdf' is harmless.
        assert stored_name not in ('', '.', '..')
        assert '/' not in stored_name and '\\' not in stored_name and '\x00' not in stored_name
    for item in processed:
        assert item['s3_key'].startswith(f'{CHAT}/uploads/')


# ---------------------------------------------------------------------------
# Bedrock size limits
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('name,size,too_large', [
    ('small.png', 5 * 1024 * 1024, False),
    ('big.png', 5 * 1024 * 1024 + 1, True),
    ('doc.pdf', 20 * 1024 * 1024, False),
    ('bigdoc.pdf', 20 * 1024 * 1024 + 1, True),
])
def test_files_over_the_bedrock_limit_are_not_sent_to_bedrock(bucket, name, size, too_large):
    _, for_bedrock = upload(make_file(name, b'0' * size))

    assert for_bedrock[0]['too_large'] is too_large
    assert (for_bedrock[0]['content'] == b'') is too_large


# ---------------------------------------------------------------------------
# Name sanitizers
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('name,expected', [
    ('Architecture Notes.pdf', 'Architecture Notes'),
    ('report_v2.final.docx', 'report_v2_final'),
    ('a   b\t\tc.txt', 'a b c'),
    ('Q3 (draft) [v1].pdf', 'Q3 (draft) [v1]'),
    ('résumé.pdf', 'r_sum_'),
    ('<script>.pdf', '_script_'),
    ('', 'document'),
    (None, 'document'),
    ('   .pdf', 'document'),
])
def test_sanitize_filename_for_bedrock(name, expected):
    assert DocumentProcessor.sanitize_filename_for_bedrock(name) == expected


@pytest.mark.parametrize('value,expected', [
    ('Report (final).pdf', 'Report _final_.pdf'),
    ('a&b=c', 'a_b=c'),
    ('ok-name_1.pdf', 'ok-name_1.pdf'),
    ('', ''),
    (None, None),
    ('x' * 300, 'x' * 256),
])
def test_sanitize_s3_tag_value(value, expected):
    assert DocumentProcessor.sanitize_s3_tag_value(value) == expected


# ---------------------------------------------------------------------------
# POST /api/chats/<id>/upload request validation
# ---------------------------------------------------------------------------

@pytest.fixture
def owned_chat(aws, client):
    from backend.models.chat import save_chat
    save_chat({
        'chat_id': CHAT, 'user_id': 'alice@example.com', 'assistant_persona': 'aws_solutions',
        'customer_persona': 'startup', 'interaction_method': 'chat', 'timestamp': '2026-01-01T00:00:00',
        'stage': 'DISCOVERY', 'created_at': '2026-01-01T00:00:00', 'updated_at': '2026-01-01T00:00:00',
    })


@pytest.mark.usefixtures('owned_chat')
@pytest.mark.parametrize('data,error', [
    ({}, 'No file part in the request'),
    ({'file': (io.BytesIO(b'x'), '')}, 'No file selected'),
    ({'file': (io.BytesIO(b'x'), 'tool.exe')}, 'File type not allowed'),
])
def test_upload_route_rejects_invalid_requests(client, as_user, bucket, data, error):
    response = client.post(f'/api/chats/{CHAT}/upload', data=data, content_type='multipart/form-data',
                           headers=as_user('alice@example.com', ['sera_sales_person']))

    assert response.status_code == 400
    assert error in response.get_json()['error']
    assert stored_keys(bucket) == []
