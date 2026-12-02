"""Tests for support relationships and chat variables."""

import boto3
import pytest

from backend.models import chat, support_relationship as support
from backend.models.chat_variables import get_chat_variables, update_chat_variables
from conftest import CHATS_TABLE

pytestmark = pytest.mark.usefixtures('aws')

ALICE, BOB, CAROL, DAVE = 'alice', 'bob', 'carol', 'dave'


# ---------------------------------------------------------------------------
# Support relationships
# ---------------------------------------------------------------------------

def test_support_team_lists_members_with_roles():
    support.add_support_member(ALICE, CAROL, 'solution_architect')
    support.add_support_member(ALICE, DAVE, 'sa_manager')
    support.add_support_member(BOB, CAROL)

    team = sorted(support.get_support_team(ALICE), key=lambda m: m['support_member_id'])

    assert team == [{'support_member_id': CAROL, 'support_member_role': 'solution_architect'},
                    {'support_member_id': DAVE, 'support_member_role': 'sa_manager'}]


def test_supported_sellers():
    support.add_support_member(ALICE, CAROL)
    support.add_support_member(BOB, CAROL)
    support.add_support_member(BOB, DAVE)

    assert sorted(support.get_supported_sellers(CAROL)) == [ALICE, BOB]
    assert support.get_supported_sellers('nobody') == []


def test_user_supports_seller_is_directional():
    support.add_support_member(ALICE, CAROL)
    assert support.user_supports_seller(CAROL, ALICE) is True
    assert support.user_supports_seller(ALICE, CAROL) is False
    assert support.user_supports_seller(DAVE, ALICE) is False


def test_remove_support_member():
    support.add_support_member(ALICE, CAROL)
    support.add_support_member(ALICE, DAVE)

    support.remove_support_member(ALICE, CAROL)

    assert support.user_supports_seller(CAROL, ALICE) is False
    assert support.user_supports_seller(DAVE, ALICE) is True


def test_adding_the_same_member_twice_keeps_one_row_with_latest_role():
    support.add_support_member(ALICE, CAROL, 'solution_architect')
    support.add_support_member(ALICE, CAROL, 'sa_manager')
    assert support.get_support_team(ALICE) == [{'support_member_id': CAROL, 'support_member_role': 'sa_manager'}]


def test_low_level_add_and_remove_relationship():
    assert support.add_support_relationship(ALICE, CAROL) is True
    assert support.get_support_team(ALICE) == [{'support_member_id': CAROL, 'support_member_role': 'solution_architect'}]
    assert support.remove_support_relationship(ALICE, CAROL) is True
    assert support.get_support_team(ALICE) == []


def test_support_routes(client, as_user):
    headers = as_user('alice@example.com', ['sera_sales_person'])

    assert client.post('/api/support/add', json={'support_member_id': 'carol@example.com',
                                                 'support_member_role': 'proserve'}, headers=headers).status_code == 200
    team = client.get('/api/support/team', headers=headers).get_json()['support_team']
    assert team == [{'support_member_id': 'carol@example.com', 'support_member_role': 'proserve'}]

    assert client.post('/api/support/remove', json={'support_member_id': 'carol@example.com'},
                       headers=headers).status_code == 200
    assert client.get('/api/support/team', headers=headers).get_json()['support_team'] == []


def test_support_remove_requires_member_id(client, as_user):
    response = client.post('/api/support/remove', json={}, headers=as_user('alice@example.com', ['sera_sales_person']))
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# Chat variables
# ---------------------------------------------------------------------------

@pytest.fixture
def alice_chat(aws, app):
    # chat_variables reads the table name from the Flask app config.
    with app.app_context():
        chat.save_chat({'chat_id': 'c1', 'user_id': ALICE, 'assistant_persona': 'a', 'customer_persona': 'c',
                        'interaction_method': 'chat', 'timestamp': 't1', 'stage': 'INITIAL',
                        'created_at': 't1', 'updated_at': 't1'})
        yield


def raw_variables():
    item = boto3.client('dynamodb').get_item(
        TableName=CHATS_TABLE, Key={'user_id': {'S': ALICE}, 'timestamp': {'S': 't1'}})['Item']
    return item.get('chat_variables', {}).get('M', {})


@pytest.mark.usefixtures('alice_chat')
class TestChatVariables:
    def test_round_trip(self):
        update_chat_variables(ALICE, 'c1', {'initial-question': 'Back up 60TB', 'customer-name': 'Acme'})

        assert get_chat_variables(ALICE, 'c1') == {
            'stage': 'INITIAL', 'initial-question': 'Back up 60TB', 'customer-name': 'Acme'}

    def test_stage_is_stored_on_the_chat_not_in_the_map(self):
        update_chat_variables(ALICE, 'c1', {'stage': 'SOLUTION_PROPOSED'})

        assert chat.get_chat_by_chat_id('c1')['stage'] == 'SOLUTION_PROPOSED'
        assert raw_variables() == {}

    def test_updates_merge_into_existing_variables(self):
        update_chat_variables(ALICE, 'c1', {'a': '1', 'b': '2'})
        update_chat_variables(ALICE, 'c1', {'b': '3', 'c': '4'})

        assert get_chat_variables(ALICE, 'c1') == {'stage': 'INITIAL', 'a': '1', 'b': '3', 'c': '4'}

    def test_values_are_stored_as_strings(self):
        update_chat_variables(ALICE, 'c1', {'servers': 17, 'urgent': True})
        assert raw_variables() == {'servers': {'S': '17'}, 'urgent': {'S': 'True'}}

    def test_hyphenated_names_are_stored_with_underscores(self):
        update_chat_variables(ALICE, 'c1', {'deep-dive-questions': 'q'})
        assert list(raw_variables()) == ['deep_dive_questions']

    def test_unknown_chat(self):
        assert get_chat_variables(ALICE, 'nope') == {}
        with pytest.raises(ValueError):
            update_chat_variables(ALICE, 'nope', {'a': '1'})

    def test_other_user_cannot_read_or_write(self):
        update_chat_variables(ALICE, 'c1', {'secret': 'x'})
        assert get_chat_variables(BOB, 'c1') == {}
        with pytest.raises(ValueError):
            update_chat_variables(BOB, 'c1', {'secret': 'changed'})
        assert get_chat_variables(ALICE, 'c1')['secret'] == 'x'
