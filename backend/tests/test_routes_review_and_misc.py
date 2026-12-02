"""Route tests for sa_review_routes, wafr_routes, nova_act_routes and small endpoints."""

from unittest.mock import AsyncMock, patch

import pytest

from backend.models import chat
from backend.models.support_relationship import add_support_member

ALICE = 'alice@example.com'
CAROL = 'carol@example.com'
SELLER = ['sera_sales_person']
SA = ['sera_solutions_architect']
REMOTE = {'REMOTE_ADDR': '10.0.1.25'}


@pytest.fixture
def call(client, as_user):
    def _call(method, path, user=ALICE, groups=SELLER, **kwargs):
        return client.open(path, method=method, headers=as_user(user, groups), environ_base=REMOTE, **kwargs)
    return _call


@pytest.fixture
def emails():
    with patch('backend.routes.sa_review_routes.NotificationService') as service, \
         patch('backend.services.notification_service.NotificationService.send_review_ready_notification') as ready:
        yield service, ready


@pytest.fixture
def alice_chat(aws, emails):
    chat.save_chat({'chat_id': 'c1', 'user_id': ALICE, 'assistant_persona': 'aws_solutions_assistant',
                    'customer_persona': 'partner', 'interaction_method': 'chat', 'timestamp': 't1',
                    'stage': 'SOLUTION_PROPOSED', 'created_at': 't1', 'updated_at': 't1', 'chat_name': 'Acme'})
    add_support_member(ALICE, CAROL)


def last_message(chat_id):
    return chat.get_chat_by_chat_id(chat_id)['messages'][-1]['M']['content']['S']


# ---------------------------------------------------------------------------
# SA review lifecycle through the API
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures('alice_chat')
class TestReviewRequests:
    def test_request_sets_status_adds_message_and_emails_the_support_team(self, call, emails):
        response = call('POST', '/api/sa-review/request', json={'chat_id': 'c1', 'comment': 'Please check <b>RTO</b>'})

        body = response.get_json()
        assert body['success'] is True and body['status'] == 'requested'
        assert body['system_message'] == 'Review requested from Solutions Architect - Comment: Please check &lt;b&gt;RTO&lt;/b&gt;'
        assert chat.get_chat_by_chat_id('c1')['review_status'] == 'requested'
        assert last_message('c1') == body['system_message']
        emails[0].send_sa_review_notification.assert_called_once_with(
            chat_id='c1', chat_name='Acme', user_email=ALICE, sa_emails=[CAROL])

    def test_request_needs_a_chat_id(self, call):
        assert call('POST', '/api/sa-review/request', json={}).status_code == 400

    def test_comments_are_limited_to_2000_characters(self, call):
        body = call('POST', '/api/sa-review/request', json={'chat_id': 'c1', 'comment': 'x' * 5000}).get_json()
        assert body['system_message'] == 'Review requested from Solutions Architect - Comment: ' + 'x' * 2000

    def test_cancel_a_requested_review(self, call):
        call('POST', '/api/sa-review/request', json={'chat_id': 'c1'})

        body = call('POST', '/api/sa-review/cancel-request', json={'chat_id': 'c1', 'comment': 'not needed'}).get_json()

        assert body['success'] is True
        assert body['system_message'] == 'Review request cancelled - Comment: not needed'
        assert chat.get_chat_by_chat_id('c1')['review_status'] == 'cancelled'

    def test_cancel_an_in_progress_review(self, call):
        call('POST', '/api/sa-review/request', json={'chat_id': 'c1'})
        call('POST', '/api/sa-review/start/c1', user=CAROL, groups=SA)

        body = call('POST', '/api/sa-review/cancel-request', json={'chat_id': 'c1'}).get_json()

        assert body['system_message'] == f'Solutions Architect review ended. Cancelled by {ALICE}'

    def test_cancel_needs_an_active_request(self, call):
        response = call('POST', '/api/sa-review/cancel-request', json={'chat_id': 'c1'})
        assert response.status_code == 400
        assert call('POST', '/api/sa-review/cancel-request', json={}).status_code == 400


