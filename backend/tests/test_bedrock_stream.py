"""Tests for BedrockService.send_message_stream and the streaming conversation loop.

Bedrock and MCP are scripted fakes (bedrock_fakes.py); DynamoDB and S3 are moto.
"""

from unittest.mock import MagicMock, patch

import pytest

from backend.config.personas import AssistantPersona
from backend.models import chat
from backend.services.bedrock_service import BedrockService
from bedrock_fakes import (
    ToolText, chunks_of, client_error, fake_client, fake_mcp, sent_messages, text_of, text_turn, tool_turn,
)

USER = 'alice@example.com'
CHAT = 'c1'
HELLO = [{'role': 'user', 'content': 'hello'}]


@pytest.fixture(autouse=True)
def no_sleep():
    with patch('backend.services.bedrock_service.time.sleep') as sleep:
        yield sleep


@pytest.fixture
def saved_chat(aws):
    chat.save_chat({'chat_id': CHAT, 'user_id': USER, 'assistant_persona': 'a', 'customer_persona': 'c',
                    'interaction_method': 'chat', 'timestamp': 't1', 'stage': 'INITIAL',
                    'created_at': 't1', 'updated_at': 't1'})


def run(client, mcp=None, messages=HELLO, **kwargs):
    service = BedrockService(client, 'test-model', mcp or fake_mcp())
    service.token_usage_logger = MagicMock()
    chunks = list(service.send_message_stream(messages, CHAT, user_id=USER, **kwargs))
    return service, chunks


def request(client, call=0):
    return client.converse_stream.call_args_list[call].kwargs


# ---------------------------------------------------------------------------
# Request building
# ---------------------------------------------------------------------------

class TestRequest:
    def test_messages_are_converted_to_content_blocks(self, test_config):
        client = fake_client(text_turn('ok'))
        file_block = {'document': {'name': 'a', 'format': 'pdf', 'source': {'bytes': b'%PDF'}}}
        run(client, messages=[
            {'role': 'user', 'content': 'plain text'},
            {'role': 'assistant', 'content': [{'text': 'blocks'}]},
            {'role': 'user', 'content': [{'text': 'with file'}, file_block]},
            {'role': 'assistant', 'content': 42},
        ])

        assert request(client)['messages'] == [
            {'role': 'user', 'content': [{'text': 'plain text'}]},
            {'role': 'assistant', 'content': [{'text': 'blocks'}]},
            {'role': 'user', 'content': [{'text': 'with file'}, file_block]},
            {'role': 'assistant', 'content': [{'text': '42'}]},
        ]

    def test_model_inference_config_and_no_system_by_default(self, test_config):
        client = fake_client(text_turn('ok'))
        run(client)
        params = request(client)
        assert params['modelId'] == 'test-model'
        assert params['inferenceConfig'] == {'maxTokens': 6000, 'temperature': 0.3}
        assert 'system' not in params and 'toolConfig' not in params and 'guardrailConfig' not in params

    def test_system_prompt_gets_tool_and_formatting_rules(self, test_config):
        client = fake_client(text_turn('ok'))
        run(client, system_prompt='You are Sera.')
        system = request(client)['system'][0]['text']
        assert system.startswith('You are Sera.')
        assert 'Only call one tool at a time' in system
        assert 'every ** must have a matching **' in system

    def test_tools_and_guardrails(self, test_config):
        client = fake_client(text_turn('ok'))
        tools = [{'toolSpec': {'name': 'generate_diagram'}}]
        run(client, tools=tools, guardrail_id='gr-1', guardrail_version='3')
        params = request(client)
        assert params['toolConfig'] == {'tools': tools}
        assert params['guardrailConfig'] == {'guardrailIdentifier': 'gr-1', 'guardrailVersion': '3'}

    def test_native_prompt_variables_skip_empty_values(self, test_config):
        client = fake_client(text_turn('ok'))
        run(client, system_prompt='Hi {{name}}', prompt_variables={'name': 'Alice', 'empty': '', 'count': 3})
        params = request(client)
        assert params['promptVariables'] == {'name': {'text': 'Alice'}, 'count': {'text': '3'}}
        assert '{{name}}' in params['system'][0]['text']

    def test_manual_substitution_for_configured_personas(self, test_config):
        client = fake_client(text_turn('ok'))
        persona = AssistantPersona('P', '', '', '', '', '', 'YES', use_manual_template_substitution=True)
        run(client, system_prompt='Hi {{name}}, {{missing}}', prompt_variables={'name': 'Alice', 'missing': ''},
            assistant_persona=persona)
        params = request(client)
        assert params['system'][0]['text'].startswith('Hi Alice, {{missing}}')
        assert 'promptVariables' not in params

    def test_long_conversations_are_truncated_before_sending(self, test_config):
        client = fake_client(text_turn('ok'))
        history = [{'role': 'user' if i % 2 == 0 else 'assistant', 'content': 'x' * 200_000} for i in range(6)]
        history.append({'role': 'user', 'content': 'latest question'})

        run(client, messages=history)

        sent = request(client)['messages']
        assert sent[-1] == {'role': 'user', 'content': [{'text': 'latest question'}]}
        assert len(sent) < len(history)


