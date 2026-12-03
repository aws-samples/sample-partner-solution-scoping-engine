"""Tests for the AWS documentation tools and the alternatives search, with the HTTP layer replaced by httpx.MockTransport."""

import httpx
import pytest

from awslabs.aws_service_validation_mcp_server import server

REAL_CLIENT = httpx.AsyncClient


@pytest.fixture
def web(monkeypatch):
    """Answer every request the tool makes with `handler`, and record them."""
    seen = []

    def install(handler):
        def respond(request):
            seen.append(request)
            return handler(request)

        monkeypatch.setattr(server, 'AsyncClient', lambda **kwargs: REAL_CLIENT(transport=httpx.MockTransport(respond), **kwargs))
        return seen
    return install


SEARCH_RESULT = {'suggestions': [
    {'textExcerptSuggestion': {'link': 'https://docs.aws.amazon.com/lambda/latest/dg/welcome.html', 'title': 'What is Lambda?',
                               'metadata': {'seo_abstract': 'Lambda runs code.'}}},
    {'textExcerptSuggestion': {'link': 'https://docs.aws.amazon.com/s3/', 'title': 'S3', 'summary': 'Object storage'}},
    {'textExcerptSuggestion': {'link': 'https://docs.aws.amazon.com/ec2/', 'title': 'EC2', 'suggestionBody': 'Virtual servers'}},
    {'other': 'ignored'},
]}


class TestSearchDocumentation:
    async def test_results_are_ranked_with_their_context(self, web):
        seen = web(lambda request: httpx.Response(200, json=SEARCH_RESULT))

        results = await server.search_aws_documentation('lambda', 10, None)

        assert results == [
            {'rank_order': 1, 'url': 'https://docs.aws.amazon.com/lambda/latest/dg/welcome.html', 'title': 'What is Lambda?', 'context': 'Lambda runs code.'},
            {'rank_order': 2, 'url': 'https://docs.aws.amazon.com/s3/', 'title': 'S3', 'context': 'Object storage'},
            {'rank_order': 3, 'url': 'https://docs.aws.amazon.com/ec2/', 'title': 'EC2', 'context': 'Virtual servers'},
        ]
        body = seen[0].read()
        assert seen[0].method == 'POST' and b'"input":"lambda"' in body.replace(b' ', b'') and b'docs.aws.amazon.com' in body
        assert seen[0].headers['user-agent'] == 'AWS-Service-Validation-MCP-Server/1.0'

    async def test_the_limit_caps_the_results(self, web):
        web(lambda request: httpx.Response(200, json=SEARCH_RESULT))

        assert len(await server.search_aws_documentation('lambda', 2, None)) == 2

    async def test_a_response_without_suggestions_gives_no_results(self, web):
        web(lambda request: httpx.Response(200, json={}))

        assert await server.search_aws_documentation('lambda', 10, None) == []

    async def test_an_http_error_comes_back_as_a_single_result(self, web):
        web(lambda request: httpx.Response(503))

        assert await server.search_aws_documentation('lambda', 10, None) == [
            {'rank_order': 1, 'url': '', 'title': 'Error searching AWS docs - status code 503', 'context': None}]

    async def test_a_connection_failure_comes_back_as_a_single_result(self, web):
        def refuse(request):
            raise httpx.ConnectError('no route')

        web(refuse)

        result = await server.search_aws_documentation('lambda', 10, None)

        assert result[0]['title'] == 'Error searching AWS docs: no route' and result[0]['url'] == ''


class TestReadDocumentation:
    PAGE = ('<html><head><style>p {color: red}</style><script>alert(1)</script></head>'
            '<body><h1>Lambda</h1>\n<p>Runs   your code.</p>\n<p>Scales   automatically.</p></body></html>')

    async def test_a_page_becomes_plain_text_without_scripts_or_styles(self, web):
        seen = web(lambda request: httpx.Response(200, text=self.PAGE))

        text = await server.read_aws_documentation('https://docs.aws.amazon.com/lambda/latest/dg/welcome.html', 5000, 0, None)

        assert text == 'Lambda Runs your code. Scales automatically.'
        assert str(seen[0].url) == 'https://docs.aws.amazon.com/lambda/latest/dg/welcome.html'

    async def test_long_pages_are_cut_and_can_be_read_from_an_offset(self, web):
        web(lambda request: httpx.Response(200, text='<p>' + 'abcdefghij' * 10 + '</p>'))

        first = await server.read_aws_documentation('https://docs.aws.amazon.com/x.html', 25, 0, None)
        later = await server.read_aws_documentation('https://docs.aws.amazon.com/x.html', 25, 90, None)

        assert first == 'abcdefghij' * 2 + 'abcde' + '... [truncated]'
        assert later == 'abcdefghij'

    @pytest.mark.parametrize('url,message', [
        ('https://example.com/page.html', 'URL must be from the docs.aws.amazon.com domain'),
        ('https://docs.aws.amazon.com.evil.example/page.html', 'URL must be from the docs.aws.amazon.com domain'),
        ('ftp://docs.aws.amazon.com/page.html', 'URL must be from the docs.aws.amazon.com domain'),
        ('https://docs.aws.amazon.com/page', 'URL must end with .html'),
    ])
    async def test_only_documentation_pages_are_fetched(self, web, url, message):
        seen = web(lambda request: httpx.Response(200, text='x'))

        with pytest.raises(ValueError, match=message):
            await server.read_aws_documentation(url, 5000, 0, None)

        assert seen == []

    async def test_errors_come_back_as_text(self, web):
        web(lambda request: httpx.Response(404))
        assert await server.read_aws_documentation('https://docs.aws.amazon.com/x.html', 5000, 0, None) == 'Error reading AWS docs - status code 404'

        def refuse(request):
            raise httpx.ConnectError('no route')

        web(refuse)
        assert await server.read_aws_documentation('https://docs.aws.amazon.com/x.html', 5000, 0, None) == 'Error reading AWS docs: no route'


class TestAlternativesSearch:
    async def test_links_to_aws_services_are_suggested(self, web):
        page = ('<a href="/aws-services/mediaconnect/">AWS Elemental MediaConnect</a><a href="/products/foo">Foo Product</a>'
                '<a href="/products/x">x</a><a href="/other">Other page</a>')
        seen = web(lambda request: httpx.Response(200, text=page))

        result = await server.search_aws_for_alternatives('flow')

        assert result == 'Found potential alternatives: AWS Elemental MediaConnect, Foo Product'
        assert 'searchQuery=flow+AWS+service' in str(seen[0].url)

    async def test_without_matches_it_points_to_the_search_tool(self, web):
        seen = web(lambda request: httpx.Response(200, text='<a href="/other">Other page</a>'))

        result = await server.search_aws_for_alternatives('flow')

        assert result == "Use search_aws_documentation tool to search for 'flow'" and len(seen) == 3

    async def test_failed_requests_are_skipped(self, web):
        def refuse(request):
            raise httpx.ConnectError('no route')

        seen = web(refuse)

        assert (await server.search_aws_for_alternatives('flow')).startswith('Use search_aws_documentation')
        assert len(seen) == 3
