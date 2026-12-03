"""Tests for the uploaded file models, file validation and the configuration."""

import base64

import pytest

from awslabs.funding_reviewer_mcp_server.config import ConfigManager
from awslabs.funding_reviewer_mcp_server.document_processor import SimpleDocumentProcessor
from awslabs.funding_reviewer_mcp_server.models import FileType, UploadedFile, ValidationErrorType, ValidationResult

PDF = b'%PDF-1.4\n% proposal\n'
PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 8
JPG = b'\xff\xd8\xff\xe0' + b'\x00' * 8
ZIP = b'PK\x03\x04' + b'\x00' * 8


def upload(name, content, size=None):
    return UploadedFile(filename=name, content_type='x', size=len(content) if size is None else size, content=content)


class TestFileTypes:
    @pytest.mark.parametrize('name,content,expected', [
        ('plan.pdf', PDF, FileType.PDF),
        ('diagram.png', PNG, FileType.PNG),
        ('photo.jpg', JPG, FileType.JPG),
        ('a.gif', b'GIF89a' + b'\x00' * 4, FileType.GIF),
        ('a.webp', b'RIFF\x00\x00\x00\x00WEBPVP8 ', FileType.WEBP),
        ('sow.docx', ZIP, FileType.DOCX),
        ('scan.dat', JPG, FileType.JPG),
    ])
    def test_the_content_decides_the_type(self, name, content, expected):
        assert upload(name, content).get_file_type() == expected

    def test_content_wins_over_the_extension(self):
        assert upload('diagram.pdf', PNG).get_file_type() == FileType.PNG

    @pytest.mark.parametrize('name,expected', [('costs.csv', FileType.CSV), ('shot.JPEG', FileType.JPEG), ('notes.txt', None)])
    def test_without_known_content_the_extension_decides(self, name, expected):
        assert upload(name, b'a,b\n1,2\n').get_file_type() == expected

    def test_extension_and_emptiness(self):
        assert upload('Plan.Final.PDF', PDF).file_extension == 'pdf'
        assert upload('x.pdf', b'').is_empty and upload('x.pdf', PDF, size=0).is_empty
        assert not upload('x.pdf', PDF).is_empty


class TestValidation:
    @pytest.fixture
    def processor(self):
        return SimpleDocumentProcessor()

    def test_a_supported_file_is_valid(self, processor):
        result = processor.validate_file(upload('plan.pdf', PDF))

        assert result.is_valid and result.file_type == FileType.PDF and not result.has_errors

    def test_an_empty_file_is_refused(self, processor):
        result = processor.validate_file(upload('plan.pdf', b''))

        assert not result.is_valid and result.errors[0].error_type == ValidationErrorType.FILE_EMPTY

    def test_a_file_over_the_limit_is_refused(self, processor):
        too_big = upload('plan.pdf', PDF, size=51 * 1024 * 1024)

        result = processor.validate_file(too_big)

        assert result.errors[0].error_type == ValidationErrorType.FILE_TOO_LARGE
        assert 'exceeds maximum allowed size' in result.error_messages[0]

    def test_an_unknown_type_is_refused(self, processor):
        result = processor.validate_file(upload('notes.txt', b'hello world'))

        assert result.errors[0].error_type == ValidationErrorType.UNSUPPORTED_TYPE

    def test_the_result_collects_errors_and_warnings(self):
        result = ValidationResult(is_valid=True, errors=[], warnings=[])
        result.add_warning('careful')
        result.add_error(ValidationErrorType.CORRUPTED_FILE, 'broken')

        assert (result.is_valid, result.has_warnings, result.error_messages) == (False, True, ['broken'])

    def test_files_are_prepared_for_bedrock_by_kind(self, processor):
        pdf = processor.prepare_for_bedrock(upload('plan.pdf', PDF))
        image = processor.prepare_for_bedrock(upload('d.png', PNG))
        csv = processor.prepare_for_bedrock(upload('c.csv', b'a,b'))

        assert (pdf['type'], pdf['source']['media_type'], pdf['file_type']) == ('document', 'application/pdf', 'pdf')
        assert base64.b64decode(pdf['source']['data']) == PDF
        assert (image['type'], image['source']['media_type']) == ('image', 'image/png')
        assert (csv['type'], csv['source']['media_type']) == ('text', 'text/csv')

    def test_a_summary_names_the_file_type_and_size(self, processor):
        assert processor.get_file_summary(upload('plan.pdf', PDF, size=1_572_864)) == 'plan.pdf (pdf, 1.5MB)'


class TestConfiguration:
    def test_defaults(self):
        config = ConfigManager()

        assert config.bedrock.region == 'us-east-1' and config.bedrock.max_retries == 3
        assert config.file_processing.max_file_size_mb == 50
        assert config.file_processing.supported_document_formats == ['pdf', 'docx']

    def test_values_come_from_the_environment_with_or_without_the_prefix(self, monkeypatch):
        monkeypatch.setenv('BEDROCK_MAX_RETRIES', '5')
        monkeypatch.setenv('POC_FUNDING_MAX_FILE_SIZE_MB', '10')
        monkeypatch.setenv('DEBUG_MODE', 'yes')

        config = ConfigManager()

        assert config.bedrock.max_retries == 5 and config.file_processing.max_file_size_mb == 10
        assert config.logging.debug_mode is True

    def test_a_value_of_the_wrong_type_falls_back_to_the_default(self, monkeypatch):
        monkeypatch.setenv('BEDROCK_MAX_RETRIES', 'many')

        assert ConfigManager().bedrock.max_retries == 3

    @pytest.mark.parametrize('variable,value,message', [
        ('BEDROCK_TEMPERATURE', '2', 'temperature must be between 0.0 and 1.0'),
        ('BEDROCK_MAX_RETRIES', '-1', 'max_retries must be non-negative'),
        ('MAX_FILE_SIZE_MB', '0', 'max_file_size_mb must be positive'),
        ('LOG_LEVEL', 'LOUD', 'log_level must be one of'),
    ])
    def test_invalid_settings_are_rejected_together(self, monkeypatch, variable, value, message):
        monkeypatch.setenv(variable, value)

        with pytest.raises(ValueError, match=message):
            ConfigManager()