# ---------------------------------------------------------------------------
# Text responses, metadata and errors
# ---------------------------------------------------------------------------

class TestTextResponses:
    def test_streams_text_and_stops(self, test_config):
        _, chunks = run(fake_client(text_turn('Hello ', 'Alice')))

        assert chunks[0] == {'type': 'start', 'role': 'assistant'}
        assert text_of(chunks) == 'Hello Alice'
        assert chunks_of(chunks, 'stop') == [{'type': 'stop', 'stop_reason': 'end_turn', 'content': 'Hello Alice'}]

    def test_token_usage_is_logged(self, test_config):
        service, _ = run(fake_client(text_turn('hi', input_tokens=321, output_tokens=12)))
        service.token_usage_logger.log_usage.assert_called_once_with(
            user_id=USER, chat_id=CHAT, input_tokens=321, output_tokens=12, model_id='test-model')

    def test_no_token_logging_without_a_user(self, test_config):
        service = BedrockService(fake_client(text_turn('hi')), 'm', fake_mcp())
        service.token_usage_logger = MagicMock()
        list(service.send_message_stream(HELLO, CHAT))
        service.token_usage_logger.log_usage.assert_not_called()

    def test_throttling_is_retried_after_the_configured_delay(self, test_config, no_sleep):
        test_config['BEDROCK_RETRY_CONFIG'] = {'max_retries': 3, 'throttle_delay_seconds': 7}
        client = fake_client(client_error('ThrottlingException'), client_error('ThrottlingException'), text_turn('finally'))

        _, chunks = run(client)

        assert client.converse_stream.call_count == 3
        assert [c.args[0] for c in no_sleep.call_args_list] == [7, 7]
        assert len(chunks_of(chunks, 'info')) == 2
        assert text_of(chunks) == 'finally'

    def test_throttling_gives_up_after_max_retries(self, test_config):
        test_config['BEDROCK_RETRY_CONFIG'] = {'max_retries': 2, 'throttle_delay_seconds': 1}
        client = fake_client(*[client_error('ThrottlingException', 'slow down')] * 3)

        _, chunks = run(client)

        assert client.converse_stream.call_count == 3
        assert chunks[-1] == {'type': 'error', 'content': 'Bedrock API throttling error: Maximum retries exceeded. slow down'}

    def test_other_api_errors_stop_immediately(self, test_config):
        client = fake_client(client_error('ValidationException', 'Input is too long'))
        _, chunks = run(client)
        assert client.converse_stream.call_count == 1
        assert chunks == [{'type': 'error', 'content': 'Bedrock API error: Input is too long'}]

    def test_unexpected_errors_are_reported(self, test_config):
        _, chunks = run(fake_client(RuntimeError('network down')))
        assert chunks == [{'type': 'error', 'content': 'An error occurred while calling Bedrock API: network down'}]


# ---------------------------------------------------------------------------
# Tool use
# ---------------------------------------------------------------------------

