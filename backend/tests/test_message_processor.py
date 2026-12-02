"""Tests for persona message enhancers and the tool registry."""

import pytest

from backend.services import tool_registry
from backend.services.message_processor import (
    APNFundingEnhancer,
    AWSSolutionsEnhancer,
    DefaultEnhancer,
    MessageProcessor,
    WAFREnhancer,
)


def uploaded(name, classification=None, version='v1', url=None):
    return {'original_display_filename': name, 's3_url': url or f's3://bucket/chat/uploads/{name}',
            'version_id': version, 'document_classification': classification}


# ---------------------------------------------------------------------------
# MessageProcessor
# ---------------------------------------------------------------------------

def test_message_without_files_is_unchanged():
    assert MessageProcessor.process_user_message_with_files('hello', None, [], {}, 'aws_solutions_assistant') == 'hello'


@pytest.mark.parametrize('persona,enhancer', [
    ('apn_funding_assistant', APNFundingEnhancer),
    ('aws_solutions_assistant', AWSSolutionsEnhancer),
    ('aws_well_architected_framework_assistant', WAFREnhancer),
    ('aws_step_assistant', DefaultEnhancer),
    ('unknown', DefaultEnhancer),
])
def test_persona_enhancer_selection(persona, enhancer):
    assert type(MessageProcessor._get_persona_enhancer(persona)) is enhancer


# ---------------------------------------------------------------------------
# File links
# ---------------------------------------------------------------------------

def test_images_are_inline_and_other_files_are_links():
    links = DefaultEnhancer()._create_file_links([uploaded('arch.PNG'), uploaded('notes.pdf', version='v2')])
    assert links == [
        '![arch.PNG](s3://bucket/chat/uploads/arch.PNG?versionId=v1)',
        '[notes.pdf](s3://bucket/chat/uploads/notes.pdf?versionId=v2)',
    ]


def test_files_without_name_or_url_are_left_out():
    files = [{'s3_url': 's3://b/x'}, {'original_display_filename': 'x.pdf'}, uploaded('ok.pdf')]
    assert DefaultEnhancer()._create_file_links(files) == ['[ok.pdf](s3://bucket/chat/uploads/ok.pdf?versionId=v1)']


def test_falls_back_to_original_filename():
    links = DefaultEnhancer()._create_file_links([{'original_filename': 'a.pdf', 's3_url': 's3://b/a.pdf', 'version_id': 'v'}])
    assert links == ['[a.pdf](s3://b/a.pdf?versionId=v)']


# ---------------------------------------------------------------------------
# Enhancers
# ---------------------------------------------------------------------------

def test_default_enhancer():
    files = [uploaded('a.pdf'), uploaded('b.csv')]
    assert DefaultEnhancer().enhance_message('see files', None, files, {}) == (
        'see files\n\n📎 Uploaded 2 file(s): [a.pdf](s3://bucket/chat/uploads/a.pdf?versionId=v1), '
        '[b.csv](s3://bucket/chat/uploads/b.csv?versionId=v1)')


def test_default_enhancer_with_empty_message():
    assert DefaultEnhancer().enhance_message('  ', None, [uploaded('a.pdf')], {}).startswith('📎 Uploaded 1 file(s)')


def test_aws_solutions_enhancer_numbers_files():
    message = AWSSolutionsEnhancer().enhance_message('', None, [uploaded('a.pdf'), uploaded('b.png')], {})
    assert message == ('I have uploaded files for analysis.\n\n**Uploaded Files (2):**\n'
                       '1. [a.pdf](s3://bucket/chat/uploads/a.pdf?versionId=v1)\n'
                       '2. ![b.png](s3://bucket/chat/uploads/b.png?versionId=v1)\n')


def test_wafr_enhancer_lists_architecture_documents():
    message = WAFREnhancer().enhance_message('', None, [uploaded('arch.pdf')], {})
    assert message.startswith('Please perform a comprehensive WAFR assessment')
    assert '**Architecture Documents (1):**\n1. [arch.pdf]' in message


@pytest.mark.parametrize('text,hint', [
    ('Run a WAFR review please', True),
    ('Assess the reliability pillar', True),
    ('hello there', False),
])
def test_wafr_enhancer_without_files_hints_at_auto_fetch(text, hint):
    message = WAFREnhancer().enhance_message(text, None, [], {})
    assert ('analyze_architecture_documents' in message) is hint
    assert message.startswith(text)


class TestAPNFunding:
    files = [
        uploaded('sow.docx', 'sow_document'),
        uploaded('calc.csv', 'pricing_calculator_csv'),
        uploaded('arch.png', 'architecture_diagram'),
        uploaded('extra.pdf', 'technical_document'),
        uploaded('mystery.pdf'),
    ]

    def test_poc_request_lists_documents_by_classification(self):
        message = APNFundingEnhancer().enhance_message('Review my POC', 'poc_funding_review', self.files, {'x': 1})

        assert message.startswith('Review my POC\n\n**POC Funding Documents Uploaded:**\n')
        assert '- SOW Document: [sow.docx](s3://bucket/chat/uploads/sow.docx?versionId=v1)\n' in message
        assert '- Pricing Calculator: [calc.csv](' in message
        assert '- Architecture Diagram: ![arch.png](' in message
        assert '- Technical Document: [extra.pdf](' in message
        assert '- Unknown Document: [mystery.pdf](' in message

    def test_known_classifications_come_first(self):
        message = APNFundingEnhancer().enhance_message('x', 'poc_funding_review', list(reversed(self.files)), {'x': 1})
        order = [message.index(label) for label in ('SOW Document', 'Pricing Calculator', 'Architecture Diagram',
                                                    'Unknown Document')]
        assert order[:3] == sorted(order[:3]) and order[2] < order[3]

    def test_poc_request_without_metadata_asks_for_documents(self):
        message = APNFundingEnhancer().enhance_message('x', 'poc_funding_review', self.files, None)
        assert message == 'x\n\nThis is a POC funding analysis request. Please upload the required documents if you haven\'t already.'

    def test_other_intents_use_the_general_format(self):
        message = APNFundingEnhancer().enhance_message('x', None, [uploaded('a.pdf')], {})
        assert message.startswith('x\n\n📎 Uploaded 1 file(s)')


# ---------------------------------------------------------------------------
# Tool registry
# ---------------------------------------------------------------------------

def test_tools_for_intent():
    assert tool_registry.get_tools_for_intent('poc_funding_review') == ['analyze_poc_funding_request_urls']
    assert tool_registry.get_tools_for_intent('unknown') == []


def test_poc_funding_tools_validation():
    tools = [{'toolSpec': {'name': 'analyze_poc_funding_request_urls'}}, {'toolSpec': {'name': 'other'}}]
    assert tool_registry.validate_poc_funding_tools(tools) is True
    assert tool_registry.validate_poc_funding_tools([{'toolSpec': {'name': 'other'}}, {}]) is False
    assert tool_registry.validate_poc_funding_tools([]) is False
