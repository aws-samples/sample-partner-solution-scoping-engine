"""Tests for template rendering and for the DOCX and PDF generators."""

import base64
import io
import re
from datetime import datetime

import pytest
from docx import Document

from awslabs.sow_generator_mcp_server.docx_generator import (
    extract_images_from_html,
    extract_table_data,
    generate_sow_docx,
    html_to_text,
    strip_css_and_scripts,
)
from awslabs.sow_generator_mcp_server.pdf_generator import generate_sow_pdf, strip_html_tags
from awslabs.sow_generator_mcp_server.template_engine import (
    create_jinja_env,
    render_appendices_section,
    render_sow_template_simple,
)

# A 1x1 transparent PNG.
PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==')

PERSONNEL = [
    {'role': 'Solutions Architect', 'name': 'Carol', 'responsibility': 'Design the platform', 'hours_per_sprint': 38,
     'total_sprints': 3, 'total_hours': 114, 'hourly_rate': 190.0, 'cost_per_sprint': 7220.0, 'total_cost': 21660.0},
    {'role': 'DevOps Engineer', 'name': 'Dev', 'responsibility': 'CI/CD', 'hours_per_sprint': 30,
     'total_sprints': 3, 'total_hours': 90, 'hourly_rate': 180.0, 'cost_per_sprint': 5400.0, 'total_cost': 16200.0},
]


def sow_data(template_type='standard_migration', **overrides):
    data = {
        'chat_id': 'c1', 'customer_name': 'Acme <Corp>', 'partner_name': 'Globex', 'project_title': 'Platform migration',
        'project_description': 'A platform', 'executive_summary': 'Move the platform to AWS.', 'project_objective': 'Reduce cost.',
        'template_type': template_type, 'effective_date': datetime(2026, 3, 5), 'personnel': PERSONNEL,
        'deliverables': [{'name': 'Design document', 'description': 'The target architecture'}],
        'assumptions': ['Access is provided on day one'], 'exclusions': ['Application refactoring'],
        'project_timeline': [{'name': 'Discovery', 'duration': 'weeks 1-2', 'description': 'Interviews and assessment'}],
        'terms_and_conditions': {'payment_and_execution': 'Net 30', 'liability_and_confidentiality': 'Mutual NDA'},
        'total_per_sprint': 12620.0, 'total_project_team_costs': 37860.0, 'total_sprints': 3,
        'project_duration_weeks': 6, 'sprint_duration_weeks': 2, 'appendices': {},
    }
    data.update(overrides)
    return data


class TestTemplates:
    @pytest.mark.parametrize('template_type', ['standard_migration', 'aws_modernization'])
    async def test_a_template_includes_the_customer_partner_people_and_plan(self, template_type):
        html = await render_sow_template_simple(sow_data(template_type))

        for text in ('Globex', 'Platform migration', 'Move the platform to AWS.', 'Carol', 'Solutions Architect', 'Design document',
                     'Access is provided on day one', 'Application refactoring', 'Discovery', 'weeks 1-2'):
            assert text in html
        assert re.search(r'Date:</strong> [A-Z][a-z]+ \d{2}, \d{4}', html)

    async def test_values_from_the_model_are_html_escaped(self):
        html = await render_sow_template_simple(sow_data(customer_name='<script>alert(1)</script>'))

        assert '<script>alert(1)</script>' not in html and '&lt;script&gt;alert(1)&lt;/script&gt;' in html

    def test_the_formatting_filters(self):
        env = create_jinja_env()

        assert env.filters['currency'](1234.5) == '$1,234.50'
        assert env.filters['date_format'](datetime(2026, 3, 5)) == 'March 05, 2026'
        assert env.filters['month_year'](datetime(2026, 3, 5)) == 'March 2026'
        assert env.filters['date_format'](None) == ''


