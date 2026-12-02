"""Tests for the SA review workflow in backend/models/sa_review.py.

Flow: the seller requests a review, a supporting SA starts it (which creates
an SA-owned copy of the chat and its S3 files), the SA ends it with an
action, and the seller merges or dismisses the result.
"""

from unittest.mock import patch

import boto3
import pytest

from backend.models import chat, sa_review
from conftest import CHATS_TABLE

ALICE = 'alice@example.com'
CAROL = 'carol@example.com'
DAVE = 'dave@example.com'
ORIGINAL = 'orig-chat'


@pytest.fixture
def bucket(aws, test_config):
    name = test_config['S3_UPLOAD_BUCKET']
    boto3.client('s3').put_bucket_versioning(Bucket=name, VersioningConfiguration={'Status': 'Enabled'})
    return name


@pytest.fixture
def notifications():
    with patch('backend.services.notification_service.NotificationService.send_review_ready_notification') as ready:
        yield ready


@pytest.fixture
def original(app, bucket, notifications):
    """Alice's chat with one message, one diagram in S3, and a review requested."""
    s3 = boto3.client('s3')
    put = s3.put_object(Bucket=bucket, Key=f'{ORIGINAL}/diagram.png', Body=b'png-bytes')
    version = put['VersionId']

    with app.app_context():
        chat.save_chat({
            'chat_id': ORIGINAL, 'user_id': ALICE, 'assistant_persona': 'aws_solutions',
            'customer_persona': 'startup', 'interaction_method': 'chat',
            'timestamp': '2026-01-01T00:00:00', 'stage': 'SOLUTION_PROPOSED',
            'created_at': '2026-01-01T00:00:00', 'updated_at': '2026-01-01T00:00:00',
            'chat_name': 'Acme backup', 'review_status': 'requested',
            'messages': [{'M': {
                'message_id': {'S': 'm1'}, 'role': {'S': 'assistant'},
                'content': {'S': f'See s3://{bucket}/{ORIGINAL}/diagram.png?versionId={version}'},
                'message_timestamp': {'S': '2026-01-01T00:00:01'},
            }}],
            'documents': {'doc-1': {
                'document_type': 'diagram', 's3_key': f'{ORIGINAL}/diagram.png',
                's3_url': f's3://{bucket}/{ORIGINAL}/diagram.png', 'version_id': version,
            }},
        })
        yield {'version': version}


@pytest.fixture
def review(app, original):
    """Carol has started the review; returns the SA copy."""
    with app.app_context():
        return sa_review.copy_chat_for_sa_review(ORIGINAL, CAROL)


def messages(chat_id):
    return [m['M']['content']['S'] for m in chat.get_chat_by_chat_id(chat_id)['messages']]


# ---------------------------------------------------------------------------
# Starting a review
# ---------------------------------------------------------------------------

def test_copy_is_owned_by_the_sa_and_linked_to_the_original(review):
    copy = chat.get_chat_by_chat_id(review['chat_id'])

    assert copy['user_id'] == CAROL
    assert copy['source_chat_id'] == ORIGINAL
    assert copy['review_status'] == 'in_progress'
    assert copy['sa_reviewer'] == CAROL
    assert copy['chat_name'] == 'review: Acme backup'
    assert copy['stage'] == 'SOLUTION_PROPOSED'


def test_original_records_the_review(review):
    original = chat.get_chat_by_chat_id(ORIGINAL)
    assert original['review_status'] == 'in_progress'
    assert original['sa_reviewer'] == CAROL
    assert original['sa_copy_chat_id'] == review['chat_id']


def test_s3_files_are_copied_and_references_rewritten(review, bucket):
    copy_id = review['chat_id']
    copy = chat.get_chat_by_chat_id(copy_id)

    s3 = boto3.client('s3')
    assert s3.get_object(Bucket=bucket, Key=f'{copy_id}/diagram.png')['Body'].read() == b'png-bytes'

    document = copy['documents']['doc-1']
    assert document['s3_key'] == f'{copy_id}/diagram.png'
    assert document['s3_url'] == f's3://{bucket}/{copy_id}/diagram.png'
    assert document['version_id'] == s3.head_object(Bucket=bucket, Key=f'{copy_id}/diagram.png')['VersionId']

    copied_message = messages(copy_id)[0]
    assert f'{copy_id}/diagram.png?versionId={document["version_id"]}' in copied_message
    assert ORIGINAL not in copied_message


