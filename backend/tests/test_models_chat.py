"""Tests for backend/models/chat.py against moto DynamoDB."""

import pytest

from backend.models import chat


@pytest.fixture
def chat_record():
    return {
        'chat_id': 'chat-123',
        'user_id': 'alice@example.com',
        'assistant_persona': 'aws_solutions',
        'customer_persona': 'startup',
        'interaction_method': 'chat',
        'timestamp': '2026-01-01T00:00:00',
        'stage': 'DISCOVERY',
        'created_at': '2026-01-01T00:00:00',
        'updated_at': '2026-01-01T00:00:00',
        'chat_name': 'Data lake for Acme',
    }


@pytest.mark.usefixtures('aws')
class TestSaveAndLookup:
    def test_round_trip_by_chat_id(self, chat_record):
        chat.save_chat(chat_record)

        found = chat.get_chat_by_chat_id('chat-123')

        assert found['chat_id'] == 'chat-123'
        assert found['user_id'] == 'alice@example.com'
        assert found['stage'] == 'DISCOVERY'

    def test_missing_chat_returns_none(self):
        assert chat.get_chat_by_chat_id('nope') is None

    def test_messages_with_text_and_numbers_are_stored(self, chat_record):
        chat_record['messages'] = [{'role': 'user', 'content': 'hi', 'tokens': 12}]
        chat.save_chat(chat_record)

        found = chat.get_chat_by_chat_id('chat-123')
        assert found['chat_id'] == 'chat-123'