class TestToolUse:
    def test_tool_is_called_and_its_result_sent_back(self, test_config):
        client = fake_client(
            tool_turn('get_pricing_from_web', {'service': 's3'}, tool_id='tu-1', text='Let me check.',
                      input_fragments=['{"serv', 'ice": "s3"}']),
            text_turn('S3 costs $0.023/GB.'))
        mcp = fake_mcp({'price': 0.023})

        _, chunks = run(client, mcp)

        mcp.execute_tool.assert_awaited_once_with('get_pricing_from_web', {'service': 's3'}, chat_id=CHAT)
        second = sent_messages(client, 1)
        assert second[-2] == {'role': 'assistant', 'content': [
            {'text': 'Let me check.'},
            {'toolUse': {'toolUseId': 'tu-1', 'name': 'get_pricing_from_web', 'input': {'service': 's3'}}}]}
        assert second[-1] == {'role': 'user', 'content': [{'toolResult': {
            'toolUseId': 'tu-1', 'content': [{'text': '{"price": 0.023}'}], 'status': 'success'}}]}
        assert {'type': 'info', 'content': 'Using tool get_pricing_from_web...\n\n'} in chunks
        assert text_of(chunks) == 'Let me check.S3 costs $0.023/GB.'

    def test_empty_tool_input_becomes_an_empty_object(self, test_config):
        client = fake_client(tool_turn('list_icons', input_fragments=[]), text_turn('done'))
        mcp = fake_mcp('icons')
        run(client, mcp)
        mcp.execute_tool.assert_awaited_once_with('list_icons', {}, chat_id=CHAT)

    def test_stringified_architecture_data_is_parsed(self, test_config):
        client = fake_client(tool_turn('assess_pillar_compliance', {'pillar': 'security',
                                                                     'architecture_data': '{"services": ["s3"]}'}),
                             text_turn('done'))
        mcp = fake_mcp({'score': 1})
        run(client, mcp)
        assert mcp.execute_tool.await_args.args[1]['architecture_data'] == {'services': ['s3']}

    def test_chained_tool_calls(self, test_config):
        client = fake_client(tool_turn('list_icons', tool_id='a'), tool_turn('get_diagram_examples', tool_id='b'),
                             text_turn('All set'))
        mcp = fake_mcp('icons', 'examples')

        _, chunks = run(client, mcp)

        assert [c.args[0] for c in mcp.execute_tool.await_args_list] == ['list_icons', 'get_diagram_examples']
        third = sent_messages(client, 2)
        assert [m['content'][0]['toolResult']['toolUseId'] for m in third if 'toolResult' in m['content'][0]] == ['a', 'b']
        assert text_of(chunks) == 'All set'

    def test_embedded_error_is_sent_to_the_model_as_an_error_result(self, test_config):
        client = fake_client(tool_turn('get_pricing_from_web'), text_turn('Sorry, pricing is unavailable.'))
        run(client, fake_mcp({'status': 'error', 'error': {'message': 'Pricing API down'}}))

        result = sent_messages(client, 1)[-1]['content'][0]['toolResult']
        assert result['toolUseId'] == 'tool-1'
        assert result['status'] == 'error'
        assert result['content'] == [{'text': 'Pricing API down'}]

    def test_failed_tool_stops_with_a_friendly_message(self, test_config):
        client = fake_client(tool_turn('analyze_architecture_documents'), text_turn('never sent'))
        mcp = fake_mcp({'status': 'error', 'content': [ToolText('connection refused')]})

        _, chunks = run(client, mcp)

        assert client.converse_stream.call_count == 1
        assert 'I encountered an issue while trying to execute the analyze_architecture_documents tool.' in text_of(chunks)
        assert chunks[-1] == {'type': 'stop', 'stop_reason': 'tool_execution_failed'}

    def test_without_an_mcp_manager(self, test_config):
        service = BedrockService(fake_client(tool_turn('list_icons')), 'm', None)
        service.token_usage_logger = None
        chunks = list(service.send_message_stream(HELLO, CHAT, user_id=USER))
        assert chunks_of(chunks, 'error') == [{'type': 'error', 'content': 'MCP manager not available'}]

    def test_tool_cycles_stop_at_50(self, test_config):
        history = []
        for i in range(50):
            history.append({'role': 'assistant', 'content': [{'toolUse': {'toolUseId': f'h{i}', 'name': 'x', 'input': {}}}]})
            history.append({'role': 'user', 'content': [{'toolResult': {'toolUseId': f'h{i}', 'content': [{'text': 'r'}]}}]})
        client = fake_client(tool_turn('list_icons'))

        _, chunks = run(client, fake_mcp('icons'), messages=history)

        assert client.converse_stream.call_count == 1
        assert chunks[-1] == {'type': 'info', 'content': 'Tool execution completed. Conversation depth limit reached.'}

    def test_tool_cut_off_by_max_tokens_is_retried_with_a_higher_limit(self, test_config):
        client = fake_client(tool_turn('generate_sow_document', input_fragments=['{"cust'], stop='max_tokens'),
                             text_turn('Here is your SOW plan'))

        _, chunks = run(client)

        assert client.converse_stream.call_count == 2
        assert request(client, 1)['inferenceConfig']['maxTokens'] > 6000
        assert text_of(chunks) == 'Here is your SOW plan'

    def test_max_tokens_retries_are_limited(self, test_config):
        cut_off = tool_turn('generate_sow_document', input_fragments=['{"x'], stop='max_tokens')
        client = fake_client(cut_off, cut_off, cut_off, cut_off, text_turn('unused'))

        _, chunks = run(client)

        assert client.converse_stream.call_count == 4
        assert chunks[-1]['type'] == 'error'
        assert "'generate_sow_document' was interrupted by response length limits after 3 retries" in chunks[-1]['content']