def test_original_files_are_untouched(review, bucket, original):
    s3 = boto3.client('s3')
    head = s3.head_object(Bucket=bucket, Key=f'{ORIGINAL}/diagram.png')
    assert head['VersionId'] == original['version']
    assert chat.get_chat_by_chat_id(ORIGINAL)['documents']['doc-1']['s3_key'] == f'{ORIGINAL}/diagram.png'


def test_both_chats_get_the_same_start_message(review):
    original_last = chat.get_chat_by_chat_id(ORIGINAL)['messages'][-1]['M']
    copy_last = chat.get_chat_by_chat_id(review['chat_id'])['messages'][-1]['M']

    assert 'review started by carol@example.com' in original_last['content']['S']
    assert original_last['message_id'] == copy_last['message_id']


def test_active_copy_is_found_for_the_reviewer_only(app, review):
    with app.app_context():
        assert sa_review.get_sa_copy_for_original(ORIGINAL, CAROL)['chat_id'] == review['chat_id']
        assert sa_review.get_sa_copy_for_original(ORIGINAL, DAVE) is None


def test_copying_an_unknown_chat_raises(app, bucket):
    with app.app_context(), pytest.raises(ValueError):
        sa_review.copy_chat_for_sa_review('nope', CAROL)


# ---------------------------------------------------------------------------
# Ending a review
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('action,copy_status,original_status', [
    (sa_review.mark_review_ready_for_user, 'ready_for_user', 'ready_for_merge'),
    (sa_review.complete_review_no_changes, 'complete_no_changes', 'complete_no_changes'),
    (sa_review.reject_sa_review, 'rejected', 'rejected'),
    (sa_review.reassign_sa_review, 'reassigned', 'requested'),
])
def test_actions_set_both_statuses(app, review, action, copy_status, original_status):
    with app.app_context():
        result = action(review['chat_id'], CAROL, 'looks good')

    assert result['status'] == copy_status
    assert chat.get_chat_by_chat_id(review['chat_id'])['review_status'] == copy_status
    assert chat.get_chat_by_chat_id(ORIGINAL)['review_status'] == original_status
    assert 'Comment: looks good' in messages(ORIGINAL)[-1]


def test_mark_ready_notifies_the_seller(app, review, notifications):
    with app.app_context():
        sa_review.mark_review_ready_for_user(review['chat_id'], CAROL)

    notifications.assert_called_once()
    assert notifications.call_args.kwargs['user_email'] == ALICE
    assert notifications.call_args.kwargs['sa_email'] == CAROL


def test_mark_ready_records_approved_documents(app, review):
    with app.app_context():
        sa_review.mark_review_ready_for_user(review['chat_id'], CAROL, document_ids=['doc-1'])

    copy = chat.get_chat_by_chat_id(review['chat_id'])
    assert copy['documents']['doc-1']['approved'] is True
    assert copy['documents']['doc-1']['approved_by'] == CAROL
    assert copy['approvals'][0]['document_ids'] == ['doc-1']
    assert 'Approved documents:\n\nArchitecture Diagram' in messages(ORIGINAL)[-1]


def test_complete_no_changes_approves_documents_in_the_original(app, review):
    with app.app_context():
        sa_review.complete_review_no_changes(review['chat_id'], CAROL, document_ids=['doc-1'])

    original = chat.get_chat_by_chat_id(ORIGINAL)
    assert original['documents']['doc-1']['approved'] is True
    assert original['approvals'][0]['document_ids'] == ['doc-1']


def test_reject_is_allowed_after_mark_ready(app, review):
    with app.app_context():
        sa_review.mark_review_ready_for_user(review['chat_id'], CAROL)
        sa_review.reject_sa_review(review['chat_id'], CAROL)
    assert chat.get_chat_by_chat_id(ORIGINAL)['review_status'] == 'rejected'


@pytest.mark.parametrize('second', [sa_review.mark_review_ready_for_user, sa_review.complete_review_no_changes,
                                    sa_review.reassign_sa_review])
def test_actions_need_an_in_progress_review(app, review, second):
    with app.app_context():
        sa_review.reject_sa_review(review['chat_id'], CAROL)
        with pytest.raises(ValueError, match='cannot be'):
            second(review['chat_id'], CAROL)


def test_actions_on_a_chat_that_is_not_a_copy_raise(app, original):
    with app.app_context(), pytest.raises(ValueError):
        sa_review.mark_review_ready_for_user(ORIGINAL, ALICE)


# ---------------------------------------------------------------------------
# Notifications, merge and dismiss
# ---------------------------------------------------------------------------

