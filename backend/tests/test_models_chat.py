"""Tests for backend/models/chat.py against moto DynamoDB and S3."""

import json

import boto3
import pytest

from backend.models import chat
from conftest import CHATS_TABLE

USER = 'alice@example.com'


def record(chat_id='chat-123', user_id=USER, timestamp='2026-01-01T00:00:00', **extra):
    data = {
        'chat_id': chat_id,
        'user_id': user_id,
        'assistant_persona': 'aws_solutions',
        'customer_persona': 'startup',
        'interaction_method': 'chat',
        'timestamp': timestamp,
        'stage': 'DISCOVERY',
        'created_at': timestamp,
        'updated_at': timestamp,
        'chat_name': 'Data lake for Acme',
    }
    data.update(extra)
    return data


def raw_item(user_id=USER, timestamp='2026-01-01T00:00:00'):
    return boto3.client('dynamodb').get_item(
        TableName=CHATS_TABLE, Key={'user_id': {'S': user_id}, 'timestamp': {'S': timestamp}}).get('Item')


@pytest.fixture
def saved(aws):
    chat.save_chat(record())
    return record()


# ---------------------------------------------------------------------------
# save / get / list
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures('aws')
class TestSaveAndLookup:
    def test_round_trip_by_chat_id(self):
        chat.save_chat(record())

        found = chat.get_chat_by_chat_id('chat-123')

        assert found['chat_id'] == 'chat-123'
        assert found['user_id'] == USER
        assert found['stage'] == 'DISCOVERY'
        assert found['chat_name'] == 'Data lake for Acme'

    def test_round_trip_by_key(self):
        chat.save_chat(record())
        assert chat.get_chat(USER, '2026-01-01T00:00:00')['chat_id'] == 'chat-123'

    def test_missing_chat_returns_none(self):
        assert chat.get_chat_by_chat_id('nope') is None
        assert chat.get_chat(USER, 'nope') is None

    def test_messages_with_text_and_numbers_are_stored(self):
        chat.save_chat(record(messages=[{'role': 'user', 'content': 'hi', 'tokens': 12}]))

        message = raw_item()['chat_message_history']['L'][0]['M']
        assert message == {'role': {'S': 'user'}, 'content': {'S': 'hi'}, 'tokens': {'N': '12'}}

    def test_messages_already_in_dynamodb_format_are_kept(self):
        dynamo_message = {'M': {'role': {'S': 'assistant'}, 'content': {'S': 'hello'}}}
        chat.save_chat(record(messages=[dynamo_message]))
        assert raw_item()['chat_message_history']['L'] == [dynamo_message]

    def test_review_fields_are_stored(self):
        chat.save_chat(record(source_chat_id='orig', review_status='in_progress', sa_reviewer='carol'))
        found = chat.get_chat_by_chat_id('chat-123')
        assert (found['source_chat_id'], found['review_status'], found['sa_reviewer']) == ('orig', 'in_progress', 'carol')


@pytest.mark.usefixtures('aws')
class TestListChats:
    def test_only_the_users_chats_newest_update_first(self):
        chat.save_chat(record('a', timestamp='2026-01-01T00:00:01', updated_at='2026-01-03'))
        chat.save_chat(record('b', timestamp='2026-01-01T00:00:02', updated_at='2026-01-05'))
        chat.save_chat(record('c', timestamp='2026-01-01T00:00:03', updated_at='2026-01-04'))
        chat.save_chat(record('other', user_id='bob@example.com'))

        result = chat.list_chats_for_user(USER)

        assert [c['chat_id'] for c in result['chats']] == ['b', 'c', 'a']
        assert result['count'] == 3

    def test_skips_items_that_are_not_chats(self):
        chat.save_chat(record())
        boto3.client('dynamodb').put_item(TableName=CHATS_TABLE, Item={
            'user_id': {'S': USER}, 'timestamp': {'S': 'coach_config'}, 'config': {'S': '{}'}})

        assert [c['chat_id'] for c in chat.list_chats_for_user(USER)['chats']] == ['chat-123']

    def test_returns_pagination_key_when_more_exist(self):
        for i in range(3):
            chat.save_chat(record(f'c{i}', timestamp=f'2026-01-01T00:00:0{i}'))

        first = chat.list_chats_for_user(USER, limit=2)
        second = chat.list_chats_for_user(USER, limit=2, last_evaluated_key=first['last_evaluated_key'])

        assert first['count'] == 2 and 'last_evaluated_key' in first
        assert {c['chat_id'] for c in first['chats'] + second['chats']} == {'c0', 'c1', 'c2'}

    def test_limit_above_100_is_capped(self):
        chat.save_chat(record())
        assert chat.list_chats_for_user(USER, limit=10_000)['count'] == 1


# ---------------------------------------------------------------------------
# Messages, stage, name, feedback
# ---------------------------------------------------------------------------

