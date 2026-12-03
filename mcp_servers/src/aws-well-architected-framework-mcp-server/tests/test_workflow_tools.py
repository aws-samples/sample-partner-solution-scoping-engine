"""Tests for the four WAFR workflow tools: document analysis, pillar assessment, scoring and the report."""

import io
import json
from unittest.mock import AsyncMock

import pytest
from docx import Document

from awslabs.aws_well_architected_framework_mcp_server import server
from awslabs.aws_well_architected_framework_mcp_server.aws_wellarchitected_client import WellArchitectedToolClient

from conftest import BUCKET

PILLARS = ['operational_excellence', 'security', 'reliability', 'performance_efficiency', 'cost_optimization', 'sustainability']


def pillar(score, **extra):
    data = {'score': score, 'risk_level': 'medium', 'recommendations': [{'title': f'Improve {score}', 'priority': 'high'}, {'title': 'Second'}, {'title': 'Third'}],
            'detected_capabilities': ['a', 'b', 'c'], 'missing_capabilities': ['x']}
    data.update(extra)
    return data


def all_pillars(*scores):
    return {name: pillar(score) for name, score in zip(PILLARS, scores)}


ARCHITECTURE = {'identified_services': [{'item': '**AWS Lambda** serverless compute'}, 'Amazon S3'], 'a': 1, 'b': 2, 'c': 3, 'd': 4, 'e': 5}


async def aggregate(pillar_assessments, architecture_data=ARCHITECTURE):
    return await server.generate_comprehensive_wafr_assessment(chat_id='c1', pillar_assessments=pillar_assessments, architecture_data=architecture_data)


class TestOverallScore:
    async def test_the_overall_score_is_the_average_of_the_pillars(self):
        result = await aggregate(all_pillars(80, 65, 70, 55, 90, 75))

        assert result['success'] is True and result['assessment_id'] == 'wafr-c1-001'
        assert result['overall_score'] == pytest.approx(72.5)
        assert result['overall_score_breakdown']['pillar_scores']['security'] == 65
        assert (result['overall_score_breakdown']['highest_scoring_pillar'], result['overall_score_breakdown']['lowest_scoring_pillar']) == (
            'cost_optimization', 'performance_efficiency')
        assert result['overall_score_breakdown']['score_variance'] == 35

    @pytest.mark.parametrize('score,level', [(59.9, 'high'), (60, 'medium'), (79.9, 'medium'), (80, 'low'), (100, 'low')])
    async def test_the_risk_level_follows_the_overall_score(self, score, level):
        result = await aggregate(all_pillars(*[score] * 6))

        assert result['overall_risk_level'] == level

    async def test_small_scores_are_read_as_out_of_ten(self):
        result = await aggregate(all_pillars(8, 6.5, 7, 5.5, 9, 7.5))

        assert result['pillar_assessments']['security']['score'] == 65 and result['pillar_assessments']['security']['original_score'] == 6.5
        assert result['overall_score'] == pytest.approx(72.5)

    async def test_capabilities_are_counted_across_the_pillars(self):
        result = await aggregate(all_pillars(80, 80, 80, 80, 80, 80))

        matrix = result['capability_matrix']
        assert matrix['total_capabilities_detected'] == 18 and matrix['missing_capabilities'] == ['x']
        assert matrix['coverage_percentage'] == pytest.approx(18 / 19 * 100)
        assert matrix['capabilities_by_pillar']['security'] == 3

    async def test_the_top_two_recommendations_per_pillar_are_kept_up_to_eight(self):
        result = await aggregate(all_pillars(80, 80, 80, 80, 80, 80))

        assert len(result['high_priority_actions']) == 8
        assert [a['title'] for a in result['high_priority_actions'][:2]] == ['Improve 80', 'Second']

    async def test_recommendation_counts_use_the_pillars_top_recommendations(self):
        pillars = all_pillars(80, 80, 80, 80, 80, 80)
        pillars['security'] = pillar(80, recommendations=3, top_recommendations=['Enable MFA', 'Rotate keys', 'Add WAF'])

        result = await aggregate(pillars)

        assert {'title': 'Enable MFA', 'priority': 'high', 'pillar': 'security'} in result['high_priority_actions']

    async def test_confidence_falls_back_to_the_capability_count(self):
        pillars = {name: pillar(80, detected_capabilities=caps, data_sources={'enhanced_scoring_enabled': False, 'capability_based_scoring': True})
                   for name, caps in zip(PILLARS, [[], ['a'], ['a'] * 3, ['a'] * 5, ['a'] * 5, ['a'] * 5])}
        for data in pillars.values():
            data['data_sources']['capability_based_scoring'] = True

        result = await aggregate(pillars)

        assert result['overall_confidence'] > 0.5

    async def test_the_report_carries_the_architecture_and_a_chat_summary(self):
        result = await aggregate(all_pillars(80, 65, 70, 55, 90, 75))

        assert result['document_analysis'] == ARCHITECTURE
        assert result['assessment_methodology']['total_services_analyzed'] == 2 and result['assessment_methodology']['pillars_assessed'] == 6
        assert '**overall WAFR score of 72.5%**' in result['chat_response'] and '**medium risk level**' in result['chat_response']


