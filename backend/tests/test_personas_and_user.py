"""Tests for backend/config/personas.py and backend/models/user.py."""

from datetime import datetime

import pytest

from backend.config.personas import PersonaManager
from backend.models.support_relationship import add_support_member
from backend.models.user import User

SELLER = 'sera_sales_person'
SALES_MANAGER = 'sera_sales_manager'
SA = 'sera_solutions_architect'
SA_MANAGER = 'sera_sa_manager'
CROSS_SA = 'sera_cross_customer_solutions_architect'


@pytest.fixture(scope='module')
def personas():
    return PersonaManager()


# ---------------------------------------------------------------------------
# PersonaManager
# ---------------------------------------------------------------------------

def test_every_assistant_persona_is_well_formed(personas):
    for persona_id, persona in personas.assistant_personas.items():
        assert persona.name and persona.short_description, persona_id
        assert persona.system_prompt.strip(), persona_id
        assert persona.active in ('YES', 'NO'), persona_id
        assert isinstance(persona.allowed_groups, list), persona_id


def test_every_customer_persona_is_well_formed(personas):
    assert personas.customer_personas
    for persona_id, persona in personas.customer_personas.items():
        assert persona.name and persona.short_description, persona_id
        assert persona.active in ('YES', 'NO'), persona_id


def test_restricted_persona_is_hidden_from_other_groups(personas):
    restricted = {pid for pid, p in personas.assistant_personas.items() if p.allowed_groups}
    for pid in restricted:
        allowed = personas.assistant_personas[pid].allowed_groups
        assert pid not in personas.get_accessible_assistant_personas(['not_a_member'])
        assert pid in personas.get_accessible_assistant_personas([allowed[0]])


def test_get_assistant_persona_respects_groups(personas):
    pid, persona = next((pid, p) for pid, p in personas.assistant_personas.items() if p.allowed_groups)
    assert personas.get_assistant_persona(pid, persona.allowed_groups[:1]) is persona
    assert personas.get_assistant_persona(pid, ['not_a_member']) is None


def test_unknown_persona_ids(personas):
    assert personas.get_assistant_persona('does-not-exist', [SELLER]) is None
    assert personas.get_customer_persona('does-not-exist') is None


def test_sellers_can_use_the_main_assistant(personas):
    assert 'aws_solutions_assistant' in personas.get_accessible_assistant_personas([SELLER])


# ---------------------------------------------------------------------------
# GET /api/personas
# ---------------------------------------------------------------------------

def test_personas_route_lists_only_active_and_allowed(client, as_user, personas):
    response = client.get('/api/personas', headers=as_user('alice@example.com', [SELLER]))

    assert response.status_code == 200
    body = response.get_json()
    listed = {item['value'] for item in body['assistants']}
    expected = {pid for pid, p in personas.get_accessible_assistant_personas([SELLER]).items() if p.active == 'YES'}
    assert listed == expected
    assert all(item['enabled'] for item in body['assistants'])

    customers = {item['value'] for item in body['customers']}
    assert customers == {pid for pid, p in personas.customer_personas.items() if p.active == 'YES'}


def test_personas_route_never_returns_system_prompts(client, as_user):
    response = client.get('/api/personas', headers=as_user('alice@example.com', [SELLER]))
    for item in response.get_json()['assistants']:
        assert set(item) == {'label', 'value', 'description', 'enabled'}


# ---------------------------------------------------------------------------
# User
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('groups,sales,sa,sa_manager,sow', [
    ([SELLER], True, False, False, False),
    ([SALES_MANAGER], True, False, False, False),
    ([SA], False, True, False, True),
    ([SA_MANAGER], False, True, True, True),
    ([CROSS_SA], False, True, False, False),
    ([], False, False, False, False),
    ([SELLER, SA], True, True, False, True),
])
def test_role_helpers(groups, sales, sa, sa_manager, sow):
    user = User('u', 'u@example.com', groups=groups)
    assert user.is_sales_person() is sales
    assert user.is_solutions_architect() is sa
    assert user.is_sa_manager() is sa_manager
    assert user.can_review_sow() is sow


def test_names():
    assert User('u', 'u@example.com', 'Ann', 'Lee').display_name == 'Ann Lee'
    assert User('u', 'u@example.com', 'Ann').full_name == 'Ann'
    assert User('u', 'u@example.com').display_name == 'u@example.com'


def test_dict_round_trip():
    user = User('u', 'u@example.com', 'Ann', 'Lee', groups=[SA], attributes={'k': 'v'})
    user.created_at = datetime(2026, 1, 2, 3, 4, 5)

    copy = User.from_dict(user.to_dict())

    assert copy.to_dict() == user.to_dict()


def test_from_dict_with_minimal_fields():
    user = User.from_dict({'user_id': 'u', 'email': 'u@example.com'})
    assert user.groups == [] and user.attributes == {} and user.first_name == ''


@pytest.mark.usefixtures('aws')
class TestSupportBasedAccess:
    def test_owner_can_access_own_chat(self):
        assert User('alice', 'a@example.com', groups=[SELLER]).can_access_chat('alice') is True

    def test_supporter_can_access_supported_sellers_chat(self):
        add_support_member('alice', 'carol', 'solution_architect')
        carol = User('carol', 'c@example.com', groups=[SA])
        assert carol.can_access_chat('alice') is True
        assert carol.has_supported_sellers() is True

    def test_unrelated_user_cannot(self):
        dave = User('dave', 'd@example.com', groups=[SA])
        assert dave.can_access_chat('alice') is False
        assert dave.has_supported_sellers() is False
