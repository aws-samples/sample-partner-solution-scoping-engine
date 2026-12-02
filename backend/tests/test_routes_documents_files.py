"""Route tests for document_routes.py and file_routes.py (owner and supporting-SA paths)."""

from urllib.parse import parse_qs, urlparse

import boto3
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from backend.models import chat
from backend.models.support_relationship import add_support_member

ALICE = 'alice@example.com'
CAROL = 'carol@example.com'
SELLER = ['sera_sales_person']
SA = ['sera_solutions_architect']
REMOTE = {'REMOTE_ADDR': '10.0.1.25'}

DOCS = {
    'gen-1': {'document_type': 'sow_document', 's3_key': 'c1/sow/SOW.docx', 'version_id': 'v1',
              'tool_name': 'generate_sow_document', 'approved': False, 'file_size': '100'},
    'gen-2': {'document_type': 'diagram', 's3_key': 'c1/diagram.png', 'version_id': 'v2',
              'tool_name': 'generate_diagram', 'approved': True},
    'up-1': {'document_type': 'user_upload', 's3_key': 'c1/uploads/notes.pdf', 'version_id': 'v3',
             'tool_name': 'user_uploaded', 'approved': False},
    'no-key': {'document_type': 'diagram', 'tool_name': 'generate_diagram', 'approved': True},
}


@pytest.fixture
def cloudfront(tmp_path, test_config):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / 'cf.pem'
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    test_config.update(CLOUDFRONT_DOMAIN='https://docs.example.com', CLOUDFRONT_KEY_PAIR_ID='K2TEST',
                       CLOUDFRONT_PRIVATE_KEY_PATH=str(path))


@pytest.fixture
def alice_chat(aws, cloudfront):
    chat.save_chat({'chat_id': 'c1', 'user_id': ALICE, 'assistant_persona': 'aws_solutions_assistant',
                    'customer_persona': 'partner', 'interaction_method': 'chat', 'timestamp': 't1',
                    'stage': 'SOLUTION_PROPOSED', 'created_at': 't1', 'updated_at': 't1',
                    'review_status': 'requested', 'documents': DOCS})
    add_support_member(ALICE, CAROL)


@pytest.fixture
def call(client, as_user):
    def _call(method, path, user=ALICE, groups=SELLER, **kwargs):
        return client.open(path, method=method, headers=as_user(user, groups), environ_base=REMOTE, **kwargs)
    return _call


def signed(url):
    parsed = urlparse(url)
    return f'{parsed.scheme}://{parsed.netloc}{parsed.path}', parse_qs(parsed.query)


# ---------------------------------------------------------------------------
# document_routes
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures('alice_chat')
class TestDocuments:
    def test_list(self, call):
        listed = call('GET', '/api/chats/c1/documents').get_json()
        assert listed['success'] is True and listed['documents'] == DOCS

    def test_approved_document_download_url(self, call):
        body = call('GET', '/api/chats/c1/documents/gen-2/download').get_json()

        assert body['success'] is True and body['document_type'] == 'diagram'
        base, query = signed(body['download_url'])
        assert base == 'https://docs.example.com/c1/diagram.png'
        assert query['versionId'] == ['v2'] and query['Key-Pair-Id'] == ['K2TEST']

    def test_unapproved_generated_document_is_not_downloadable_by_the_seller(self, call):
        response = call('GET', '/api/chats/c1/documents/gen-1/download')
        assert response.status_code == 403
        assert response.get_json()['error'] == 'Document not approved for download'

    def test_own_uploads_are_always_downloadable(self, call):
        assert call('GET', '/api/chats/c1/documents/up-1/download').get_json()['success'] is True

    def test_supporting_sa_can_download_unapproved_documents(self, call):
        assert call('GET', '/api/chats/c1/documents/gen-1/download', user=CAROL, groups=SA).get_json()['success'] is True

    def test_document_without_a_location(self, call):
        response = call('GET', '/api/chats/c1/documents/no-key/download')
        assert response.status_code == 400
        assert response.get_json()['error'] == 'Document URL not available'

    def test_supporting_sa_can_approve_during_a_review(self, call):
        response = call('POST', '/api/chats/c1/documents/gen-1/approve', user=CAROL, groups=SA, json={})

        assert response.get_json() == {'success': True, 'message': 'Document approved'}
        approved = chat.get_chat_document('c1', 'gen-1')
        assert approved['approved'] is True and approved['approved_by'] == CAROL

    def test_approving_an_unknown_document(self, call):
        assert call('POST', '/api/chats/c1/documents/nope/approve', user=CAROL, groups=SA, json={}).status_code == 400