def test_save_chat_message_appends_with_id_and_timestamp(saved):
    chat.save_chat_message(USER, 'chat-123', {'role': 'user', 'content': 'first'})
    result = chat.save_chat_message(USER, 'chat-123', {'role': 'assistant', 'content': 'second'})

    messages = [m['M'] for m in result['messages']]
    assert [m['content']['S'] for m in messages] == ['first', 'second']
    assert all(m['message_id']['S'] and m['message_timestamp']['S'] for m in messages)
    assert messages[0]['message_id'] != messages[1]['message_id']


def test_save_chat_message_keeps_given_id(saved):
    result = chat.save_chat_message(USER, 'chat-123', {'role': 'user', 'content': 'x', 'message_id': 'm-1'})
    assert result['messages'][0]['M']['message_id']['S'] == 'm-1'


def test_save_chat_message_json_encodes_structured_content(saved):
    content = [{'type': 'text', 'text': 'hello'}]
    result = chat.save_chat_message(USER, 'chat-123', {'role': 'assistant', 'content': content})
    assert json.loads(result['messages'][0]['M']['content']['S']) == content


def test_save_chat_message_stores_citations(saved):
    citations = [{'title': 'Doc', 'location': {'page': 3, 'url': 'https://x'}, 'sourceContent': ['a', {'text': 'b'}]}]
    result = chat.save_chat_message(USER, 'chat-123', {'role': 'assistant', 'content': 'x', 'citations': citations})

    stored = result['messages'][0]['M']['citations']['L'][0]['M']
    assert stored['title'] == {'S': 'Doc'}
    assert stored['location'] == {'M': {'page': {'N': '3'}, 'url': {'S': 'https://x'}}}
    assert stored['sourceContent'] == {'L': [{'S': 'a'}, {'M': {'text': {'S': 'b'}}}]}


def test_save_chat_message_to_unknown_chat_raises(saved):
    with pytest.raises(ValueError):
        chat.save_chat_message(USER, 'nope', {'role': 'user', 'content': 'x'})


def test_other_user_cannot_save_into_the_chat(saved):
    with pytest.raises(ValueError):
        chat.save_chat_message('bob@example.com', 'chat-123', {'role': 'user', 'content': 'x'})
    assert 'chat_message_history' not in raw_item() or raw_item()['chat_message_history']['L'] == []


def test_update_conversation_stage(saved):
    assert chat.update_conversation_stage(USER, 'chat-123', 'SOLUTION_PROPOSED')['stage'] == 'SOLUTION_PROPOSED'
    assert chat.get_chat_by_chat_id('chat-123')['stage'] == 'SOLUTION_PROPOSED'


def test_update_chat_name_sets_updated_at(saved):
    result = chat.update_chat_name(USER, 'chat-123', 'Renamed')
    assert result['chat_name'] == 'Renamed'
    assert result['updated_at'] > saved['updated_at']


def test_save_feedback(saved):
    result = chat.save_feedback(USER, 'chat-123', {'type': 'positive', 'provider': 'User', 'detail': 'great'})
    assert result['feedback'] == {'type': 'positive', 'provider': 'User', 'detail': 'great'}
    assert raw_item()['feedback']['M']['type'] == {'S': 'positive'}


def test_save_sa_feedback(saved):
    result = chat.save_sa_feedback(USER, 'chat-123', {'architect_name': 'Carol', 'type': 'positive', 'detail': 'ok'})
    assert result['sa_review']['architect_name'] == 'Carol'
    assert result['sa_review']['timestamp']


# ---------------------------------------------------------------------------
# Pricing instructions
# ---------------------------------------------------------------------------

def test_pricing_instructions_accumulate_per_message(saved):
    chat.store_pricing_instructions(USER, 'chat-123', 'm1', {'actions': [{'n': 1}]})
    chat.store_pricing_instructions(USER, 'chat-123', 'm1', {'actions': [{'n': 2}, {'n': 3}]})
    chat.store_pricing_instructions(USER, 'chat-123', 'm2', {'actions': [{'n': 9}]})

    assert chat.get_pricing_instructions(USER, 'chat-123', 'm1') == {'actions': [{'n': 1}, {'n': 2}, {'n': 3}]}
    assert chat.get_pricing_instructions(USER, 'chat-123', 'm2') == {'actions': [{'n': 9}]}


def test_pricing_instructions_empty_when_missing(saved):
    assert chat.get_pricing_instructions(USER, 'chat-123', 'unknown') == {'actions': []}
    assert chat.get_pricing_instructions(USER, 'no-chat', 'm1') == {'actions': []}


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------

def test_create_document_metadata_defaults():
    meta = chat.create_document_metadata('diagram', 's3://b/k', 'k', 'v1', '10', 'd.png', 'generate_diagram')
    assert meta['approved'] is False and meta['approved_by'] is None and meta['version_number'] == 1
    assert (meta['document_type'], meta['s3_key'], meta['tool_name']) == ('diagram', 'k', 'generate_diagram')


