"""QC wave 1: Patient API gate, legacy /requests ownership (DEBT-19/20),
ProxyFix, contract pagination. Auth ON; only the SSO validation and the eps /
contract HTTP lookups are replaced.
"""
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import request

from app import db
from app.models.audit_models import AuditLog
from app.models.dispatch_models import DispatchRequest
from app.services import contract_service, patient_service

MINE, OTHER = 'pat-mine-qc', 'pat-other-qc'
UNIT_A, UNIT_B = 'unit-a-qc', 'unit-b-qc'


def _blob(kind):
    b = {'user_guid': f'user-{kind}', 'user_type': 'professional',
         'is_su_admin': False, 'affiliations': [], 'effective_phases': ['active']}
    if kind in ('pro', 'reader', 'patient', 'service'):
        b['affiliations'] = [{'care_unit_guid': UNIT_A}]
    if kind == 'reader':
        b['effective_phases'] = []
    if kind == 'patient':
        b['user_type'] = 'patient'
    if kind == 'service':
        b['user_type'] = 'service'
        b['affiliations'] = []
        b['organization_ids'] = [UNIT_A]
    if kind == 'su':
        b['is_su_admin'] = True
    return b


def H(kind):
    return {'X-API-Key': f'tok-{kind}'}


PAT_HEADER = {'X-Provider-Token': 'x'}


def _pat(scopes='read,write', org=UNIT_A):
    return SimpleNamespace(
        guid='pat-qc', provider_org_guid=org, contract_guid='c',
        delivery_mode='poll', has_scope=lambda s: s in scopes.split(','))


def _clinics(guid):
    return {MINE: ([('clinic-a', UNIT_A)], 200),
            OTHER: ([('clinic-b', UNIT_B)], 200)}.get(guid, ([], 404))


BUNDLE = {'resourceType': 'Bundle', 'total': 2,
          'link': [{'relation': 'next', 'url': 'x'}],
          'entry': [{'resource': {'resourceType': 'Patient', 'id': MINE}},
                    {'resource': {'resourceType': 'Patient', 'id': OTHER}}]}


@pytest.fixture
def api(client, app):
    app.config['AUTH_DISABLED'] = False

    def validate(tok):
        kind = tok[len('tok-'):]
        return _blob(kind)

    with patch('app.middleware.auth_middleware.validate_api_key', side_effect=validate), \
            patch.object(patient_service, 'get_patient_clinic_orgs', side_effect=_clinics), \
            patch.object(patient_service, 'get_patient',
                         return_value=({'resourceType': 'Patient'}, 200)), \
            patch.object(patient_service, 'update_patient', return_value=({}, 200)), \
            patch.object(patient_service, 'delete_patient', return_value=({}, 200)), \
            patch.object(patient_service, 'list_patients', return_value=(BUNDLE, 200)), \
            patch.object(patient_service, 'list_clinics', return_value=[
                {'guid': 'clinic-a', 'organisation_guid': UNIT_A},
                {'guid': 'clinic-b', 'organisation_guid': UNIT_B}]), \
            patch.object(patient_service, 'list_clinic_patients',
                         return_value=[{'guid': 'platform-guid', 'resource_id': MINE}]):
        yield client


# ---- Patient API -----------------------------------------------------------

@pytest.mark.parametrize('method', ['get', 'put', 'delete'])
def test_professional_reaches_only_own_patients(api, method):
    kw = {'headers': H('pro')}
    if method == 'put':
        kw['json'] = {'resourceType': 'Patient'}
    call = getattr(api, method)
    assert call(f'/api/v1/Patient/{MINE}', **kw).status_code == 200
    assert call(f'/api/v1/Patient/{OTHER}', **kw).status_code == 403
    assert AuditLog.query.filter_by(data_subject_guid=OTHER).filter(
        AuditLog.action.like('patient.%.denied')).count() == 1


@pytest.mark.parametrize('url', ['/api/v1/Patient', f'/api/v1/Patient/{MINE}'])
def test_patient_login_and_provider_token_are_refused(api, url):
    assert api.get(url, headers=H('patient')).status_code == 403
    with patch('app.services.pat_service.validate_pat', return_value=_pat()):
        assert api.get(url, headers=PAT_HEADER).status_code == 403
    assert api.get(url).status_code == 401


def test_list_is_scoped_to_the_callers_units(api):
    body = api.get('/api/v1/Patient', headers=H('pro')).get_json()
    assert [e['resource']['id'] for e in body['entry']] == [MINE]
    assert body['total'] == 1 and 'link' not in body
    assert len(api.get('/api/v1/Patient', headers=H('su')).get_json()['entry']) == 2


def test_list_fails_closed_when_eps_cannot_be_asked(api):
    with patch.object(patient_service, 'list_clinics',
                      side_effect=patient_service.PatientListUnavailable('down')):
        r = api.get('/api/v1/Patient', headers=H('pro'))
    assert r.status_code == 502 and 'entry' not in r.get_json()


def test_writes_need_read_write(api):
    assert api.delete(f'/api/v1/Patient/{MINE}', headers=H('reader')).status_code == 403
    assert api.post('/api/v1/Patient', json={'a': 1},
                    headers=H('reader')).status_code == 403


# ---- web pages -------------------------------------------------------------

