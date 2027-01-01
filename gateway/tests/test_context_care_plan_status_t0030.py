# ruff: noqa: S101 - pytest asserts
"""T-0030: the SR context states the linked CarePlan's current status.

gateway.pdhc answers a spontaneous provider Clinical Note with
403 CARE_PLAN_NOT_ACTIVE unless `care_plan_status` is `active`. The real
endpoint and the real database run; only the eps lookup is faked.
"""
import uuid
from unittest.mock import patch

import pytest

from app import db
from app.models.care_plan_models import CarePlan
from app.models.service_request_models import ServiceRequest
from app.services import context_service

HEADERS = {'X-Service-Key': 'test-internal-service-key-12345'}


@pytest.fixture(autouse=True)
def _no_eps():
    with patch.object(context_service.patient_service, 'get_patient',
                      return_value=({}, 404)):
        yield


def _plan(status):
    cp = CarePlan(patient_guid=str(uuid.uuid4()),
                  plan_definition_guid=str(uuid.uuid4()), status=status)
    db.session.add(cp)
    db.session.commit()
    return cp.guid


def _order(care_plan_guid):
    sr = ServiceRequest(
        guid=str(uuid.uuid4()), status='active',
        patient_guid=str(uuid.uuid4()), plan_definition_guid=str(uuid.uuid4()),
        requester_user_guid=str(uuid.uuid4()), requester_user_name='Dr. Test',
        requester_org_guid=str(uuid.uuid4()), requester_org_name='Test Org',
        plan_definition_snapshot={}, fhir_resource={},
        care_plan_guid=care_plan_guid)
    db.session.add(sr)
    db.session.commit()
    return sr.guid


def _context(client, sr_guid):
    r = client.get(f'/api/v1/internal/service-request/{sr_guid}/context',
                   headers=HEADERS)
    assert r.status_code == 200
    return r.get_json()


@pytest.mark.parametrize('status', [
    'draft', 'active', 'on-hold', 'completed', 'revoked', 'entered-in-error',
    'unknown'])
def test_the_context_states_the_care_plans_own_status(client, status):
    plan = _plan(status)
    ctx = _context(client, _order(plan))
    assert (ctx['care_plan_guid'], ctx['care_plan_status']) == (plan, status)
    assert ctx['status'] == 'active'      # the order's, not the plan's


def test_a_status_change_shows_in_the_next_call(client):
    plan = _plan('active')
    order = _order(plan)
    assert _context(client, order)['care_plan_status'] == 'active'
    for status in ('on-hold', 'active', 'completed'):
        r = client.put(f'/api/v1/careplans/{plan}', json={'status': status})
        assert r.status_code == 200
        ctx = _context(client, order)
        # PUT leaves the order active, so only this field tells gateway.
        assert (ctx['status'], ctx['care_plan_status']) == ('active', status)


@pytest.mark.parametrize('status', ['completed', 'revoked', 'entered-in-error'])
def test_ending_the_plan_shows_in_both_statuses(client, status):
    plan = _plan('active')
    order = _order(plan)
    r = client.post(f'/api/v1/careplans/{plan}/end', json={'status': status})
    assert r.status_code == 200
    ctx = _context(client, order)
    assert (ctx['status'], ctx['care_plan_status']) == ('revoked', status)


def test_an_order_without_a_care_plan_has_a_null_status(client):
    ctx = _context(client, _order(None))
    assert ctx['care_plan_guid'] is None
    assert 'care_plan_status' in ctx and ctx['care_plan_status'] is None


def test_a_care_plan_that_does_not_exist_is_unknown(client):
    assert _context(client, _order(str(uuid.uuid4())))['care_plan_status'] == 'unknown'


def test_an_empty_status_is_unknown(client):
    assert _context(client, _order(_plan('')))['care_plan_status'] == 'unknown'
