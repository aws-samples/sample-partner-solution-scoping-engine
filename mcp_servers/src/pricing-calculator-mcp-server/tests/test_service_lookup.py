"""Tests for the service definition lookup, against the shipped definitions and against small fake ones."""

import json

import pytest

from awslabs.pricing_calculator_mcp_server import server
from awslabs.pricing_calculator_mcp_server.service_lookup import (
    ServiceDefinitionTool,
    get_service_definitions,
    search_service_definitions,
)


@pytest.fixture(scope='module')
def tool():
    return ServiceDefinitionTool()


class TestShippedDefinitions:
    def test_the_definitions_and_the_name_mapping_are_present(self, tool):
        assert tool.defs_path.is_dir() and len(tool.service_mapping) > 100
        assert len(list(tool.defs_path.glob('*.json'))) > 100

    def test_every_mapped_service_has_a_definition_file(self, tool):
        missing = [name for name in tool.service_mapping if not (tool.defs_path / f'{name}.json').exists()]

        assert missing == []

    @pytest.mark.parametrize('name,code', [
        ('Amazon S3', 'amazonS3Standard'),
        ('s3', 'amazonS3Standard'),
        ('Amazon Simple Storage Service (S3)', 'amazonS3Standard'),
        ('Amazon Kinesis Data Firehose', 'amazonKinesisFirehose'),
        ('Amazon EC2', 'eC2Next'),
        ('AWS Lambda', 'aWSLambda'),
        ('aws lambda', 'aWSLambda'),
        ('Amazon DynamoDB', 'amazonDynamoDb'),
        ('Amazon API Gateway', 'amazonApiGateway'),
    ])
    def test_common_services_are_found_by_their_usual_names(self, tool, name, code):
        assert tool.get_service_definition(name)['serviceCode'] == code

    def test_definitions_carry_the_fields_the_calculator_steps_rely_on(self, tool):
        definition = tool.get_service_definition('AWS Lambda')

        assert {'serviceName', 'serviceCode', 'regions'} <= set(definition)

    def test_each_requested_name_is_kept_on_the_result(self, tool):
        definitions = tool.get_service_definitions(['Amazon S3', 'AWS Lambda'])

        assert [d['_requested_service_name'] for d in definitions] == ['Amazon S3', 'AWS Lambda']

    def test_the_convenience_function_matches_the_class(self):
        assert [d['serviceCode'] for d in get_service_definitions(['Amazon S3'])] == ['amazonS3Standard']

    def test_searching_by_part_of_a_name(self, tool):
        found = {s['filename'] for s in tool.search_services('lambda')}

        assert 'aWSLambda' in found

    def test_the_listing_covers_the_mapping_and_the_extra_files(self, tool):
        listing = tool.list_available_services()

        assert len(listing) >= len(tool.service_mapping)
        assert {'filename', 'original_name', 'official_name', 'source'} == set(listing[0])
        assert search_service_definitions('firehose')


class TestWithCustomDefinitions:
    @pytest.fixture
    def definitions(self, tmp_path):
        (tmp_path / 'defs').mkdir()
        (tmp_path / 'defs' / 'widgetService.json').write_text(json.dumps({'serviceName': 'Amazon Widgets', 'serviceCode': 'widgetService'}))
        (tmp_path / 'defs' / 'extraThing.json').write_text(json.dumps({'serviceName': {'aws': 'Amazon Extra Thing'}, 'serviceCode': 'extraThing'}))
        (tmp_path / 'defs' / 'plainthing.json').write_text(json.dumps({'serviceName': 'Plain', 'serviceCode': 'plainthing'}))
        (tmp_path / 'defs' / 'broken.json').write_text('{not json')
        (tmp_path / 'service_name_mapping.json').write_text(json.dumps(
            {'widgetService': {'original_name': 'Amazon Widgets', 'official_name': 'Amazon Widget Service'}}))
        return ServiceDefinitionTool(str(tmp_path))

    def test_a_mapped_name_finds_its_file(self, definitions):
        assert definitions.get_service_definition('Amazon Widget Service')['serviceCode'] == 'widgetService'

    def test_a_file_name_without_spaces_works_too(self, definitions):
        assert definitions.get_service_definition('plain-thing')['serviceCode'] == 'plainthing'

    def test_a_name_inside_a_definition_file_is_found(self, definitions):
        assert definitions.get_service_definition('plain thing')['serviceCode'] == 'plainthing'

    def test_unreadable_files_are_skipped(self, definitions):
        assert definitions.get_service_definition('Nothing Like It') is None
        assert definitions.get_service_definitions(['Nothing Like It']) == []

    def test_the_listing_includes_unmapped_files_with_their_names(self, definitions):
        listing = {s['filename']: s for s in definitions.list_available_services()}

        assert listing['widgetService']['source'] == 'mapping'
        assert listing['extraThing'] == {'filename': 'extraThing', 'original_name': 'Amazon Extra Thing',
                                         'official_name': 'Amazon Extra Thing', 'source': 'definition_file'}

    def test_a_missing_definitions_folder_gives_empty_results(self, tmp_path):
        empty = ServiceDefinitionTool(str(tmp_path / 'nope'))

        assert empty.service_mapping == {} and empty.get_service_definition('Amazon S3') is None and empty.list_available_services() == []


class TestServiceDefinitionTool:
    def test_a_known_service_returns_its_definition_as_json(self):
        result = json.loads(server.get_service_definition('AWS Lambda'))

        assert result[0]['serviceCode'] == 'aWSLambda' and result[0]['_requested_service_name'] == 'AWS Lambda'

    def test_a_failure_is_reported_in_the_message(self, monkeypatch):
        class Broken:
            def get_service_definitions(self, names):
                raise RuntimeError('disk error')

        monkeypatch.setattr(server, 'ServiceDefinitionTool', Broken)

        assert server.get_service_definition('AWS Lambda') == 'Error retrieving definition for AWS Lambda: disk error'


class TestCalculatorLink:
    def test_the_job_is_named_after_the_chat(self):
        result = json.loads(server.create_pricing_calculator_link({'chat_id': 'c1'}))

        assert result == {'job_id': 'pricing_calc_c1', 'execution_plan': 'Will execute accumulated pricing calculator instructions and generate public link',
                          'status': 'ready_to_execute'}

    @pytest.mark.parametrize('metadata', [None, {}, {'other': 1}])
    def test_without_a_chat_the_job_is_unknown(self, metadata):
        assert json.loads(server.create_pricing_calculator_link(metadata))['job_id'] == 'pricing_calc_unknown'
