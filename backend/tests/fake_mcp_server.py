"""A tiny MCP server that the backend tests start over stdio, like the real servers in mcp.json.

Run: python fake_mcp_server.py [--noisy]

--noisy prints plain text to stdout before serving, as the SOW generator server does.
The tools whose names the backend special-cases (generate_cost_report, create_pricing_calculator_link,
the WAFR tools) return the arguments they received, so tests can see what the manager passed on.
"""

import json
import os
import sys

from mcp.server.fastmcp import FastMCP

if '--noisy' in sys.argv:
    print('FASTMCP INSTANCE CREATED SUCCESSFULLY', file=sys.stdout, flush=True)
    print('=' * 40, file=sys.stdout, flush=True)

mcp = FastMCP('fake-sera-server')


@mcp.tool()
def echo(text: str) -> str:
    """Return the text it was given."""
    return f'echo: {text}'


@mcp.tool()
def add(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b


@mcp.tool()
def explode() -> str:
    """Always fails."""
    raise RuntimeError('the tool exploded')


@mcp.tool()
def show_env(name: str) -> str:
    """Return an environment variable the server was started with."""
    return os.environ.get(name, '<unset>')


@mcp.tool()
def generate_cost_report(service_name: str, chat_id: str = '') -> str:
    """Return the arguments received, as JSON."""
    return json.dumps({'service_name': service_name, 'chat_id': chat_id})


@mcp.tool()
def create_pricing_calculator_link(metadata: dict = None) -> str:
    """Return the arguments received, as JSON."""
    return json.dumps({'metadata': metadata})


@mcp.tool()
def analyze_architecture_documents(documents: list, chat_id: str = '') -> str:
    """Return the arguments received, as JSON."""
    return json.dumps({'documents': documents, 'chat_id': chat_id})


if __name__ == '__main__':
    mcp.run()