def test_notification_status(app, review):
    with app.app_context():
        assert sa_review.get_user_notification_status(ALICE, ORIGINAL) == {'status': 'no_notification'}

        sa_review.mark_review_ready_for_user(review['chat_id'], CAROL)
        status = sa_review.get_user_notification_status(ALICE, ORIGINAL)

        assert status['notification_type'] == 'changes_ready'
        assert status['sa_reviewer'] == CAROL
        assert status['sa_copy_chat_id'] == review['chat_id']
        assert sa_review.get_user_notification_status(DAVE, ORIGINAL) == {'status': 'not_owner'}
        assert sa_review.get_user_notification_status(CAROL, review['chat_id']) == {'status': 'not_owner'}
        assert sa_review.get_user_notification_status(ALICE, 'nope') == {'status': 'chat_not_found'}


def test_notification_for_approved_as_is(app, review):
    with app.app_context():
        sa_review.complete_review_no_changes(review['chat_id'], CAROL)
        assert sa_review.get_user_notification_status(ALICE, ORIGINAL)['notification_type'] == 'approved_as_is'


def test_merge_brings_back_new_messages_and_documents(app, review, bucket):
    copy_id = review['chat_id']
    s3 = boto3.client('s3')
    put = s3.put_object(Bucket=bucket, Key=f'{copy_id}/sow.docx', Body=b'sow')
    with app.app_context():
        chat.save_chat_message(CAROL, copy_id, {'role': 'assistant', 'content': f'Updated SOW at {copy_id}/sow.docx'})
        chat.update_chat_document(copy_id, 'doc-2', {'document_type': 'sow_document', 's3_key': f'{copy_id}/sow.docx',
                                                     'version_id': put['VersionId']})
        sa_review.mark_review_ready_for_user(copy_id, CAROL)

        result = sa_review.merge_sa_changes_to_original(ORIGINAL, ALICE)

    assert result['status'] == 'merged'
    assert result['documents_merged'] == 1
    assert s3.get_object(Bucket=bucket, Key=f'{ORIGINAL}/sow.docx')['Body'].read() == b'sow'
    original = chat.get_chat_by_chat_id(ORIGINAL)
    assert original['documents']['doc-2']['s3_key'] == f'{ORIGINAL}/sow.docx'
    assert any(f'Updated SOW at {ORIGINAL}/sow.docx' in m for m in messages(ORIGINAL))
    assert original['review_status'] == 'merged'
    assert chat.get_chat_by_chat_id(copy_id)['review_status'] == 'merged'


def test_merge_requires_ready_for_merge(app, review):
    with app.app_context(), pytest.raises(ValueError, match='not ready for merge'):
        sa_review.merge_sa_changes_to_original(ORIGINAL, ALICE)


def test_merge_requires_the_owner(app, review):
    with app.app_context():
        sa_review.mark_review_ready_for_user(review['chat_id'], CAROL)
        with pytest.raises(ValueError, match='does not own'):
            sa_review.merge_sa_changes_to_original(ORIGINAL, DAVE)
    assert chat.get_chat_by_chat_id(ORIGINAL)['review_status'] == 'ready_for_merge'


def test_dismiss_ready_for_merge(app, review):
    with app.app_context():
        sa_review.mark_review_ready_for_user(review['chat_id'], CAROL)
        sa_review.dismiss_sa_notification(ORIGINAL, ALICE)

    assert chat.get_chat_by_chat_id(ORIGINAL)['review_status'] == 'dismissed'
    assert chat.get_chat_by_chat_id(review['chat_id'])['review_status'] == 'dismissed'


def test_dismiss_requires_a_notification_and_the_owner(app, review):
    with app.app_context():
        with pytest.raises(ValueError, match='No SA notification'):
            sa_review.dismiss_sa_notification(ORIGINAL, ALICE)
        sa_review.mark_review_ready_for_user(review['chat_id'], CAROL)
        with pytest.raises(ValueError, match='does not own'):
            sa_review.dismiss_sa_notification(ORIGINAL, DAVE)


def test_reviewer_can_dismiss_their_copy(app, review):
    with app.app_context():
        sa_review.dismiss_sa_notification(review['chat_id'], CAROL)
        with pytest.raises(ValueError, match='does not own'):
            sa_review.dismiss_sa_notification(review['chat_id'], DAVE)
    assert chat.get_chat_by_chat_id(review['chat_id'])['review_status'] == 'dismissed'


def test_chat_table_holds_exactly_two_chats_after_a_review(review):
    items = boto3.client('dynamodb').scan(TableName=CHATS_TABLE)['Items']
    assert sorted(i['chat_id']['S'] for i in items) == sorted([ORIGINAL, review['chat_id']])
