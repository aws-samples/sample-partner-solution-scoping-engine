"""Run SERA's backend for the browser end-to-end tests (frontend/e2e).

Starts the real Flask app on localhost:5001 with everything external replaced:
- AWS (DynamoDB, S3, Secrets Manager) is moto, in memory, with the SERA tables and bucket.
- Redis is fakeredis. MCP servers are never started.
- Bedrock is a scripted model (FakeModel below). By default it echoes the user's message.
  Tests register scripts through the control API.
- A fake ALB turns the `e2e_user` cookie into the x-amzn-oidc-data header, the way the real
  ALB does after Cognito sign-in. Without the cookie, requests are anonymous.

Control API (test-only, served next to the app under /__e2e__/):
  POST /__e2e__/model/scripts   {"match": "phrase", "turns": [turn, ...]}
       When the user's latest message contains `phrase`, the model replies with these turns,
       one per Bedrock call. A turn is {"text": ["chunk", ...]} or
       {"tool": "name", "input": {...}, "text": "optional preamble"}.
  GET  /__e2e__/model/calls?match=phrase
       The requests the model received for that message: content block types, text and document names.
  GET  /__e2e__/s3/<bucket>/<key>
       The object from the moto bucket. The browser tests answer presigned S3 URLs and signed
       CloudFront URLs (https://cdn.e2e.test/<key>) from here.
  POST /__e2e__/support         {"seller": "...", "member": "..."}   adds a support relationship.

Run from backend/:  uv run --locked python tests/e2e_server.py
"""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
# Same import paths as production and pytest: the repo root and backend/.
sys.path[:0] = [str(BACKEND.parent), str(BACKEND), str(HERE)]

import boto3  # noqa: E402
import fakeredis  # noqa: E402
from flask import Flask, jsonify, request  # noqa: E402
from moto import mock_aws  # noqa: E402
from werkzeug.middleware.dispatcher import DispatcherMiddleware  # noqa: E402

import bedrock_fakes  # noqa: E402
import conftest  # noqa: E402

PORT = int(os.environ.get('E2E_BACKEND_PORT', '5001'))
USER_COOKIE = 'e2e_user'
CLOUDFRONT_DOMAIN = 'https://cdn.e2e.test'


# ---------------------------------------------------------------------------
# Scripted model
# ---------------------------------------------------------------------------

def _latest_user_text(messages):
    """The text of the user's latest typed message (tool results don't count)."""
    for message in reversed(messages):
        if message.get('role') != 'user':
            continue
        texts = [block['text'] for block in message.get('content', []) if 'text' in block]
        if texts:
            return '\n'.join(texts)
    return ''


def _summarize(messages):
    summary = []
    for message in messages:
        blocks = []
        for block in message.get('content', []):
            if 'text' in block:
                blocks.append({'type': 'text', 'text': block['text']})
            elif 'document' in block:
                blocks.append({'type': 'document', 'name': block['document'].get('name'),
                               'format': block['document'].get('format')})
            elif 'image' in block:
                blocks.append({'type': 'image', 'format': block['image'].get('format')})
            else:
                blocks.append({'type': next(iter(block), 'unknown')})
        summary.append({'role': message.get('role'), 'content': blocks})
    return summary


def _events(turn):
    if 'tool' in turn:
        return bedrock_fakes.tool_turn(turn['tool'], turn.get('input', {}), tool_id=turn.get('id', 'tool-1'),
                                       text=turn.get('text'))
    return bedrock_fakes.text_turn(*turn['text'])


class FakeModel:
    """Stands in for the bedrock-runtime client's converse_stream."""

    def __init__(self):
        self.lock = threading.Lock()
        self.scripts: list[dict] = []
        self.calls: list[dict] = []

    def add_script(self, match, turns):
        with self.lock:
            self.scripts.append({'match': match, 'turns': list(turns)})

    def converse_stream(self, **kwargs):
        messages = kwargs.get('messages', [])
        user_text = _latest_user_text(messages)
        with self.lock:
            self.calls.append({'user_text': user_text, 'messages': _summarize(messages)})
            script = next((s for s in self.scripts if s['match'] in user_text and s['turns']), None)
            turn = script['turns'].pop(0) if script else None
        if turn is None:
            turn = {'text': ['Thanks. ', 'You said: ', user_text.splitlines()[-1] if user_text else '(files only)']}
        return {'stream': _events(turn)}


MODEL = FakeModel()


def bedrock_service():
    from backend.services.bedrock_service import BedrockService

    mcp = MagicMock()
    mcp.execute_tool = AsyncMock(return_value={'status': 'success', 'content': []})
    service = BedrockService(MODEL, 'e2e-model', mcp)
    service.token_usage_logger = None
    return service


# ---------------------------------------------------------------------------
# Fake ALB and control API
# ---------------------------------------------------------------------------