@pytest.mark.usefixtures('alice_chat')
class TestReviewWork:
    @pytest.fixture
    def copy_id(self, call):
        call('POST', '/api/sa-review/request', json={'chat_id': 'c1'})
        body = call('POST', '/api/sa-review/start/c1', user=CAROL, groups=SA).get_json()
        assert body['action'] == 'new_copy'
        return body['sa_copy_chat_id']

    def test_starting_again_returns_the_same_copy(self, call, copy_id):
        body = call('POST', '/api/sa-review/start/c1', user=CAROL, groups=SA).get_json()
        assert (body['sa_copy_chat_id'], body['action']) == (copy_id, 'existing_copy')

    def test_only_solutions_architects_can_start_a_review(self, call):
        # Carol is on Alice's support team, but without the SA group she can't start a review.
        call('POST', '/api/sa-review/request', json={'chat_id': 'c1'})

        response = call('POST', '/api/sa-review/start/c1', user=CAROL, groups=SELLER)

        assert response.status_code == 404
        assert chat.get_chat_by_chat_id('c1')['review_status'] == 'requested'

    def test_preview_lists_the_latest_document_of_each_type(self, call, copy_id):
        chat.update_chat_document(copy_id, 'old', {'document_type': 'sow_document', 's3_key': f'{copy_id}/SOW_v1.docx',
                                                   'created_timestamp': '2026-01-01T00:00:00'})
        chat.update_chat_document(copy_id, 'new', {'document_type': 'sow_document', 's3_key': f'{copy_id}/SOW_v2.docx',
                                                   'created_timestamp': '2026-01-02T00:00:00'})
        chat.update_chat_document(copy_id, 'cfn-a', {'document_type': 'cloudformation_template', 'original_filename': 'vpc.yaml',
                                                     'created_timestamp': '2026-01-01T00:00:00'})

        body = call('GET', f'/api/sa-review/preview-approval/{copy_id}', user=CAROL, groups=SA).get_json()

        by_id = {d['doc_id']: d for d in body['documents']}
        assert set(by_id) == {'new', 'cfn-a'} and body['count'] == 2
        assert by_id['new']['display_name'] == 'SOW Document' and by_id['new']['reference'] == '[document_ref:new:SOW Document]'
        assert by_id['cfn-a']['display_name'] == 'CFN: vpc.yaml'

    @pytest.mark.parametrize('body,error', [
        ({'sa_copy_chat_id': 'x'}, 'action is required'),
        ({'action': 'mark_ready'}, 'sa_copy_chat_id is required'),
        ({'action': 'celebrate', 'sa_copy_chat_id': 'x'}, 'Unknown action: celebrate'),
    ])
    def test_action_validation(self, call, body, error):
        response = call('POST', '/api/sa-review/actions', user=CAROL, groups=SA, json=body)
        assert response.status_code == 400 and response.get_json()['error'] == error

    def test_ready_notify_merge(self, call, copy_id, emails):
        response = call('POST', '/api/sa-review/actions', user=CAROL, groups=SA,
                        json={'action': 'mark_ready', 'sa_copy_chat_id': copy_id, 'comment': 'Use Multi-AZ'})
        assert response.get_json()['result']['status'] == 'ready_for_user'
        emails[1].assert_called_once()

        notification = call('GET', '/api/sa-review/notification/c1').get_json()['notification']
        assert notification['notification_type'] == 'changes_ready' and notification['sa_copy_chat_id'] == copy_id

        merged = call('POST', '/api/sa-review/merge', json={'chat_id': 'c1'}).get_json()
        assert merged['success'] is True and merged['merge_result']['status'] == 'merged'
        assert chat.get_chat_by_chat_id('c1')['review_status'] == 'merged'

    def test_merge_and_dismiss_need_a_chat_id(self, call, copy_id):
        assert call('POST', '/api/sa-review/merge', json={}).status_code == 400
        assert call('POST', '/api/sa-review/dismiss', json={}).status_code == 400

    def test_dismiss(self, call, copy_id):
        call('POST', '/api/sa-review/actions', user=CAROL, groups=SA, json={'action': 'mark_ready', 'sa_copy_chat_id': copy_id})

        body = call('POST', '/api/sa-review/dismiss', json={'chat_id': 'c1'}).get_json()

        assert body['success'] is True
        assert chat.get_chat_by_chat_id('c1')['review_status'] == 'dismissed'


