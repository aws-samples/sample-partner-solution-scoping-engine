"""Check that an MCP server still exposes the tools the backend depends on.

Run from inside a server directory, using that server's environment:

    cd mcp_servers/src/sow-generator-mcp-server
    uv run --locked python ../../scripts/check_tool_contract.py sow-generator-mcp-server

The script imports the module that backend/config/mcp.json launches for this
server and lists the tools registered on its FastMCP instance. It fails when:
  - the server registers no tools, or a tool has no object input schema;
  - a tool listed for this server in mcp_servers/tool_contract.json is missing;
  - mcp.json "alwaysAllow" names a tool the server does not register.

This catches renamed tools and MCP SDK upgrades that break tool registration.
"""

import asyncio
import importlib
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MCP_CONFIG = REPO_ROOT / 'backend' / 'config' / 'mcp.json'
CONTRACT = REPO_ROOT / 'mcp_servers' / 'tool_contract.json'


def server_module(server_config):
    args = server_config.get('args', [])
    if '-m' not in args:
        raise SystemExit(f'Cannot find "-m <module>" in args: {args}')
    return args[args.index('-m') + 1]


async def registered_tools(module_name):
    module = importlib.import_module(module_name)
    mcp = getattr(module, 'mcp', None)
    if mcp is None or not hasattr(mcp, 'list_tools'):
        raise SystemExit(f'{module_name} has no FastMCP instance named "mcp"')
    return await mcp.list_tools()


def main(server_name):
    servers = json.loads(MCP_CONFIG.read_text())['mcpServers']
    contract = json.loads(CONTRACT.read_text())['servers']
    if server_name not in servers:
        raise SystemExit(f'{server_name} is not defined in {MCP_CONFIG}')
    if server_name not in contract:
        raise SystemExit(f'{server_name} is not defined in {CONTRACT}')

    config = servers[server_name]
    tools = asyncio.run(registered_tools(server_module(config)))
    names = {tool.name for tool in tools}

    errors = []
    if not names:
        errors.append('server registers no tools')
    for tool in tools:
        if not isinstance(tool.inputSchema, dict) or tool.inputSchema.get('type') != 'object':
            errors.append(f'tool {tool.name!r} has no object input schema')
    for name in sorted(set(contract[server_name]) - names):
        errors.append(f'backend depends on tool {name!r}, but the server does not register it')
    for name in sorted(set(config.get('alwaysAllow') or []) - names):
        errors.append(f'mcp.json alwaysAllow lists {name!r}, but the server does not register it')

    print(f'{server_name}: {len(names)} tools: {", ".join(sorted(names))}')
    for error in errors:
        print(f'ERROR: {error}', file=sys.stderr)
    return 1 if errors else 0


if __name__ == '__main__':
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    sys.exit(main(sys.argv[1]))