class TestInputs:
    async def test_pillar_assessments_can_be_a_json_string(self):
        result = await aggregate(json.dumps(all_pillars(80, 80, 80, 80, 80, 80)))

        assert result['success'] and result['overall_score'] == 80

    async def test_pillar_assessments_can_be_a_list_with_the_pillar_in_each_item(self):
        result = await aggregate([dict(pillar(70), pillar=name) for name in PILLARS])

        assert result['success'] and set(result['pillar_assessments']) == set(PILLARS)

    async def test_architecture_data_can_be_a_json_string(self):
        result = await aggregate(all_pillars(80, 80, 80, 80, 80, 80), json.dumps(ARCHITECTURE))

        assert result['document_analysis'] == ARCHITECTURE

    async def test_short_architecture_data_is_replaced_by_the_cached_analysis(self, monkeypatch):
        monkeypatch.setattr(server, 'get_cached_architecture_data', AsyncMock(return_value=ARCHITECTURE))

        result = await aggregate(all_pillars(80, 80, 80, 80, 80, 80), {'only': 'a little'})

        assert result['document_analysis'] == ARCHITECTURE

    async def test_text_that_is_not_json_is_refused(self):
        result = await aggregate('not json')

        assert result['success'] is False and 'could not parse JSON' in result['error']

    async def test_every_pillar_is_needed(self):
        pillars = all_pillars(80, 80, 80, 80, 80, 80)
        del pillars['security']

        result = await aggregate(pillars)

        assert result['success'] is False and result['error'] == "Missing pillar assessments: ['security']"
        assert result['required_pillars'] == PILLARS

    async def test_a_pillar_without_a_score_is_refused(self):
        pillars = all_pillars(80, 80, 80, 80, 80, 80)
        pillars['reliability'] = {'summary': 'looks fine'}

        result = await aggregate(pillars)

        assert result['success'] is False and "invalid pillar assessment structure for: ['reliability']" in result['error'].lower()
        assert 'assess_pillar_compliance' in result['message']


class TestPillarAssessment:
    @pytest.fixture(autouse=True)
    def offline_wafr_api(self, monkeypatch):
        # Both the tool's own client and the question framework's client would otherwise call the
        # Well-Architected API and retry for many seconds.
        client = AsyncMock()
        client.get_lens_questions.side_effect = RuntimeError('offline')
        monkeypatch.setattr(server, 'wafr_client', client)
        monkeypatch.setattr(WellArchitectedToolClient, 'get_lens_questions', AsyncMock(side_effect=RuntimeError('offline')))

    @staticmethod
    def architecture(*services, patterns=()):
        return {'identified_services': [{'item': f'**{s}**'} for s in services], 'architectural_patterns': [{'item': f'**{p}**'} for p in patterns],
                'a': 1, 'b': 2, 'c': 3, 'd': 4, 'e': 5}

    async def assess(self, pillar_name, *services):
        return await server.assess_pillar_compliance(pillar=pillar_name, architecture_data=self.architecture(*services), live_aws_data=None, chat_id=None)

    async def test_the_result_explains_the_score(self):
        result = await self.assess('security', 'AWS KMS', 'AWS WAF')

        assert result['success'] is True and result['pillar'] == 'security'
        assert {'baseline_score', 'capability_contributions', 'confidence_level'} <= set(result['score_breakdown'])
        assert result['data_sources']['capability_based_scoring'] is True
        assert result['scoring_methodology']['services_analyzed'] == 2

    async def test_more_security_services_score_higher(self):
        bare = await self.assess('security', 'Amazon EC2')
        protected = await self.assess('security', 'AWS KMS', 'AWS WAF', 'Amazon GuardDuty', 'AWS CloudTrail', 'AWS IAM', 'Amazon VPC', 'AWS Shield', 'AWS Config')

        assert protected['score'] > bare['score'] + 20
        assert protected['risk_level'] == 'Low Risk' and bare['risk_level'] == 'High Risk'
        assert len(protected['detected_capabilities']) > len(bare['detected_capabilities'])

    @pytest.mark.parametrize('score,level', [(100, 'Low Risk'), (80, 'Low Risk'), (79.9, 'Medium Risk'), (60, 'Medium Risk'), (59.9, 'High Risk')])
    def test_pillar_risk_levels(self, score, level):
        assert server._calculate_risk_level(score) == level

    async def test_at_most_five_recommendations_each_with_a_priority(self):
        result = await self.assess('reliability', 'Amazon EC2')

        assert 1 <= len(result['recommendations']) <= 5
        assert all({'title', 'priority', 'description'} <= set(r) for r in result['recommendations'])

    async def test_the_assessment_is_cached_for_the_chat(self, monkeypatch):
        cache = AsyncMock()
        monkeypatch.setattr(server, 'cache_pillar_assessment', cache)

        result = await server.assess_pillar_compliance(pillar='security', architecture_data=self.architecture('AWS KMS'), live_aws_data=None, chat_id='c1')

        cache.assert_awaited_once()
        assert cache.await_args.args[:2] == ('c1', 'security') and cache.await_args.args[2] == result

    async def test_formatted_service_names_are_cleaned_and_notes_are_ignored(self):
        result = await self.assess('security', 'AWS KMS - key management', 'Configuration: encryption enabled: yes', 'Amazon VPC (VPC) with subnets and many other words')

        assert result['scoring_methodology']['services_analyzed'] == 1