# ---------------------------------------------------------------------------
# WAFR
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures('alice_chat')
class TestWAFR:
    @pytest.mark.parametrize('body,error', [
        ({'assessment_results': {'x': 1}}, 'chat_id is required'),
        ({'chat_id': 'c1'}, 'assessment_results is required'),
    ])
    def test_validation(self, call, body, error):
        response = call('POST', '/api/wafr/enhance-report-content', json=body)
        assert response.status_code == 400 and response.get_json()['error'] == error

    def test_no_body(self, call):
        assert call('POST', '/api/wafr/enhance-report-content', data='null', content_type='application/json').status_code == 400

    def test_unknown_chat(self, call):
        response = call('POST', '/api/wafr/enhance-report-content', json={'chat_id': 'nope', 'assessment_results': {'a': 1}})
        assert response.status_code == 404

    def test_other_users_get_403(self, call):
        response = call('POST', '/api/wafr/enhance-report-content', user='bob@example.com',
                        json={'chat_id': 'c1', 'assessment_results': {'a': 1}})
        assert response.status_code == 403

    def test_owner_gets_enhanced_content(self, call):
        result = {'status': 'success', 'executive_summary': 'Strong security posture'}
        with patch('backend.services.bedrock_service.BedrockService.wafr_generate_report_content',
                   new=AsyncMock(return_value=result)) as generate:
            response = call('POST', '/api/wafr/enhance-report-content',
                            json={'chat_id': 'c1', 'assessment_results': {'security': 80}, 'architecture_data': {'s': 1}})

        assert response.get_json() == result
        generate.assert_awaited_once_with(chat_id='c1', assessment_results={'security': 80}, architecture_data={'s': 1})

    def test_health(self, call, test_config):
        body = call('GET', '/api/wafr/wafr/health').get_json()
        assert body['status'] == 'healthy' and body['bedrock_model'] == test_config['BEDROCK_MODEL_ID']


# ---------------------------------------------------------------------------
# Nova Act
# ---------------------------------------------------------------------------

NOVA = {'chat_id': 'c1', 'instructions': {'actions': [{'action': 'click'}]}}


@pytest.mark.usefixtures('alice_chat')
class TestNovaAct:
    @pytest.fixture(autouse=True)
    def no_browser(self):
        with patch('backend.routes.nova_act_routes._execute_nova_act_sync') as run:
            yield run

    @pytest.mark.parametrize('body,error', [
        ({'chat_id': 'c1'}, 'instructions required'),
        ({'chat_id': 'c1', 'instructions': {'actions': []}}, 'No actions found in instructions'),
        ({'instructions': {'actions': [{'a': 1}]}}, 'chat_id required'),
    ])
    def test_validation(self, call, body, error):
        response = call('POST', '/api/nova/execute', json=body)
        assert response.status_code == 400 and response.get_json()['error'] == error

    def test_unknown_chat(self, call):
        assert call('POST', '/api/nova/execute', json={**NOVA, 'chat_id': 'nope'}).status_code == 404

    def test_starts_a_job_and_records_it(self, call, no_browser):
        response = call('POST', '/api/nova/execute', json=NOVA)
        body = response.get_json()
        response.close()

        assert body['status'] == 'started' and body['chat_id'] == 'c1'
        job = chat.get_chat_document('c1', body['job_id'])
        assert job['status'] == 'pending' and job['document_type'] == 'calculator_link' and job['actions_total'] == 1
        no_browser.assert_called_once_with(body['job_id'], 'c1', NOVA['instructions'])

    def test_localhost_calls_skip_login(self, client, no_browser):
        response = client.post('/api/nova/execute', json=NOVA, environ_base={'REMOTE_ADDR': '127.0.0.1'})
        assert response.status_code == 200
        response.close()

    def test_status(self, call):
        chat.update_chat_document('c1', 'job-1', {'document_type': 'calculator_link', 'status': 'running',
                                                  'progress': 'Step 2 of 5'})
        body = call('GET', '/api/nova/status/job-1?chat_id=c1').get_json()
        assert body['status'] == 'running' and body['job_id'] == 'job-1'

    def test_status_validation(self, call):
        assert call('GET', '/api/nova/status/job-1').status_code == 400
        assert call('GET', '/api/nova/status/job-1?chat_id=nope').status_code == 404
        assert call('GET', '/api/nova/status/missing?chat_id=c1').status_code == 404


# ---------------------------------------------------------------------------
# Small endpoints
# ---------------------------------------------------------------------------

def test_persona_health(client):
    assert client.get('/api/health').status_code == 200


@pytest.mark.parametrize('groups,is_sa', [(SELLER, False), (SA, True), (['sera_sa_manager'], True)])
def test_is_sa(call, aws, groups, is_sa):
    assert call('GET', '/api/user/is-sa', groups=groups).get_json() == {'is_sa': is_sa}
