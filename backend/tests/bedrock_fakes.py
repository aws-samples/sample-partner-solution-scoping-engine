"""Scripted stand-ins for the Bedrock converse_stream API and MCP tool results.

Each "turn" is the list of events one converse_stream call returns, in the
order Bedrock sends them: messageStart, content blocks, messageStop, metadata.
"""

import json
from unittest.mock import AsyncMock, MagicMock

from botocore.exceptions import ClientError


class ToolText:
    """MCP tool results carry content items with a .text attribute."""

    def __init__(self, text):
        self.text = text


def text_turn(*chunks, stop='end_turn', input_tokens=200, output_tokens=20):
    events = [{'messageStart': {'role': 'assistant'}}]
    events += [{'contentBlockDelta': {'contentBlockIndex': 0, 'delta': {'text': c}}} for c in chunks]
    events += [{'contentBlockStop': {'contentBlockIndex': 0}},
               {'messageStop': {'stopReason': stop}},
               {'metadata': {'usage': {'inputTokens': input_tokens, 'outputTokens': output_tokens}}}]
    return events


def tool_turn(name, tool_input=None, tool_id='tool-1', text=None, stop='tool_use', input_fragments=None):
    """An assistant turn that optionally says something, then calls one tool."""
    events = [{'messageStart': {'role': 'assistant'}}]
    index = 0
    if text:
        events.append({'contentBlockDelta': {'contentBlockIndex': 0, 'delta': {'text': text}}})
        events.append({'contentBlockStop': {'contentBlockIndex': 0}})
        index = 1
    events.append({'contentBlockStart': {'contentBlockIndex': index,
                                         'start': {'toolUse': {'toolUseId': tool_id, 'name': name}}}})
    fragments = input_fragments if input_fragments is not None else [json.dumps(tool_input or {})]
    events += [{'contentBlockDelta': {'contentBlockIndex': index, 'delta': {'toolUse': {'input': f}}}}
               for f in fragments]
    events += [{'contentBlockStop': {'contentBlockIndex': index}},
               {'messageStop': {'stopReason': stop}},
               {'metadata': {'usage': {'inputTokens': 100, 'outputTokens': 10}}}]
    return events


def client_error(code, message='boom'):
    return ClientError({'Error': {'Code': code, 'Message': message}}, 'ConverseStream')


def fake_client(*turns):
    """A Bedrock client whose converse_stream returns the given turns in order.

    A turn may also be an exception instance, which is raised instead.
    """
    client = MagicMock()
    responses = []
    for turn in turns:
        responses.append(turn if isinstance(turn, Exception) else {'stream': turn})
    client.converse_stream.side_effect = responses
    return client


def fake_mcp(*results):
    """An MCP manager whose execute_tool returns the given results in order.

    A result may be a dict (returned as-is) or a string/dict payload, which is
    wrapped as a successful tool result with one text content item.
    """
    manager = MagicMock()
    wrapped = []
    for result in results:
        if isinstance(result, dict) and 'status' in result and 'content' in result:
            wrapped.append(result)
        else:
            text = result if isinstance(result, str) else json.dumps(result)
            wrapped.append({'status': 'success', 'content': [ToolText(text)]})
    manager.execute_tool = AsyncMock(side_effect=wrapped)
    return manager


def sent_messages(client, call=-1):
    return client.converse_stream.call_args_list[call].kwargs['messages']


def chunks_of(chunks, kind):
    return [c for c in chunks if c.get('type') == kind]


def text_of(chunks):
    return ''.join(c['content'] for c in chunks if c.get('type') == 'content')
