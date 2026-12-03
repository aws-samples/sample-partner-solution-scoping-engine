"""The backend's MCP client and server manager against a real MCP server over stdio.

Each test starts tests/fake_mcp_server.py as a subprocess, the way mcp.json starts the real servers,
so the protocol, the tool listing and the call path are the real ones.
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from backend.services.mcp_client_service import MCPClient
from backend.services.mcp_server_manager import MCPServerManager

FAKE_SERVER = str(Path(__file__).with_name('fake_mcp_server.py'))
FAKE = {'command': sys.executable, 'args': [FAKE_SERVER]}
NOISY = {'command': sys.executable, 'args': [FAKE_SERVER, '--noisy']}
BROKEN = {'command': 'this-command-does-not-exist-sera', 'args': []}
TOOLS = {'echo', 'add', 'explode', 'show_env', 'generate_cost_report', 'create_pricing_calculator_link', 'analyze_architecture_documents'}


def run(coroutine):
    return asyncio.run(coroutine)


def text_of(result):
    return ''.join(item.text for item in result['content'])


class TestToolListing:
    def test_every_tool_is_mapped_to_its_server(self):
        mapping = run(MCPClient({'fake': FAKE}).initialize_tool_mapping())

        assert mapping == {name: 'fake' for name in TOOLS}

    def test_tools_are_listed_in_the_bedrock_format(self):
        client = MCPClient({'fake': FAKE})

        tools = run(client.get_all_tools())

        by_name = {t['toolSpec']['name']: t['toolSpec'] for t in tools}
        assert set(by_name) == TOOLS
        add = by_name['add']
        assert add['description'] == 'Add two numbers.'
        assert add['inputSchema']['json']['properties'].keys() == {'a', 'b'} and add['inputSchema']['json']['required'] == ['a', 'b']
        assert client.tool_mapping['add'] == 'fake'

    def test_a_server_that_cannot_start_is_skipped_and_the_others_still_work(self):
        mapping = run(MCPClient({'broken': BROKEN, 'fake': FAKE}).initialize_tool_mapping())

        assert mapping == {name: 'fake' for name in TOOLS}

    def test_text_printed_to_stdout_by_a_server_does_not_break_the_connection(self):
        client = MCPClient({'noisy': NOISY})

        mapping = run(client.initialize_tool_mapping())
        result = run(client.call_tool('echo', {'text': 'hi'}))

        assert set(mapping) == TOOLS and text_of(result) == 'echo: hi' and result['status'] == 'success'


class TestCallingTools:
    @pytest.fixture
    def client(self):
        client = MCPClient({'fake': FAKE})
        run(client.initialize_tool_mapping())
        return client

    def test_a_tool_result_comes_back_with_its_content(self, client):
        result = run(client.call_tool('echo', {'text': 'hello'}))

        assert result['status'] == 'success' and text_of(result) == 'echo: hello'

    def test_arguments_are_passed_with_their_types(self, client):
        assert text_of(run(client.call_tool('add', {'a': 2, 'b': 40}))) == '42'

    def test_a_failing_tool_is_reported_as_an_error_result(self, client):
        result = run(client.call_tool('explode', {}))

        assert result['status'] == 'error' and 'the tool exploded' in text_of(result)

    def test_invalid_arguments_are_reported_as_an_error_result(self, client):
        result = run(client.call_tool('add', {'a': 'one', 'b': 2}))

        assert result['status'] == 'error'

    def test_an_unknown_tool_is_reported(self, client):
        assert run(client.call_tool('missing', {})) == {'content': [{'text': 'Tool missing not found in any server'}], 'status': 'error'}

    def test_a_tool_of_a_server_without_configuration_is_reported(self):
        client = MCPClient({})
        client.tool_mapping = {'echo': 'gone'}

        assert run(client.call_tool('echo', {'text': 'x'}))['content'] == [{'text': 'No configuration for server gone'}]

    def test_a_server_that_cannot_start_gives_an_error_result(self):
        client = MCPClient({'broken': BROKEN})
        client.tool_mapping = {'echo': 'broken'}

        result = run(client.call_tool('echo', {'text': 'x'}))

        assert result['status'] == 'error' and result['content'][0]['text'].startswith('Error calling tool:')

    def test_the_servers_environment_comes_from_its_configuration(self):
        client = MCPClient({'fake': {**FAKE, 'env': {'UPLOAD_TO_S3': 'True'}}})
        client.tool_mapping = {'show_env': 'fake'}

        assert text_of(run(client.call_tool('show_env', {'name': 'UPLOAD_TO_S3'}))) == 'True'

    def test_values_in_braces_are_filled_in_from_the_sera_configuration(self, test_config):
        test_config['S3_UPLOAD_BUCKET'] = 'sera-bucket-from-config'
        client = MCPClient({'fake': {**FAKE, 'env': {'BUCKET': '${S3_UPLOAD_BUCKET}'}}})
        client.tool_mapping = {'show_env': 'fake'}

        assert text_of(run(client.call_tool('show_env', {'name': 'BUCKET'}))) == 'sera-bucket-from-config'

    def test_the_server_is_told_where_the_backend_log_is(self):
        client = MCPClient({'fake': FAKE})
        client.tool_mapping = {'show_env': 'fake'}

        assert text_of(run(client.call_tool('show_env', {'name': 'BACKEND_LOG_FILE'}))).endswith('backend/backend.log')

    def test_the_virtual_environment_of_the_backend_is_not_inherited(self, monkeypatch):
        monkeypatch.setenv('VIRTUAL_ENV', '/some/backend/venv')
        client = MCPClient({'fake': FAKE})
        client.tool_mapping = {'show_env': 'fake'}

        assert text_of(run(client.call_tool('show_env', {'name': 'VIRTUAL_ENV'}))) == '<unset>'


@pytest.fixture
def manager():
    """A fresh MCPServerManager, since the class is a process-wide singleton."""
    MCPServerManager._instance = None
    MCPServerManager._initialized = False
    instance = MCPServerManager.get_instance()
    yield instance
    for timer in instance.chat_cleanup_timers.values():
        timer.cancel()
    MCPServerManager._instance = None
    MCPServerManager._initialized = False


class TestServerManager:
    def test_initialization_lists_the_tools_and_remembers_the_mapping(self, manager):
        tools = run(manager.initialize({'fake': FAKE}))

        assert {t['toolSpec']['name'] for t in tools} == TOOLS and manager.tool_mapping['echo'] == 'fake'

    def test_the_tool_list_is_cached(self, manager):
        first = run(manager.initialize({'fake': FAKE}))

        assert run(manager.initialize({'broken': BROKEN})) is first and run(manager.get_tools()) is first

    def test_a_tool_can_be_executed_through_the_manager(self, manager):
        run(manager.initialize({'fake': FAKE}))

        result = run(manager.execute_tool('echo', {'text': 'via manager'}))

        assert result['status'] == 'success' and text_of(result) == 'echo: via manager'

    def test_nothing_runs_before_initialization(self, manager):
        result = run(manager.execute_tool('echo', {'text': 'x'}))

        assert result == {'content': [{'text': 'MCP server configurations not initialized'}], 'status': 'error'}

    def test_an_unknown_tool_is_reported(self, manager):
        run(manager.initialize({'fake': FAKE}))

        result = run(manager.execute_tool('missing', {}))

        assert result['status'] == 'error' and result['content'] == [{'text': 'Tool missing not found in any server'}]

    def test_the_cost_report_tool_gets_the_chat_id_without_changing_the_callers_arguments(self, manager):
        run(manager.initialize({'fake': FAKE}))
        arguments = {'service_name': 'Web'}

        result = run(manager.execute_tool('generate_cost_report', arguments, chat_id='c1'))

        assert json.loads(text_of(result)) == {'service_name': 'Web', 'chat_id': 'c1'} and arguments == {'service_name': 'Web'}

    def test_the_cost_report_tool_is_left_alone_without_a_chat(self, manager):
        run(manager.initialize({'fake': FAKE}))

        result = run(manager.execute_tool('generate_cost_report', {'service_name': 'Web'}))

        assert json.loads(text_of(result))['chat_id'] == ''

    def test_the_pricing_link_tool_gets_the_chat_in_its_metadata(self, manager):
        run(manager.initialize({'fake': FAKE}))

        result = run(manager.execute_tool('create_pricing_calculator_link', {}, chat_id='c1'))

        assert json.loads(text_of(result)) == {'metadata': {'chat_id': 'c1'}}

    def test_the_wafr_tools_get_the_chat_id(self, manager):
        run(manager.initialize({'fake': FAKE}))

        result = run(manager.execute_tool('analyze_architecture_documents', {'documents': ['a.pdf']}, chat_id='c1'))

        assert json.loads(text_of(result)) == {'documents': ['a.pdf'], 'chat_id': 'c1'}

    def test_other_tools_do_not_get_the_chat_id(self, manager):
        run(manager.initialize({'fake': FAKE}))

        result = run(manager.execute_tool('show_env', {'name': 'SERA_USER_ID'}, chat_id='c1'))

        assert text_of(result) == '<unset>'

    def test_a_server_that_goes_missing_after_initialization_gives_an_error_result(self, manager):
        run(manager.initialize({'fake': FAKE}))
        manager.server_configs['fake'] = BROKEN

        result = run(manager.execute_tool('echo', {'text': 'x'}))

        assert result['status'] == 'error' and result['content'][0]['text'].startswith('Error calling tool:')