def test_document_lifecycle(saved):
    meta = chat.create_document_metadata('diagram', 's3://b/chat-123/d.png', 'chat-123/d.png', 'v1', '10')

    assert chat.update_chat_document('chat-123', 'doc-1', meta) is True
    assert chat.get_chat_document('chat-123', 'doc-1')['s3_key'] == 'chat-123/d.png'
    assert set(chat.get_chat_documents('chat-123')) == {'doc-1'}

    assert chat.approve_document('chat-123', 'doc-1', 'carol')
    approved = chat.get_chat_document('chat-123', 'doc-1')
    assert approved['approved'] is True and approved['approved_by'] == 'carol' and approved['approved_timestamp']


def test_document_lookups_when_missing(saved):
    assert chat.get_chat_document('chat-123', 'nope') is None
    assert chat.get_chat_documents('chat-123') == {}
    assert chat.approve_document('chat-123', 'nope', 'carol') is False
    assert chat.update_chat_document('no-chat', 'doc', {}) is False


def test_document_reference_format():
    assert chat.create_document_reference_for_message('doc-1', 'diagram') == '[document_ref:doc-1:diagram]'


# ---------------------------------------------------------------------------
# Review status and review queue
# ---------------------------------------------------------------------------

def test_update_review_status_in_progress_records_start(saved):
    result = chat.update_chat_review_status('chat-123', 'in_progress', sa_reviewer='carol', sa_copy_chat_id='copy-1')

    assert (result['review_status'], result['sa_reviewer'], result['sa_copy_chat_id']) == ('in_progress', 'carol', 'copy-1')
    assert result['sa_review_started']
    assert 'sa_review_completed' not in result


@pytest.mark.parametrize('status', ['ready_for_merge', 'complete_no_changes', 'merged', 'cancelled'])
def test_update_review_status_completed_records_end(saved, status):
    assert chat.update_chat_review_status('chat-123', status)['sa_review_completed']


def test_update_review_status_unknown_chat(aws):
    with pytest.raises(ValueError):
        chat.update_chat_review_status('nope', 'requested')


def test_review_queue_lists_requested_chats_across_users(aws):
    chat.save_chat(record('a', review_status='requested', updated_at='2026-01-02'))
    chat.save_chat(record('b', user_id='bob@example.com', review_status='requested', updated_at='2026-01-03'))
    chat.save_chat(record('c', timestamp='2026-01-01T00:00:09', review_status='in_progress'))
    chat.save_chat(record('d', timestamp='2026-01-01T00:00:10'))

    result = chat.get_all_chats_needing_sa_review()

    assert [c['chat_id'] for c in result['chats']] == ['b', 'a']
    assert chat.get_all_chats_needing_sa_review(limit=1)['count'] == 1


def test_update_chat_field(saved):
    chat.update_chat_field('chat-123', 'review_status', 'requested')
    assert raw_item()['review_status'] == {'S': 'requested'}


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------

def test_delete_chat_removes_item_and_only_its_s3_folder(saved, test_config):
    s3 = boto3.client('s3')
    bucket = test_config['S3_UPLOAD_BUCKET']
    for key in ('chat-123/uploads/a.pdf', 'chat-123/diagram.png', 'chat-1234/keep.pdf', 'other/keep.pdf'):
        s3.put_object(Bucket=bucket, Key=key, Body=b'x')

    assert chat.delete_chat_by_id(USER, 'chat-123') is True

    assert raw_item() is None
    remaining = sorted(o['Key'] for o in s3.list_objects_v2(Bucket=bucket)['Contents'])
    assert remaining == ['chat-1234/keep.pdf', 'other/keep.pdf']


def test_delete_chat_also_deletes_its_sa_copy(aws):
    chat.save_chat(record('orig'))
    chat.update_chat_review_status('orig', 'in_progress', sa_reviewer='carol', sa_copy_chat_id='copy-1')
    chat.save_chat(record('copy-1', user_id='carol', source_chat_id='orig'))

    chat.delete_chat_by_id(USER, 'orig')

    assert chat.get_chat_by_chat_id('orig') is None
    assert chat.get_chat_by_chat_id('copy-1') is None


def test_delete_unknown_chat_raises(saved):
    with pytest.raises(ValueError):
        chat.delete_chat_by_id('bob@example.com', 'chat-123')
    assert raw_item() is not None


# ---------------------------------------------------------------------------
# WAFR metadata
# ---------------------------------------------------------------------------

def test_store_wafr_metadata(saved):
    ok = chat.store_wafr_metadata_in_dynamodb('chat-123', {
        's3_key': 'chat-123/wafr.docx', 's3_url': 's3://b/chat-123/wafr.docx',
        'version_id': 'v1', 'file_size': 1234, 'generation_time': 2.5})

    assert ok is True
    item = raw_item()
    assert item['wafr_report_s3_key'] == {'S': 'chat-123/wafr.docx'}
    assert item['wafr_report_file_size'] == {'N': '1234'}
    assert item['wafr_generation_time'] == {'N': '2.5'}


def test_store_wafr_metadata_unknown_chat(aws):
    assert chat.store_wafr_metadata_in_dynamodb('nope', {}) is False