# ---------------------------------------------------------------------------
# Tools with special handling
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures('saved_chat')
class TestDocumentTools:
    @pytest.mark.parametrize('tool,doc_type,message', [
        ('generate_diagram', 'diagram', 'Architecture diagram generated successfully.'),
        ('generate_sow_document', 'sow_document', 'Statement of Work generated successfully.'),
        ('generate_cost_report', 'pricing_report', 'Cost Analysis Report generated successfully.'),
        ('generate_funding_document', 'funding_document', 'Funding Document generated successfully.'),
        ('generate_professional_report', 'wafr_assessment', 'WAFR Assessment Report generated successfully.'),
    ])
    def test_generated_documents_are_stored_and_referenced(self, tool, doc_type, message):
        client = fake_client(tool_turn(tool), text_turn('Done.'))
        mcp = fake_mcp({'s3_url': f's3://bucket/{CHAT}/doc.bin', 's3_key': f'{CHAT}/doc.bin', 'version_id': 'v1'})

        _, chunks = run(client, mcp)

        documents = chat.get_chat_documents(CHAT)
        assert [d['document_type'] for d in documents.values()] == [doc_type]
        document_id = next(iter(documents))
        assert message in text_of(chunks)
        assert 's3://' not in text_of(chunks)
        tool_text = sent_messages(client, 1)[-1]['content'][0]['toolResult']['content'][0]['text']
        assert tool_text.startswith(message)
        assert f'[document_ref:{document_id}:{doc_type}]' in tool_text

    def test_diagram_failure_is_shown_and_reported_to_the_model(self):
        client = fake_client(tool_turn('generate_diagram'), text_turn('I could not draw it.'))
        _, chunks = run(client, fake_mcp({'message': 'graphviz timed out'}))

        assert 'Diagram generation failed: graphviz timed out' in text_of(chunks)
        assert chat.get_chat_documents(CHAT) == {}
        assert sent_messages(client, 1)[-1]['content'][0]['toolResult']['toolUseId'] == 'tool-1'

    def test_stage_tool_updates_the_chat_quietly(self):
        client = fake_client(tool_turn('update_conversation_stage', {'stage': 'SOLUTION_PROPOSED'}), text_turn('Next steps'))
        mcp = fake_mcp()

        _, chunks = run(client, mcp)

        assert chat.get_chat_by_chat_id(CHAT)['stage'] == 'SOLUTION_PROPOSED'
        mcp.execute_tool.assert_not_called()
        assert not any('update_conversation_stage' in str(c.get('content')) for c in chunks_of(chunks, 'info'))
        result = sent_messages(client, 1)[-1]['content'][0]['toolResult']
        assert result['content'] == [{'text': 'Stage updated successfully'}]


def test_service_definitions_replace_the_previous_result(test_config):
    client = fake_client(tool_turn('get_service_definition', tool_id='sd-1'),
                         tool_turn('get_service_definition', tool_id='sd-2'),
                         text_turn('ok'))
    run(client, fake_mcp('first definitions', 'second definitions'))

    final = sent_messages(client, 2)
    results = {m['content'][0]['toolResult']['toolUseId']: m['content'][0]['toolResult']['content'][0]['text']
               for m in final if 'toolResult' in m['content'][0]}
    assert results == {'sd-1': 'Service definitions retrieved (content replaced to save tokens)',
                       'sd-2': 'second definitions'}


def test_file_metadata_is_kept_for_the_request(test_config):
    service, _ = run(fake_client(text_turn('ok')), file_metadata=[{'original_filename': 'a.pdf'}], message_id='m-1')
    assert service.current_file_metadata == [{'original_filename': 'a.pdf'}]
    assert service.current_message_id == 'm-1'


def test_tool_input_with_invalid_json_is_reported(test_config):
    client = fake_client(tool_turn('list_icons', input_fragments=['{not json']))
    mcp = fake_mcp('x')
    _, chunks = run(client, mcp)
    errors = chunks_of(chunks, 'error')
    assert len(errors) == 1 and errors[0]['content'].startswith('Error parsing tool input')
    mcp.execute_tool.assert_not_called()
