"""Tests for diagram generation: the code gate, rendering, output paths and the S3 upload.

Rendering uses the real `diagrams` package, so Graphviz (the `dot` command) must be installed.
"""

import os
import shutil
from pathlib import Path

import pytest

from awslabs.aws_diagram_mcp_server.diagrams_tools import generate_diagram
from awslabs.aws_diagram_mcp_server.server import mcp_generate_diagram

from conftest import BUCKET

# Locally the rendering tests are skipped without Graphviz. In CI a missing install must fail the run.
pytestmark = pytest.mark.skipif(shutil.which('dot') is None and not os.getenv('CI'), reason='Graphviz is not installed')

PNG_MAGIC = b'\x89PNG\r\n\x1a\n'
WEB = '''with Diagram("Web", show=False):
    ELB("lb") >> EC2("web") >> RDS("db")
'''


@pytest.fixture
def workspace(tmp_path):
    return tmp_path / 'workspace'


@pytest.fixture(autouse=True)
def make_workspace(workspace):
    workspace.mkdir()


class TestRendering:
    async def test_renders_a_png_into_the_workspace(self, workspace):
        result = await generate_diagram(WEB, workspace_dir=str(workspace), chat_id='c1')

        assert result.status == 'success'
        png = Path(result.local_path)
        assert png == workspace / 'generated-diagrams' / 'diagram.png'
        assert png.read_bytes().startswith(PNG_MAGIC)

    async def test_the_requested_filename_is_ignored(self, workspace):
        # SERA keeps one diagram per chat, so the file is always called diagram.png.
        result = await generate_diagram(WEB, filename='my-architecture', workspace_dir=str(workspace), chat_id='c1')

        assert Path(result.local_path).name == 'diagram.png'
        assert not list((workspace / 'generated-diagrams').glob('my-architecture*'))

    async def test_a_filename_inside_the_code_cannot_redirect_the_output(self, workspace, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        code = 'with Diagram("Web", filename="elsewhere/picture"):\n    ELB("lb") >> EC2("web")\n'

        result = await generate_diagram(code, workspace_dir=str(workspace), chat_id='c1')

        assert Path(result.local_path) == workspace / 'generated-diagrams' / 'diagram.png'
        assert not (tmp_path / 'elsewhere').exists()

    async def test_clusters_and_edges_render(self, workspace):
        code = '''with Diagram("Clustered"):
    with Cluster("VPC"):
        web = [EC2("a"), EC2("b")]
    ELB("lb") >> Edge(color="red", style="dashed") >> web >> RDS("db")
'''
        result = await generate_diagram(code, workspace_dir=str(workspace))

        assert result.status == 'success'

    async def test_falls_back_to_the_temp_directory_without_a_workspace(self, tmp_path, monkeypatch):
        monkeypatch.setattr('tempfile.gettempdir', lambda: str(tmp_path / 'tmp'))
        (tmp_path / 'tmp').mkdir()

        result = await generate_diagram(WEB, workspace_dir=str(tmp_path / 'missing'))

        assert Path(result.local_path) == tmp_path / 'tmp' / 'generated-diagrams' / 'diagram.png'


class TestRejections:
    @pytest.mark.parametrize('code', [
        'import os\nos.system("ls")\nwith Diagram("x"):\n    EC2("a")\n',
        'x = eval("1")\nwith Diagram("x"):\n    EC2("a")\n',
        'with Diagram("x"):\n    exec("EC2(\'a\')")\n',
    ])
    async def test_dangerous_code_is_not_run(self, code, workspace):
        result = await generate_diagram(code, workspace_dir=str(workspace))

        assert result.status == 'error'
        assert result.message.startswith('Security issues found in the code:')
        assert not (workspace / 'generated-diagrams').exists()

    async def test_syntax_errors_are_reported(self, workspace):
        result = await generate_diagram('with Diagram(:\n', workspace_dir=str(workspace))

        assert result.status == 'error'
        assert 'Syntax error at line 1' in result.message

    async def test_an_unknown_icon_is_reported_by_name(self, workspace):
        result = await generate_diagram('with Diagram("x"):\n    NoSuchIcon("a")\n', workspace_dir=str(workspace))

        assert result.status == 'error'
        assert result.message == "Error generating diagram: NameError: name 'NoSuchIcon' is not defined"

    async def test_code_that_draws_nothing_is_an_error(self, workspace):
        result = await generate_diagram('x = 1\n', workspace_dir=str(workspace))

        assert result.status == 'error'
        assert result.message.startswith('Diagram code executed but no image was generated.')

    async def test_slow_code_times_out(self, workspace):
        code = 'import time\nwith Diagram("x"):\n    time.sleep(5)\n'

        result = await generate_diagram(code, timeout=1, workspace_dir=str(workspace))

        assert result.status == 'error'
        assert result.message == 'Diagram generation timed out after 1 seconds'


class TestUpload:
    @pytest.fixture(autouse=True)
    def upload_on(self, monkeypatch, s3):
        monkeypatch.setenv('UPLOAD_TO_S3', 'True')

    async def test_the_png_and_its_metadata_go_to_the_chat_folder(self, workspace, s3):
        result = await generate_diagram(WEB, workspace_dir=str(workspace), chat_id='chat-1')

        assert result.status == 'success'
        assert (result.s3_bucket, result.s3_key) == (BUCKET, 'chat-1/diagram/diagram.png')
        assert result.s3_url == f's3://{BUCKET}/chat-1/diagram/diagram.png'
        assert result.metadata_key == 'chat-1/diagram/diagram.metadata.json'
        stored = s3.get_object(Bucket=BUCKET, Key='chat-1/diagram/diagram.png')
        assert stored['Body'].read().startswith(PNG_MAGIC)
        assert stored['ContentType'] == 'image/png'
        assert stored['ServerSideEncryption'] == 'AES256'
        assert stored['Metadata']['chat-id'] == 'chat-1' and stored['Metadata']['document-type'] == 'diagram'
        assert stored['VersionId'] == result.s3_file_version_id

    async def test_each_generation_is_a_new_version(self, workspace, s3):
        first = await generate_diagram(WEB, workspace_dir=str(workspace), chat_id='chat-1')
        second = await generate_diagram(WEB.replace('Web', 'Web v2'), workspace_dir=str(workspace), chat_id='chat-1')

        assert first.s3_file_version_id != second.s3_file_version_id
        versions = s3.list_object_versions(Bucket=BUCKET, Prefix='chat-1/diagram/diagram.png')['Versions']
        assert len(versions) == 2

    async def test_the_local_file_is_deleted_when_configured(self, workspace, monkeypatch):
        monkeypatch.setattr('awslabs.aws_diagram_mcp_server.s3_manager.delete_file_when_uploading_to_s3', 'True')

        result = await generate_diagram(WEB, workspace_dir=str(workspace), chat_id='chat-1')

        assert result.status == 'success'
        assert not (workspace / 'generated-diagrams' / 'diagram.png').exists()


class TestMcpTool:
    async def test_the_tool_returns_the_response_as_a_dict(self, workspace):
        result = await mcp_generate_diagram(chat_id='c1', code=WEB, filename=None, timeout=90, workspace_dir=str(workspace))

        assert result['status'] == 'success'
        assert result['local_path'].endswith('generated-diagrams/diagram.png')

    async def test_security_failures_come_back_as_errors(self, workspace):
        result = await mcp_generate_diagram(chat_id='c1', code='eval("1")\nwith Diagram("x"):\n    EC2("a")\n',
                                            filename=None, timeout=90, workspace_dir=str(workspace))

        assert result['status'] == 'error'
