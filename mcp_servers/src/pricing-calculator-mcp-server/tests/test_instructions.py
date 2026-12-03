"""Tests for the pricing calculator instruction generator, with a scripted Bedrock."""

import io
import json

import pytest

from awslabs.pricing_calculator_mcp_server import calc_instructions, server
from awslabs.pricing_calculator_mcp_server.calc_instructions import (
    _is_critical_action,
    _replace_service_names_in_instructions,
    _validate_instructions_with_bedrock,
    generate_calculator_instructions,
    load_service_definitions_by_filenames,
    load_service_name_mapping,
)
from awslabs.pricing_calculator_mcp_server.config import AgentConfig

S3 = {'service': 'Amazon S3', 'storage_gb': 100}
ACTIONS = {'actions': [
    {'act': "In 'Find service' textbox, type 'Amazon Simple Storage Service (S3)'"},
    {'act': "Click the 'Configure' button under Amazon Simple Storage Service (S3)"},
    {'act': 'Set S3 Standard storage to 100'},
    {'act': "Click 'Save and Add Service'"},
]}


def model_reply(payload):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return {'body': io.BytesIO(json.dumps({'content': [{'text': text}]}).encode())}


class ScriptedBedrock:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def invoke_model(self, **kwargs):
        self.calls.append({'modelId': kwargs['modelId'], 'body': json.loads(kwargs['body'])})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture
def bedrock(monkeypatch):
    def install(*replies):
        client = ScriptedBedrock(*replies)
        monkeypatch.setattr(calc_instructions.boto3, 'client', lambda *args, **kwargs: client)
        return client
    return install


class TestInstructionGeneration:
    def test_instructions_are_generated_and_then_validated(self, bedrock):
        client = bedrock(model_reply('Here you go: ' + json.dumps(ACTIONS)), model_reply(ACTIONS))

        result = generate_calculator_instructions(json.dumps({'services': [S3]}))

        assert result['nova_act_instructions'] == ACTIONS
        assert len(client.calls) == 2
        prompt = client.calls[0]['body']['messages'][0]['content']
        assert '=== amazonS3Standard ===' in prompt and '"storage_gb": 100' in prompt
        assert client.calls[0]['body']['max_tokens'] == 8000
        assert 'VALIDATION TASKS' in client.calls[1]['body']['messages'][0]['content']

    def test_the_validated_version_is_the_one_returned(self, bedrock):
        fixed = {'actions': [dict(ACTIONS['actions'][0]), {'act': 'Set S3 Standard storage to 100 GB per month'}]}
        bedrock(model_reply(ACTIONS), model_reply(fixed))

        assert generate_calculator_instructions(json.dumps({'services': [S3]}))['nova_act_instructions'] == fixed

    def test_a_failed_validation_keeps_the_generated_instructions(self, bedrock):
        bedrock(model_reply(ACTIONS), RuntimeError('model down'))

        assert generate_calculator_instructions(json.dumps({'services': [S3]}))['nova_act_instructions'] == ACTIONS

    def test_a_validation_answer_without_json_keeps_the_generated_instructions(self, bedrock):
        bedrock(model_reply(ACTIONS), model_reply('Looks fine to me.'))

        assert generate_calculator_instructions(json.dumps({'services': [S3]}))['nova_act_instructions'] == ACTIONS

    @pytest.mark.parametrize('name,code', [('s3', 'amazonS3Standard'), ('Amazon EC2', 'eC2Next'), ('rds', 'amazonRDSMySQLDB'), ('Lambda', 'aWSLambda')])
    def test_common_service_names_pick_their_definition(self, bedrock, name, code):
        client = bedrock(model_reply(ACTIONS), model_reply(ACTIONS))

        generate_calculator_instructions(json.dumps({'services': [{'service': name}]}))

        assert f'=== {code} ===' in client.calls[0]['body']['messages'][0]['content']

    def test_exact_service_names_from_the_mapping_are_found(self, bedrock):
        client = bedrock(model_reply(ACTIONS), model_reply(ACTIONS))

        generate_calculator_instructions(json.dumps({'services': [{'service_name': 'AWS Lambda'}]}))

        assert '=== aWSLambda ===' in client.calls[0]['body']['messages'][0]['content']

    def test_several_services_are_described_together(self, bedrock):
        client = bedrock(model_reply(ACTIONS), model_reply(ACTIONS))

        generate_calculator_instructions(json.dumps({'services': [S3, {'service': 'Amazon EC2'}]}))

        prompt = client.calls[0]['body']['messages'][0]['content']
        assert '=== amazonS3Standard ===' in prompt and '=== eC2Next ===' in prompt

    def test_a_document_that_names_no_service_is_refused_before_calling_bedrock(self, bedrock):
        client = bedrock()

        with pytest.raises(ValueError, match='No AWS services identified'):
            generate_calculator_instructions('just some text about pricing')

        assert client.calls == []

    def test_an_answer_without_json_is_an_error(self, bedrock):
        bedrock(model_reply('I cannot help with that.'))

        with pytest.raises(ValueError, match='Failed to parse pricing document with Bedrock: No JSON found'):
            generate_calculator_instructions(json.dumps({'services': [S3]}))

    def test_a_bedrock_failure_is_an_error(self, bedrock):
        bedrock(RuntimeError('throttled'))

        with pytest.raises(ValueError, match='Failed to parse pricing document with Bedrock: throttled'):
            generate_calculator_instructions(json.dumps({'services': [S3]}))