class FakeALB:
    """Adds x-amzn-oidc-data for the user named in the e2e_user cookie, like an ALB after sign-in."""

    def __init__(self, app):
        self.app = app

    def __call__(self, environ, start_response):
        environ.pop('HTTP_X_AMZN_OIDC_DATA', None)
        user = _cookie(environ.get('HTTP_COOKIE', ''), USER_COOKIE)
        if user:
            info = json.loads(base64.urlsafe_b64decode(user + '=' * (-len(user) % 4)))
            headers = conftest.alb_headers(info['email'], info.get('groups', [conftest.SELLER]),
                                           info.get('first_name', 'Test'), info.get('last_name', 'User'))
            environ['HTTP_X_AMZN_OIDC_DATA'] = headers['x-amzn-oidc-data']
        return self.app(environ, start_response)


def _cookie(header, name):
    for part in header.split(';'):
        key, _, value = part.strip().partition('=')
        if key == name:
            return value
    return None


def control_app():
    control = Flask('e2e-control')

    @control.post('/model/scripts')
    def add_script():
        body = request.get_json()
        MODEL.add_script(body['match'], body['turns'])
        return jsonify({'ok': True})

    @control.get('/model/calls')
    def calls():
        match = request.args.get('match', '')
        with MODEL.lock:
            return jsonify([c for c in MODEL.calls if match in c['user_text']])

    @control.post('/support')
    def support():
        from backend.models.support_relationship import add_support_member
        body = request.get_json()
        add_support_member(body['seller'], body['member'])
        return jsonify({'ok': True})

    @control.get('/s3/<bucket>/<path:key>')
    def s3_object(bucket, key):
        """Serve an object from the moto bucket, so presigned S3 URLs can be followed in the browser."""
        try:
            obj = boto3.client('s3', region_name=conftest.REGION).get_object(Bucket=bucket, Key=key)
        except Exception:  # noqa: BLE001 - any lookup failure is a 404 for the test
            return jsonify({'error': 'not found'}), 404
        return obj['Body'].read(), 200, {'Content-Type': obj.get('ContentType', 'application/octet-stream')}

    return control


# ---------------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------------

def create_aws_resources():
    dynamodb = boto3.client('dynamodb', region_name=conftest.REGION)
    conftest._create_chats_table(dynamodb)
    conftest._create_support_table(dynamodb)
    s3 = boto3.client('s3', region_name=conftest.REGION)
    s3.create_bucket(Bucket=conftest.UPLOAD_BUCKET)
    # Versioned, like the buckets in cloudformation/04-s3.yaml; documents are tracked by version ID.
    s3.put_bucket_versioning(Bucket=conftest.UPLOAD_BUCKET, VersioningConfiguration={'Status': 'Enabled'})
    boto3.client('secretsmanager', region_name=conftest.REGION).create_secret(
        Name=f'{conftest.STACK_PREFIX}-flask-secret-key',
        SecretString=json.dumps({'secret_key': 'e2e-secret-key'}),
    )


def cloudfront_settings(workdir):
    """A throwaway CloudFront key pair. Signed URLs point at CLOUDFRONT_DOMAIN, which the browser
    tests answer from the moto bucket."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = workdir / 'cloudfront-private-key.pem'
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                       serialization.NoEncryption()))
    return {'CLOUDFRONT_DOMAIN': CLOUDFRONT_DOMAIN, 'CLOUDFRONT_KEY_PAIR_ID': 'KE2ETEST',
            'CLOUDFRONT_PRIVATE_KEY_PATH': str(path)}


def main():
    for key in ('AWS_PROFILE', 'AWS_SESSION_TOKEN', 'AWS_SECURITY_TOKEN'):
        os.environ.pop(key, None)
    os.environ.update({
        'AWS_ACCESS_KEY_ID': 'testing', 'AWS_SECRET_ACCESS_KEY': 'testing', 'AWS_DEFAULT_REGION': conftest.REGION,
        'AWS_CONFIG_FILE': os.devnull, 'AWS_SHARED_CREDENTIALS_FILE': os.devnull,
    })
    workdir = Path(tempfile.mkdtemp(prefix='sera-e2e-'))
    config = conftest.build_test_config(workdir)
    config.update(cloudfront_settings(workdir))

    from backend.config.app_config import CustomerConfig
    import config.app_config as legacy_config  # the same module under its second import name

    from backend.services.mcp_server_manager import MCPServerManager

    for customer_config in (CustomerConfig, legacy_config.CustomerConfig):
        customer_config._config = config
        customer_config.load_config = classmethod(lambda cls, customer_id=None: None)

    tool_list = AsyncMock()
    tool_list.get_tools.return_value = []

    with mock_aws(), \
         patch('redis.Redis', fakeredis.FakeRedis), \
         patch.object(MCPServerManager, 'initialize', AsyncMock(return_value=[])), \
         patch('backend.services.chat_service.get_bedrock_service', side_effect=bedrock_service), \
         patch('backend.services.chat_service.get_mcp_manager', return_value=tool_list):
        create_aws_resources()

        from backend.app import create_app
        app = create_app('testing')
        app.wsgi_app = DispatcherMiddleware(FakeALB(app.wsgi_app), {'/__e2e__': control_app()})

        print(f'SERA e2e backend on http://localhost:{PORT}', flush=True)
        app.run(host='localhost', port=PORT, threaded=True, use_reloader=False, debug=False)


if __name__ == '__main__':
    main()