# ---------------------------------------------------------------------------
# file_routes: signed URLs
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures('alice_chat')
class TestSignedURLs:
    @pytest.mark.parametrize('kind,key', [
        ('diagram', 'c1/file.bin'),
        ('sow', 'c1/file.bin'),
        ('pricing', 'c1/pricing/file.bin'),
        ('cloudformation', 'c1/cloudformation/file.bin'),
        ('wafr', 'c1/wafr/file.bin'),
    ])
    def test_typed_cloudfront_routes(self, call, kind, key):
        body = call('GET', f'/api/chats/c1/documents/{kind}/cf_signedurl/file.bin').get_json()
        base, query = signed(body['url'])
        assert base == f'https://docs.example.com/{key}' and 'Signature' in query

    def test_uploads_route_signs_the_uploads_folder(self, call):
        body = call('GET', '/api/chats/c1/documents/uploads/cf_signedurl/notes.pdf').get_json()
        assert signed(body['url'])[0] == 'https://docs.example.com/c1/uploads/notes.pdf'

    def test_path_route_with_version_and_no_cache(self, call):
        response = call('GET', '/api/chats/c1/documents/cf_signedurl/uploads/notes.pdf?version_id=v3')

        body = response.get_json()
        assert body['uri'] == 'c1/uploads/notes.pdf'
        base, query = signed(body['url'])
        assert base == 'https://docs.example.com/c1/uploads/notes.pdf' and query['versionId'] == ['v3']
        assert response.headers['Cache-Control'] == 'no-cache, no-store, must-revalidate'

    def test_path_route_accepts_keys_that_already_include_the_chat(self, call):
        assert call('GET', '/api/chats/c1/documents/cf_signedurl/c1/sow/SOW.docx').get_json()['uri'] == 'c1/sow/SOW.docx'

    def test_path_route_maps_sa_copy_keys_to_this_chat(self, call):
        copy_id = '0f8fad5b-d9cb-469f-a165-70867728950e'
        body = call('GET', f'/api/chats/c1/documents/cf_signedurl/{copy_id}/sow/SOW.docx').get_json()
        assert body['uri'] == 'c1/sow/SOW.docx'

    @pytest.mark.parametrize('query', ['version_id=../../etc', 'version_id=a%26b', 'version_id=' + 'x' * 129])
    def test_invalid_version_id(self, call, query):
        response = call('GET', f'/api/chats/c1/documents/cf_signedurl/uploads/notes.pdf?{query}')
        assert response.status_code == 400 and response.get_json()['error'] == 'Invalid version_id format'

    @pytest.mark.parametrize('path', [
        '/api/chats/c1/documents/cf_signedurl/uploads/..%2F..%2Fother/secret.pdf',
        '/api/chats/c1/documents/sow/cf_signedurl/..SOW.docx',
    ])
    def test_dot_dot_paths_are_rejected(self, call, path):
        assert call('GET', path).status_code == 400

    def test_s3_presigned_url(self, call, test_config):
        body = call('GET', '/api/chats/c1/documents/diagram/s3_signedurl/diagram.png').get_json()
        url = urlparse(body['url'])
        assert test_config['S3_UPLOAD_BUCKET'] in url.netloc + url.path
        assert url.path.endswith('/c1/diagram.png/')

    def test_missing_cloudfront_config_is_a_500(self, call, test_config):
        test_config['CLOUDFRONT_DOMAIN'] = ''
        assert call('GET', '/api/chats/c1/documents/sow/cf_signedurl/SOW.docx').status_code == 500


# ---------------------------------------------------------------------------
# file_routes: diagram code and classification config
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures('alice_chat')
class TestDiagramCode:
    def test_round_trip(self, call, test_config):
        assert call('GET', '/api/diagram-code/c1').status_code == 404

        assert call('PUT', '/api/diagram-code/c1', json={'code': 'with Diagram("x"):\n    pass'}).get_json() == {
            'message': 'Diagram code updated successfully'}

        assert call('GET', '/api/diagram-code/c1').get_json() == {'code': 'with Diagram("x"):\n    pass'}
        obj = boto3.client('s3').get_object(Bucket=test_config['S3_UPLOAD_BUCKET'], Key='c1/diagram_code.py')
        assert obj['ContentType'] == 'text/plain'

    def test_code_is_required(self, call):
        assert call('PUT', '/api/diagram-code/c1', json={'text': 'x'}).status_code == 400


class TestClassificationConfig:
    @pytest.fixture
    def config(self, app):
        app.config['FILE_CLASSIFICATION_CONFIG'] = {
            'allowed_extensions': ['pdf'],
            'rules': {'sow_document': {'label': 'SOW'}},
            'document_type_mapping': {'sow_document': 'sow_document'},
            'assistant_configs': {'default': {'show': False}, 'apn_funding_assistant': {'show': True}},
        }
        return app.config['FILE_CLASSIFICATION_CONFIG']

    def test_full_config(self, call, aws, config):
        assert call('GET', '/api/file-classification/config').get_json() == {'success': True, 'config': config}

    @pytest.mark.parametrize('persona,assistant_config', [
        ('apn_funding_assistant', {'show': True}),
        ('aws_solutions_assistant', {'show': False}),
    ])
    def test_per_persona_config(self, call, aws, config, persona, assistant_config):
        body = call('GET', f'/api/file-classification/config/{persona}').get_json()
        assert body['config'] == {'rules': config['rules'], 'assistant_config': assistant_config,
                                  'document_type_mapping': config['document_type_mapping']}

    def test_unknown_persona(self, call, aws, config):
        assert call('GET', '/api/file-classification/config/nope').status_code == 400

    def test_missing_config(self, call, aws, app):
        app.config['FILE_CLASSIFICATION_CONFIG'] = {}
        assert call('GET', '/api/file-classification/config').status_code == 404
        assert call('GET', '/api/file-classification/config/aws_solutions_assistant').status_code == 404