def test_web_pages_are_gated(api):
    assert api.get(f'/patients/{OTHER}', headers=H('pro')).status_code == 403
    assert api.get(f'/patients/{OTHER}/edit', headers=H('pro')).status_code == 403
    assert api.post(f'/patients/{OTHER}/delete', headers=H('pro')).status_code == 403
    assert api.post(f'/patients/{MINE}/delete', headers=H('reader')).status_code == 403
    assert api.post(f'/patients/{MINE}/delete', headers=H('pro')).status_code == 302
    html = api.get('/patients', headers=H('pro')).get_data(as_text=True)
    assert MINE in html and OTHER not in html


def test_delete_confirm_names_the_patient_without_script_injection(api):
    patient = {'resourceType': 'Patient', 'id': MINE,
               'name': [{'family': "O'Brien\"<x>", 'given': ['Ada']}]}
    with patch.object(patient_service, 'get_patient', return_value=(patient, 200)), \
            patch.object(patient_service, 'get_patient_clinics', return_value=[]), \
            patch.object(patient_service, 'get_euips_sections', return_value=None), \
            patch.object(patient_service, 'get_euips_header', return_value=None):
        html = api.get(f'/patients/{MINE}', headers=H('pro')).get_data(as_text=True)
    assert 'data-confirm="Delete patient Ada O&#39;Brien&#34;&lt;x&gt;' in html
    assert 'return confirm(this.dataset.confirm)' in html


# ---- legacy /requests ------------------------------------------------------

@pytest.fixture
def dispatches(db_session):
    rows = [DispatchRequest(guid=str(uuid.uuid4()), plan_definition_guid='pd',
                            provider_guid=unit, status='submitted',
                            idempotency_key=str(uuid.uuid4()))
            for unit in (UNIT_A, UNIT_B)]
    db_session.add_all(rows)
    db_session.commit()
    return rows[0].guid, rows[1].guid


@pytest.mark.parametrize('auth', ['pro', 'service', 'pat'])
def test_requests_identity_comes_from_the_credential(api, dispatches, auth):
    mine, theirs = dispatches
    headers = PAT_HEADER if auth == 'pat' else H(auth)
    with patch('app.services.pat_service.validate_pat', return_value=_pat()):
        r = api.get('/api/v1/requests', headers=headers)
        assert [x['request_guid'] for x in r.get_json()['requests']] == [mine]
        assert api.get(f'/api/v1/requests?provider_guid={UNIT_B}',
                       headers=headers).status_code == 403
        assert api.get(f'/api/v1/requests/{mine}', headers=headers).status_code == 200
        assert api.get(f'/api/v1/requests/{theirs}', headers=headers).status_code == 404
        # naming the owner in the body no longer works
        assert api.put(f'/api/v1/requests/{theirs}/status', headers=headers, json={
            'provider_guid': UNIT_B, 'status': 'completed'}).status_code == 403
        assert api.put(f'/api/v1/requests/{theirs}/status', headers=headers, json={
            'status': 'completed'}).status_code == 404
        assert api.put(f'/api/v1/requests/{mine}/status', headers=headers, json={
            'status': 'completed'}).status_code == 200
    assert db.session.get(DispatchRequest,
                          DispatchRequest.query.filter_by(guid=theirs).one().id
                          ).provider_status is None


def test_requests_refuses_patient_and_read_only_token_write(api, dispatches):
    mine, _ = dispatches
    assert api.get('/api/v1/requests', headers=H('patient')).status_code == 403
    with patch('app.services.pat_service.validate_pat', return_value=_pat('read')):
        assert api.put(f'/api/v1/requests/{mine}/status', headers=PAT_HEADER,
                       json={'status': 'completed'}).status_code == 403


# ---- ProxyFix --------------------------------------------------------------

def test_proxyfix_takes_one_hop_only(app):
    from app import create_app
    fresh = create_app(testing=True)

    @fresh.route('/_whoami')
    def _whoami():
        return {'ip': request.remote_addr, 'scheme': request.scheme,
                'host': request.host}

    r = fresh.test_client().get('/_whoami', headers={
        'X-Forwarded-For': '6.6.6.6, 203.0.113.9', 'X-Forwarded-Proto': 'https',
        'X-Forwarded-Host': 'evil.example'}).get_json()
    assert r == {'ip': '203.0.113.9', 'scheme': 'https', 'host': 'localhost'}


# ---- contract pagination ---------------------------------------------------

class _Resp:
    def __init__(self, body):
        self.body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self.body


def _page(ids, nxt=None):
    body = {'entry': [{'resource': {'id': i, 'status': 'active'}} for i in ids]}
    if nxt:
        body['link'] = [{'relation': 'next', 'url': nxt}]
    return _Resp(body)


def test_contracts_follow_next_links_on_the_configured_host_only(app):
    pages = [_page(range(200), 'http://elsewhere.test/fhir/Contract?_offset=200'),
             _page(range(200, 260))]
    urls = []

    def get(url, **kw):
        urls.append(url)
        return pages[len(urls) - 1]

    app.config['CONTRACT_BASE_URL'] = 'https://contract.test'
    with patch.object(contract_service.requests, 'get', side_effect=get):
        data, status = contract_service.list_contracts()
    assert status == 200 and len(data) == 260
    assert urls == ['https://contract.test/fhir/Contract?_count=200',
                    'https://contract.test/fhir/Contract?_offset=200']


def test_contracts_stop_on_a_repeating_next_link(app):
    with patch.object(contract_service.requests, 'get',
                      return_value=_page([1, 2], '/fhir/Contract?p=1')) as get:
        data, status = contract_service.list_contracts()
    assert status == 200 and len(data) == 2 and get.call_count == 2
