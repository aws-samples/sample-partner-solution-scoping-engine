"""Tests for the SOW models and the cost calculation tool."""

import json
from datetime import datetime

import pytest
from pydantic import ValidationError

from awslabs.sow_generator_mcp_server import server
from awslabs.sow_generator_mcp_server.models import (
    LaborRates,
    ProjectCosts,
    ProjectPersonnel,
    SOWDeliverable,
    SOWMetadata,
    SOWRequest,
)

RATES = {'Cloud Architect': 265.0, 'Cloud Engineer': 190.0, 'Scrum Master': 210.0}


def person(role='Cloud Architect', hours=40, sprints=3):
    return ProjectPersonnel(role=role, hours_per_sprint=hours, total_sprints=sprints)


class TestModels:
    def test_hours_for_a_role_are_hours_per_sprint_times_sprints(self):
        assert person(hours=40, sprints=3).total_hours == 120

    def test_a_role_needs_at_least_one_hour_and_one_sprint(self):
        with pytest.raises(ValidationError):
            ProjectPersonnel(role='Cloud Architect', hours_per_sprint=0)
        with pytest.raises(ValidationError):
            ProjectPersonnel(role='Cloud Architect', hours_per_sprint=10, total_sprints=0)

    def test_labor_cost_uses_each_roles_rate(self):
        costs = ProjectCosts(personnel=[person('Cloud Architect', 40), person('Scrum Master', 10)])

        # 265 * 120 + 210 * 30
        assert costs.total_labor_cost == 38_100.0

    def test_an_unknown_role_costs_nothing(self):
        assert ProjectCosts(personnel=[person('Wizard', 40)]).total_labor_cost == 0.0

    def test_additional_costs_are_added_to_the_total(self):
        costs = ProjectCosts(personnel=[person('Cloud Engineer', 10, 1)], additional_costs={'Licences': 500.0, 'Travel': 250.0})

        assert (costs.total_labor_cost, costs.total_additional_cost, costs.total_project_cost) == (1900.0, 750.0, 2650.0)

    def test_a_request_can_bring_its_own_rates(self):
        request = SOWRequest(
            metadata=SOWMetadata(chat_id='c1', customer_name='Acme', project_title='P', project_description='D'),
            personnel=[person('Cloud Architect', 10, 1)],
            deliverables=[SOWDeliverable(name='Design', description='Docs')],
            labor_rates=LaborRates(rates={'Cloud Architect': 100.0}),
        )

        assert request.project_costs.total_labor_cost == 1000.0

    def test_the_effective_date_defaults_to_now(self):
        before = datetime.now()
        metadata = SOWMetadata(chat_id='c1', customer_name='Acme', project_title='P', project_description='D')

        assert before <= metadata.effective_date <= datetime.now()
        assert metadata.template_type == 'aws_map' and metadata.partner_name == 'ExamplePartner'


class TestCalculateSowCosts:
    async def call(self, personnel, rates=None, sprints=3):
        return await server.calculate_sow_costs(
            personnel_json=personnel, custom_rates_json=json.dumps(rates) if rates is not None else None, sprint_count=sprints, ctx=None)

    async def test_the_breakdown_and_summary(self):
        result = await self.call([
            {'role': 'Cloud Architect', 'hours_per_sprint': 40, 'name': 'Carol'},
            {'role': 'Scrum Master', 'hours_per_sprint': 10},
        ], RATES)

        assert result['status'] == 'success'
        assert result['cost_breakdown'] == [
            {'role': 'Cloud Architect', 'name': 'Carol', 'hourly_rate': 265.0, 'hours_per_sprint': 40, 'total_hours': 120,
             'total_cost': 31_800.0, 'cost_per_sprint': 10_600.0},
            {'role': 'Scrum Master', 'name': 'TBD', 'hourly_rate': 210.0, 'hours_per_sprint': 10, 'total_hours': 30,
             'total_cost': 6_300.0, 'cost_per_sprint': 2_100.0},
        ]
        assert result['summary'] == {'total_labor_cost': 38_100.0, 'total_hours': 150, 'average_hourly_rate': 254.0,
                                     'cost_per_sprint': 12_700.0, 'sprint_count': 3}
        assert result['standard_rates'] == RATES

    async def test_personnel_can_be_sent_as_a_json_string(self):
        result = await self.call(json.dumps([{'role': 'Cloud Engineer', 'hours_per_sprint': 20}]), RATES, sprints=2)

        assert result['summary']['total_labor_cost'] == 7_600.0 and result['summary']['sprint_count'] == 2

    async def test_unknown_roles_have_no_rate(self):
        result = await self.call([{'role': 'Wizard', 'hours_per_sprint': 20}], RATES)

        assert result['cost_breakdown'][0]['hourly_rate'] == 0.0 and result['summary']['average_hourly_rate'] == 0

    async def test_the_default_rates_come_from_the_sera_configuration(self, monkeypatch):
        config = {'SOW_CONFIG': {'technical_personnel': {'DevOps Engineer': {'hourly_rate': 180.0}}}}
        monkeypatch.setattr(server, 'get_sera_config', lambda: config)

        result = await self.call([{'role': 'DevOps Engineer', 'hours_per_sprint': 30}])

        assert result['summary']['total_labor_cost'] == 16_200.0 and result['standard_rates'] == {'DevOps Engineer': 180.0}

    @pytest.mark.parametrize('personnel,message', [
        ('not json', 'Invalid personnel format'),
        ([{'role': 'Cloud Architect'}], 'Invalid personnel data structure'),
        (['Cloud Architect'], 'Invalid personnel data structure'),
    ])
    async def test_bad_personnel_is_explained(self, personnel, message):
        result = await self.call(personnel, RATES)

        assert result['status'] == 'error' and result['message'].startswith(message)

    async def test_bad_custom_rates_are_explained(self):
        result = await server.calculate_sow_costs(personnel_json=[], custom_rates_json='{nope', sprint_count=3, ctx=None)

        assert result['status'] == 'error' and result['message'].startswith('Invalid custom rates JSON format')