class TestArchitectureAnalysis:
    @pytest.fixture
    def engine(self, monkeypatch):
        engine = AsyncMock()
        engine.analyze_documents.return_value = {'success': True, 'identified_services': [{'item': '**AWS Lambda** compute'}],
                                                 'architectural_patterns': [{'item': '**Serverless** pattern'}]}
        monkeypatch.setattr(server, 'analysis_engine', engine)
        return engine

    async def test_document_types_come_from_the_file_names(self, engine):
        docs = ['s3://b/c1/uploads/arch.PNG', 's3://b/c1/uploads/notes.md', 's3://b/c1/uploads/plan.docx?versionId=3', 's3://b/c1/uploads/photo.jpg', 's3://b/c1/uploads/noext']

        result = await server.analyze_architecture_documents(documents=docs, document_types=None, chat_id=None)

        engine.analyze_documents.assert_awaited_once_with(docs, ['png', 'txt', 'docx', 'jpeg', 'pdf'])
        assert result['success'] is True and result['processing_metadata']['document_count'] == 5
        assert result['correlation_id']

    async def test_without_documents_it_says_so(self):
        result = await server.analyze_architecture_documents(documents=[], document_types=None, chat_id=None)

        assert result['success'] is False and result['error'] == 'No documents provided for analysis'
        assert result['identified_services'] == []

    async def test_documents_are_fetched_for_the_chat_when_none_are_given(self, engine, monkeypatch):
        fetch = AsyncMock(return_value={'documents': ['s3://b/c1/uploads/a.pdf'], 'document_types': ['pdf']})
        monkeypatch.setattr(server, '_fetch_documents_from_backend', fetch)

        await server.analyze_architecture_documents(documents=[], document_types=None, chat_id='c1')

        fetch.assert_awaited_once_with('c1')
        engine.analyze_documents.assert_awaited_once_with(['s3://b/c1/uploads/a.pdf'], ['pdf'])

    async def test_an_engine_failure_lets_the_assessment_continue(self, engine):
        engine.analyze_documents.side_effect = RuntimeError('model unavailable')

        result = await server.analyze_architecture_documents(documents=['s3://b/c1/uploads/a.pdf'], document_types=None, chat_id=None)

        assert result['processing_metadata']['error_type'] == 'unexpected_error'
        assert result['stage_aware'] is False


class TestStageToolsAreStubs:
    async def test_stage_tracking_reports_it_is_unavailable(self):
        for result in (await server.get_conversation_stage_status(chat_id='c1'),
                       await server.transition_conversation_stage(chat_id='c1', target_stage='SOLUTION_PROPOSED', context_data={}),
                       await server.get_stage_requirements(chat_id='c1', stage=None)):
            assert result['success'] is False and 'not available' in result['error']


class TestProfessionalReport:
    async def report(self, **overrides):
        args = dict(chat_id='c1', assessment_results=await aggregate(all_pillars(80, 65, 70, 55, 90, 75)), format='docx',
                    include_sections=['all'], enhanced_report=True, validation=True)
        args.update(overrides)
        return await server.generate_professional_report(**args)

    async def test_the_report_is_stored_in_the_chat_folder(self, s3):
        result = await self.report()

        assert result['status'] == 'success' and (result['s3_bucket'], result['s3_key']) == (BUCKET, 'c1/wafr/wafr_assessment.docx')
        assert result['metadata_key'] == 'c1/wafr/wafr_assessment.metadata.json'
        stored = s3.get_object(Bucket=BUCKET, Key='c1/wafr/wafr_assessment.docx')
        assert stored['VersionId'] == result['s3_file_version_id'] and result['file_size'] == stored['ContentLength']
        assert s3.head_object(Bucket=BUCKET, Key='c1/wafr/wafr_assessment.metadata.json')

    async def test_the_stored_file_is_a_word_document_about_this_assessment(self, s3):
        await self.report()

        body = s3.get_object(Bucket=BUCKET, Key='c1/wafr/wafr_assessment.docx')['Body'].read()
        document = Document(io.BytesIO(body))
        text = '\n'.join(p.text for p in document.paragraphs) + '\n'.join(c.text for t in document.tables for r in t.rows for c in r.cells)
        assert len(document.paragraphs) > 20
        assert 'Well-Architected' in text and 'Security' in text and '72.5' in text

    async def test_a_second_report_is_a_new_version(self, s3):
        first = await self.report()
        second = await self.report()

        assert first['s3_file_version_id'] != second['s3_file_version_id']

    async def test_text_that_is_not_json_is_refused(self, s3):
        result = await self.report(assessment_results='not json')

        assert result['status'] == 'error' and 'could not parse JSON' in result['error']
        assert 'Contents' not in s3.list_objects_v2(Bucket=BUCKET)