class TestHelpers:
    @pytest.mark.parametrize('act,critical', [
        ('Click the Configure button', True), ('Go to the calculator', True), ('Scroll to REST APIs card', True),
        ('Set storage to 10', False), ('Wait a moment', True)])
    def test_which_actions_stop_the_run_when_they_fail(self, act, critical):
        assert _is_critical_action(act) is critical

    def test_official_names_become_the_names_the_calculator_shows(self):
        mapping = {'s3': {'official_name': 'Amazon S3', 'original_name': 'Amazon Simple Storage Service (S3)'}}
        instructions = {'actions': [{'act': "In 'Find service' textbox, type 'Amazon S3'"},
                                    {'act': "Click the 'Configure' button under Amazon S3"},
                                    {'act': 'Set Amazon S3 storage to 10'}]}

        result = _replace_service_names_in_instructions(instructions, mapping)

        assert [a['act'] for a in result['actions']] == [
            "In 'Find service' textbox, type 'Amazon Simple Storage Service (S3)'",
            "Click the 'Configure' button under Amazon Simple Storage Service (S3)",
            'Set Amazon S3 storage to 10']

    def test_instructions_without_actions_are_left_alone(self):
        assert _replace_service_names_in_instructions({}, {}) == {} and _replace_service_names_in_instructions({'x': 1}, {}) == {'x': 1}

    def test_a_validation_that_finds_nothing_to_change_returns_the_same_instructions(self, bedrock):
        client = bedrock(model_reply(ACTIONS))

        result = _validate_instructions_with_bedrock(ACTIONS, {'amazonS3Standard': {'serviceCode': 'x'}}, {}, client, AgentConfig())

        assert result == ACTIONS

    def test_definitions_are_loaded_by_file_name(self):
        loaded = load_service_definitions_by_filenames(None, ['amazonS3Standard', 'doesNotExist'])

        assert list(loaded) == ['amazonS3Standard']

    def test_loading_definitions_needs_at_least_one_file_name(self):
        with pytest.raises(ValueError, match='No service filenames provided'):
            load_service_definitions_by_filenames(None, [])

    def test_the_name_mapping_loads_and_a_missing_folder_gives_nothing(self, tmp_path):
        assert 'amazonS3Standard' in load_service_name_mapping() and load_service_name_mapping(str(tmp_path)) == {}

    def test_the_model_settings_come_from_the_environment(self, monkeypatch):
        monkeypatch.setenv('BEDROCK_MODEL_ID', 'my-model')
        monkeypatch.setenv('AWS_REGION', 'eu-west-1')
        monkeypatch.setenv('BEDROCK_MAX_TOKENS', '123')

        config = AgentConfig.from_env()

        assert (config.bedrock.model_id, config.bedrock.region, config.bedrock.max_tokens) == ('my-model', 'eu-west-1', 123)


class TestTool:
    def test_the_instructions_come_back_with_counts(self, bedrock):
        bedrock(model_reply(ACTIONS), model_reply(ACTIONS))

        result = json.loads(server.generate_pricing_calculator_instructions([S3]))

        assert result == {'instructions': ACTIONS, 'services_count': 1, 'actions_count': 4}

    def test_no_services_is_an_error(self):
        assert json.loads(server.generate_pricing_calculator_instructions([])) == {'error': 'No services provided'}

    def test_a_service_that_cannot_be_identified_is_an_error_message(self, bedrock):
        bedrock()

        result = json.loads(server.generate_pricing_calculator_instructions([{'note': 'no service name'}]))

        assert 'No AWS services identified' in result['error']

    def test_an_answer_without_actions_is_an_error(self, bedrock):
        bedrock(model_reply({'actions': []}), model_reply({'actions': []}))

        assert json.loads(server.generate_pricing_calculator_instructions([S3])) == {'error': 'Failed to generate Nova Act instructions'}

    def test_a_bedrock_failure_is_an_error_message(self, bedrock):
        bedrock(RuntimeError('throttled'))

        assert 'throttled' in json.loads(server.generate_pricing_calculator_instructions([S3]))['error']