class TestAppendices:
    async def test_no_content_means_no_appendices(self):
        assert await render_appendices_section({}) == ''
        assert await render_appendices_section({'diagram': {'title': 'D', 'description': 'd', 'content': None}}) == ''

    async def test_the_diagram_is_embedded_as_an_image(self):
        html = await render_appendices_section({'diagram': {'title': 'Architecture Diagram', 'description': 'The design', 'content': PNG}})

        assert 'Appendix A: Architecture Diagram' in html
        assert f'data:image/png;base64,{base64.b64encode(PNG).decode()}' in html

    async def test_appendices_are_lettered_in_order(self):
        html = await render_appendices_section({
            'diagram': {'title': 'Diagram', 'description': 'd', 'content': PNG},
            'pricing_report': {'title': 'Costs', 'description': 'p', 'content': '# Costs\n\n| a | b |\n|---|---|\n| 1 | 2 |\n'},
            'funding_document': {'title': 'Funding', 'description': 'f', 'content': '# Funding\n\nSome text'},
        })

        assert html.index('Appendix A: Diagram') < html.index('Appendix B: Costs') < html.index('Appendix C: Funding')
        assert '<table>' in html

    async def test_appendices_are_added_before_the_end_of_the_page(self):
        data = sow_data(appendices={'pricing_report': {'title': 'Costs', 'description': 'p', 'content': '# Costs'}})

        html = await render_sow_template_simple(data)

        assert html.index('Appendix A: Costs') < html.index('</body>')


class TestHtmlHelpers:
    def test_css_and_scripts_are_removed(self):
        html = '<style>p {color: red}</style><p style="color: blue">Hi</p><script>alert(1)</script><style type="x">@page { size: A4 }</style>'

        assert strip_css_and_scripts(html) == '<p>Hi</p>'

    def test_html_becomes_plain_text(self):
        html = '<h2>Scope</h2><p>Move <strong>everything</strong> &amp; more</p><ul><li>One</li><li>Two</li></ul>'

        assert html_to_text(html) == 'Scope\nMove everything & more\n\n• One\n• Two'

    def test_table_rows_are_extracted(self):
        table = '<table><tr><th>Role</th><th>Hours</th></tr><tr><td>Architect</td><td>114</td></tr></table>'

        assert extract_table_data(table) == [['Role', 'Hours'], ['Architect', '114']]

    def test_embedded_images_are_decoded(self):
        html = f'<p>x</p><img src="data:image/png;base64,{base64.b64encode(PNG).decode()}" />'

        images = extract_images_from_html(html)

        assert [(i['format'], i['data']) for i in images] == [('png', PNG)]

    def test_pdf_text_is_cleaned(self):
        assert strip_html_tags('<p>Hello &amp; goodbye</p><ul><li>One</li></ul>') == 'Hello & goodbye\n• One'


class TestDocx:
    async def test_the_document_has_the_title_headings_and_tables(self, tmp_path):
        html = await render_sow_template_simple(sow_data())
        target = tmp_path / 'sow.docx'

        assert await generate_sow_docx(html, str(target)) == str(target)

        document = Document(str(target))
        headings = [p.text for p in document.paragraphs if p.style.name.startswith('Heading') or p.style.name == 'Title']
        assert headings[0] == 'Statement of Work'
        assert len(headings) > 3
        text = '\n'.join(p.text for p in document.paragraphs) + '\n'.join(c.text for t in document.tables for r in t.rows for c in r.cells)
        assert 'Acme <Corp>' in text and 'Carol' in text and 'Design document' in text
        assert document.tables, 'the personnel and cost tables are kept'

    async def test_the_margins_are_one_inch(self, tmp_path):
        target = tmp_path / 'sow.docx'
        await generate_sow_docx('<h1>Scope</h1><p>Text</p>', str(target))

        section = Document(str(target)).sections[0]

        assert section.left_margin.inches == section.top_margin.inches == 1.0

    async def test_the_diagram_appendix_embeds_the_image(self, tmp_path):
        appendices = {'diagram': {'title': 'Architecture Diagram', 'description': 'The design', 'content': PNG}}
        html = await render_sow_template_simple(sow_data(appendices=appendices))
        target = tmp_path / 'sow.docx'

        await generate_sow_docx(html, str(target))

        document = Document(str(target))
        assert len(document.inline_shapes) == 1
        assert 'Appendices' in [p.text for p in document.paragraphs]
        assert 'Appendix A: Architecture Diagram' in [p.text for p in document.paragraphs]

    async def test_the_output_is_a_zip_container(self, tmp_path):
        target = tmp_path / 'sow.docx'
        await generate_sow_docx('<h1>Scope</h1><p>Text</p>', str(target))

        assert io.BytesIO(target.read_bytes()).read(2) == b'PK'


class TestPdf:
    async def test_a_pdf_is_written(self, tmp_path):
        target = tmp_path / 'sow.pdf'

        await generate_sow_pdf('<h1>Scope</h1><p>Move the platform.</p>', str(target))

        assert target.read_bytes().startswith(b'%PDF-')
