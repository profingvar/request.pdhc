"""#1072 — an order sent to the PATIENT through patientapp.pdhc.

Contract: plans/patientapp_patient_tasks.md, section "request.pdhc".

  * the SR page sends an ACTIVE order with a patient_org_guid to its patient
    (idempotent, audited, same caller checks as dispatch);
  * gateway lists / downloads / reports over the internal key; unknown,
    foreign, revoked and no-delivery all answer the same 404;
  * the download is the provider download dict with the grant fields null,
    and a patient delivery never appears on a provider feed;
  * the FHIR performer names the patient while the delivery is live;
  * every way an order leaves `active` revokes the open delivery;
  * the SR context gateway already reads answers for an order with no
    contract;
  * the migration goes up and down and keeps one head.

Only the outbound HTTP boundary is patched.
"""
import importlib.util
import os
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
import requests
import sqlalchemy as sa

from app import db
from app.models.audit_models import AuditLog
from app.models.service_request_models import (
    ServiceRequest, ServiceRequestContractMatch, ServiceRequestPatientDelivery,
)
from app.services import patient_channel_service as pcs
from app.services import provider_feed_service as pfs
from app.services import service_request_service as srs

KEY = 'test-internal-service-key-12345'
H = {'X-Service-Key': KEY}
UNIT_A, UNIT_B = 'unit-a-1072', 'unit-b-1072'
CLINIC_A = 'clinic-a-1072'

SNAP = {'title': 'Blodtryck hemma', 'version': '1', 'activities': [
    {'activity_guid': 'a-bp', 'sort_order': 0, 'title': 'Ta blodtrycket',
     'timing_type': 'once',
     'transactions': [
         {'guid': 't-sys', 'transaction_guid': 't-sys', 'concept_guid': 'c-sys',
          'concept_name': 'bp_systolic', 'response_type': 'numeric', 'unit': 'mmHg',
          'requirement_type': 'required', 'range_min': 100, 'range_max': 140}]}]}


@pytest.fixture(autouse=True)
def _no_network(db_session):
    """plan.pdhc and ips are 'down' (fail-soft paths); nothing leaves the box."""
    def down(url, *a, **k):
        raise requests.ConnectionError(f'no network in tests: {url}')
    with patch('app.services.context_service.requests.get', side_effect=down), \
         patch('app.services.context_service._resolve_patient_demographics',
               return_value=(None, None, None)):
        yield


def _sr(status='active', patient_org_guid=UNIT_A, patient_guid=None, **kw):
    sr = ServiceRequest(
        patient_guid=patient_guid or str(uuid.uuid4()),
        plan_definition_guid=str(uuid.uuid4()),
        plan_definition_snapshot=SNAP,
        requester_user_guid='u-1072', requester_org_guid=UNIT_A,
        requester_org_name='Vårdcentralen A', patient_org_guid=patient_org_guid,
        status='draft', **kw)
    db.session.add(sr)
    db.session.commit()
    if status != 'draft':
        # leave draft like a real finalize does: with a built resource
        from app.services.fhir_builder_service import build_service_request_resource
        sr.fhir_resource = build_service_request_resource(sr)
        sr.status = 'active'
        db.session.commit()
        if status != 'active':
            sr.status = status
            db.session.commit()
    return sr


def _send(sr):
    return pcs.send_to_patient(sr.guid, user_guid='u-1072', user_name='Dr A')


def _audit(action):
    return AuditLog.query.filter_by(action=action).all()


# ── sending ─────────────────────────────────────────────────────────────

def test_send_creates_one_delivery_and_is_idempotent():
    sr = _sr()
    body, code = _send(sr)
    assert code == 201 and body['already_sent'] is False
    d = body['delivery']
    assert d['status'] == 'sent' and d['patient_guid'] == sr.patient_guid
    assert d['care_unit_guid'] == UNIT_A and d['created_by_name'] == 'Dr A'

    body2, code2 = _send(sr)
    assert code2 == 200 and body2['already_sent'] is True
    assert body2['delivery']['guid'] == d['guid']
    assert ServiceRequestPatientDelivery.query.count() == 1
    # every send audited, the repeat included
    rows = _audit('service_request.send_to_patient')
    assert [r.details['already_sent'] for r in rows] == [False, True]
    assert all(r.data_subject_guid == sr.patient_guid for r in rows)


@pytest.mark.parametrize('status', ['draft', 'archived', 'revoked'])
def test_send_refuses_an_order_that_is_not_active(status):
    sr = _sr(status=status)
    body, code = _send(sr)
    assert code == 400 and body['code'] == 'invalid_status'
    assert ServiceRequestPatientDelivery.query.count() == 0
    assert _audit('service_request.send_to_patient.refused')


def test_send_refuses_an_order_without_patient_org():
    sr = _sr(patient_org_guid=None)
    body, code = _send(sr)
    assert code == 400 and body['code'] == 'patient_org_missing'
    assert ServiceRequestPatientDelivery.query.count() == 0


def test_send_refuses_a_diagnosis_review():
    sr = _sr(kind='diagnosis-review')
    _, code = _send(sr)
    assert code == 409
    assert ServiceRequestPatientDelivery.query.count() == 0


def test_send_unknown_order_404():
    assert pcs.send_to_patient(str(uuid.uuid4()))[1] == 404


def test_db_allows_only_one_open_delivery_per_order():
    sr = _sr()
    _send(sr)
    db.session.add(ServiceRequestPatientDelivery(
        service_request_guid=sr.guid, patient_guid=sr.patient_guid,
        care_unit_guid=UNIT_A, status='sent'))
    with pytest.raises(sa.exc.IntegrityError):
        db.session.commit()
    db.session.rollback()
    # a revoked one does not count
    pcs.current_delivery(sr.guid).status = 'revoked'
    db.session.commit()
    assert _send(sr)[1] == 201


# ── the web route: same caller checks as dispatch ───────────────────────

def _blob(*units, phases=('request',)):
    return {'user_guid': 'u-1072', 'email': 't@example.com', 'user_type': 'professional',
            'is_su_admin': False, 'display_name': 'Dr Web',
            'session_phases': list(phases),
            'affiliations': [{'care_unit_guid': u} for u in units],
            'organization_ids': list(units)}


def _web_post(client, sr_guid, blob):
    import app.routes.service_requests as mod
    with patch.object(mod, 'get_current_access_blob', return_value=blob), \
         patch.object(mod, 'get_current_user_guid', return_value='u-1072'), \
         patch('app.services.patient_access.patient_service.get_patient_clinic_orgs',
               return_value=([(CLINIC_A, UNIT_A)], 200)):
        return client.post(f'/service-requests/{sr_guid}/send-to-patient')


def test_web_send_at_own_unit(client):
    sr = _sr()
    r = _web_post(client, sr.guid, _blob(UNIT_A))
    assert r.status_code == 302 and r.headers['Location'].endswith(f'/service-requests/{sr.guid}')
    d = pcs.current_delivery(sr.guid)
    assert d is not None and d.created_by_name == 'Dr Web'


def test_web_send_refused_for_another_care_unit(client):
    sr = _sr()
    r = _web_post(client, sr.guid, _blob(UNIT_B))
    assert r.status_code == 302 and r.headers['Location'].endswith('/service-requests')
    assert pcs.current_delivery(sr.guid) is None
    assert _audit('service_request.web.send_to_patient.denied')


def test_web_send_requires_read_write(client, app):
    """auth ON: a professional without a phase maps to read_only -> 403."""
    sr = _sr()
    app.config['AUTH_DISABLED'] = False
    with patch('app.middleware.auth_middleware.get_current_access_blob',
               return_value=_blob(UNIT_A, phases=())):
        r = client.post(f'/service-requests/{sr.guid}/send-to-patient')
    assert r.status_code == 403
    assert pcs.current_delivery(sr.guid) is None


def test_web_send_requires_login(client, app):
    sr = _sr()
    app.config['AUTH_DISABLED'] = False
    with patch('app.middleware.auth_middleware.get_current_access_blob', return_value=None):
        r = client.post(f'/service-requests/{sr.guid}/send-to-patient')
    # the app's 401 handler sends a browser to the login page
    assert r.status_code in (302, 401)
    if r.status_code == 302:
        assert 'login' in r.headers['Location']
    assert pcs.current_delivery(sr.guid) is None


def test_view_page_shows_the_block(client):
    sr = _sr()
    import app.routes.service_requests as mod
    with patch.object(mod, 'find_eligible_providers', return_value=({'eligible': []}, 200)):
        html = client.get(f'/service-requests/{sr.guid}').get_data(as_text=True)
        assert 'Skicka till patienten (patientappen)' in html
        assert 'send-to-patient' in html
        assert 'Patienten ser uppgiften när hen loggat in i patientappen' in html
        _send(sr)
        html = client.get(f'/service-requests/{sr.guid}').get_data(as_text=True)
        assert 'skickad' in html and 'send-to-patient' not in html


# ── the patient channel (internal key) ──────────────────────────────────

CHANNEL = [
    ('get', '/api/v1/patient-channel/tasks?patient_guid={p}', None),
    ('get', '/api/v1/patient-channel/tasks/{s}?patient_guid={p}', None),
    ('post', '/api/v1/patient-channel/tasks/{s}/status',
     {'patient_guid': '{p}', 'status': 'in-progress'}),
]


def _call(client, method, url, body, sr, headers=H):
    url = url.format(s=sr.guid, p=sr.patient_guid)
    if body:
        body = {k: (v.format(p=sr.patient_guid) if isinstance(v, str) else v)
                for k, v in body.items()}
    return getattr(client, method)(url, json=body, headers=headers)


@pytest.mark.parametrize('method,url,body', CHANNEL)
@pytest.mark.parametrize('headers', [{}, {'X-Service-Key': 'wrong'}])
def test_channel_requires_the_internal_key(client, method, url, body, headers):
    sr = _sr()
    _send(sr)
    r = _call(client, method, url, body, sr, headers=headers)
    assert r.status_code == 401


def test_list_returns_the_patients_live_tasks(client):
    sr = _sr()
    _send(sr)
    other = _sr()  # another patient's task
    _send(other)
    not_sent = _sr(patient_guid=sr.patient_guid)  # same patient, never sent
    r = client.get(f'/api/v1/patient-channel/tasks?patient_guid={sr.patient_guid}', headers=H)
    assert r.status_code == 200
    items = r.get_json()['items']
    assert [i['service_request_guid'] for i in items] == [sr.guid]
    i = items[0]
    assert set(i) == {'service_request_guid', 'title', 'delivery_status', 'sr_status',
                      'is_open', 'period_start', 'period_end', 'requesting_org_name',
                      'patient_guid', 'care_unit_guid', 'sent_at',
                      'care_plan_guid'}  # T-0011
    assert i['title'] == 'Blodtryck hemma' and i['delivery_status'] == 'sent'
    assert i['is_open'] is True and i['care_unit_guid'] == UNIT_A
    assert not_sent.guid not in [x['service_request_guid'] for x in items]


@pytest.mark.parametrize('q', ['', '?patient_guid=', '?patient_guid=not-a-guid'])
def test_list_needs_a_valid_patient_guid(client, q):
    assert client.get(f'/api/v1/patient-channel/tasks{q}', headers=H).status_code == 400


def test_download_is_the_provider_dict_without_a_grant(client):
    sr = _sr()
    _send(sr)
    r = client.get(f'/api/v1/patient-channel/tasks/{sr.guid}?patient_guid={sr.patient_guid}',
                   headers=H)
    assert r.status_code == 200
    got = r.get_json()
    assert got['grant_token'] is None and got['contract_guid'] is None
    assert got['provider_org_guid'] is None
    assert got['delivery_status'] == 'sent'
    expected = pfs.bundle_dict(sr, 'x', 'y', 'z')
    assert set(got) == set(expected) | {'delivery_status'}
    assert got['care_plan']['activities'][0]['transactions'][0]['transaction_guid'] == 't-sys'
    # no grant was issued for the patient
    from app.models.security_models import DataExchangeGrant
    assert DataExchangeGrant.query.filter_by(service_request_guid=sr.guid).count() == 0
    assert _audit('bundle.downloaded.patient_channel')


def _not_found_cases():
    """Each returns (sr_guid, patient_guid) that must 404 on the channel."""
    def unknown():
        return str(uuid.uuid4()), str(uuid.uuid4())

    def malformed():
        return 'nope', str(uuid.uuid4())

    def no_delivery():
        sr = _sr()
        return sr.guid, sr.patient_guid

    def revoked():
        sr = _sr()
        _send(sr)
        srs.revoke_service_request(sr.guid, user_guid='u-1072')
        return sr.guid, sr.patient_guid

    def delivery_revoked_order_active():
        sr = _sr()
        _send(sr)
        pcs.current_delivery(sr.guid).status = 'revoked'
        db.session.commit()
        return sr.guid, sr.patient_guid

    def archived():
        sr = _sr()
        _send(sr)
        srs.archive_service_request(sr.guid, user_guid='u-1072')
        return sr.guid, sr.patient_guid

    def another_patient():
        sr = _sr()
        _send(sr)
        return sr.guid, str(uuid.uuid4())

    return [unknown, malformed, no_delivery, revoked, delivery_revoked_order_active,
            archived, another_patient]


@pytest.mark.parametrize('case', _not_found_cases(), ids=lambda f: f.__name__)
def test_download_and_status_answer_one_identical_404(client, case):
    sr_guid, patient_guid = case()
    r = client.get(f'/api/v1/patient-channel/tasks/{sr_guid}?patient_guid={patient_guid}',
                   headers=H)
    assert r.status_code == 404 and r.get_json() == {'error': 'not_found'}
    r = client.post(f'/api/v1/patient-channel/tasks/{sr_guid}/status', headers=H,
                    json={'patient_guid': patient_guid, 'status': 'completed'})
    assert r.status_code == 404 and r.get_json() == {'error': 'not_found'}
    r = client.get(f'/api/v1/patient-channel/tasks?patient_guid={patient_guid}', headers=H)
    assert sr_guid not in [i['service_request_guid'] for i in r.get_json()['items']]


def test_status_report_sets_fields_and_completed_is_sticky(client):
    sr = _sr()
    _send(sr)
    url = f'/api/v1/patient-channel/tasks/{sr.guid}/status'
    r = client.post(url, headers=H, json={'patient_guid': sr.patient_guid,
                                          'status': 'in-progress',
                                          'observations_stored': 1, 'items_extracted': 1})
    assert r.status_code == 200 and r.get_json() == {'delivery_status': 'in-progress'}
    r = client.post(url, headers=H, json={'patient_guid': sr.patient_guid,
                                          'status': 'completed',
                                          'observations_stored': 3, 'items_extracted': 3})
    assert r.get_json() == {'delivery_status': 'completed'}
    r = client.post(url, headers=H, json={'patient_guid': sr.patient_guid,
                                          'status': 'in-progress', 'observations_stored': 1})
    assert r.get_json() == {'delivery_status': 'completed'}
    d = pcs.current_delivery(sr.guid)
    assert d.last_report_at is not None
    assert d.last_report['status'] == 'in-progress' and d.last_report['observations_stored'] == 1
    assert len(_audit('patient_channel.status.reported')) == 3


@pytest.mark.parametrize('body', [{'status': 'completed'},
                                  {'patient_guid': 'x', 'status': 'completed'},
                                  {'status': 'sent', 'patient_guid': None},
                                  {'status': 'revoked', 'patient_guid': None}])
def test_status_report_bad_input_400(client, body):
    sr = _sr()
    _send(sr)
    if 'patient_guid' in body and body['patient_guid'] is None:
        body = {**body, 'patient_guid': sr.patient_guid}
    r = client.post(f'/api/v1/patient-channel/tasks/{sr.guid}/status', headers=H, json=body)
    assert r.status_code == 400
    assert pcs.current_delivery(sr.guid).status == 'sent'


# ── never on a provider feed ────────────────────────────────────────────

def test_patient_task_is_never_on_a_provider_feed():
    patient_only = _sr()
    _send(patient_only)
    # a real provider with a match on ANOTHER order of the same patient
    other = _sr(patient_guid=patient_only.patient_guid)
    db.session.add(ServiceRequestContractMatch(
        service_request_guid=other.guid, contract_guid=str(uuid.uuid4()),
        provider_org_guid='prov-1', status='sent'))
    db.session.commit()
    for org in ('prov-1', patient_only.patient_guid, UNIT_A, ''):
        body, _ = pfs.list_for_provider(org, include_archived=True)
        assert patient_only.guid not in [i['service_request_guid'] for i in body['items']]
    # and no provider can download it
    _, code = pfs.download_bundle(patient_only.guid, 'prov-1', 'c')
    assert code == 403


# ── FHIR performer ──────────────────────────────────────────────────────

def test_performer_names_the_patient_while_the_delivery_is_live():
    from app.services.fhir_builder_service import build_service_request_resource
    sr = _sr()
    ref = f'Patient/{sr.patient_guid}'
    assert ref not in [p['reference'] for p in sr.fhir_resource.get('performer', [])]
    _send(sr)
    assert ref in [p['reference'] for p in sr.fhir_resource['performer']]
    pcs.current_delivery(sr.guid).status = 'revoked'
    db.session.commit()
    assert ref not in [p['reference'] for p in
                       build_service_request_resource(sr).get('performer', [])]


# ── leaving `active` revokes the open delivery ──────────────────────────

def _delivery_rows(sr):
    return ServiceRequestPatientDelivery.query.filter_by(service_request_guid=sr.guid).all()


def test_revoke_cascades():
    sr = _sr()
    _send(sr)
    assert srs.revoke_service_request(sr.guid, user_guid='u-1072')[1] == 200
    assert [d.status for d in _delivery_rows(sr)] == ['revoked']
    assert _audit('service_request.patient_delivery.revoked')


def test_archive_cascades():
    sr = _sr()
    _send(sr)
    assert srs.archive_service_request(sr.guid, user_guid='u-1072')[1] == 200
    assert [d.status for d in _delivery_rows(sr)] == ['revoked']


def test_auto_archive_on_expiry_cascades():
    sr = _sr(period_end=datetime.now(timezone.utc) - timedelta(days=1))
    _send(sr)
    assert srs.check_auto_archive() >= 1
    assert [d.status for d in _delivery_rows(sr)] == ['revoked']


def test_replacing_an_order_cascades():
    sr = _sr()
    _send(sr)
    srs._revoke(sr, 'u-1072', 'ersatt')
    db.session.commit()
    assert [d.status for d in _delivery_rows(sr)] == ['revoked']


def test_provider_completion_archive_cascades():
    from app.services.completion_service import archive_if_provider_work_complete
    sr = _sr()
    _send(sr)
    db.session.add(ServiceRequestContractMatch(
        service_request_guid=sr.guid, contract_guid=str(uuid.uuid4()),
        provider_org_guid='prov-1', status='completed'))
    db.session.commit()
    assert archive_if_provider_work_complete(sr) is True
    db.session.commit()
    assert [d.status for d in _delivery_rows(sr)] == ['revoked']


def test_a_completed_delivery_stays_completed_but_is_no_longer_served(client):
    sr = _sr()
    _send(sr)
    pcs.current_delivery(sr.guid).status = 'completed'
    db.session.commit()
    srs.revoke_service_request(sr.guid, user_guid='u-1072')
    assert [d.status for d in _delivery_rows(sr)] == ['completed']
    r = client.get(f'/api/v1/patient-channel/tasks/{sr.guid}?patient_guid={sr.patient_guid}',
                   headers=H)
    assert r.status_code == 404
    r = client.get(f'/api/v1/patient-channel/tasks?patient_guid={sr.patient_guid}', headers=H)
    assert r.get_json() == {'items': []}


# ── the SR context gateway reads, for an order with no contract ─────────

def test_sr_context_answers_for_a_patient_task_without_contract(client):
    sr = _sr()
    _send(sr)
    assert sr.contract_guid is None
    assert ServiceRequestContractMatch.query.filter_by(service_request_guid=sr.guid).count() == 0
    r = client.get(f'/api/v1/internal/service-request/{sr.guid}/context', headers=H)
    assert r.status_code == 200
    ctx = r.get_json()
    assert ctx['patient_guid'] == sr.patient_guid
    assert ctx['patient_org_guid'] == UNIT_A
    assert ctx['contract_guid'] is None
    assert [t['transaction_guid'] for t in ctx['transactions']] == ['t-sys']


# ── migration ───────────────────────────────────────────────────────────

VERSIONS = os.path.join(os.path.dirname(__file__), '..', 'migrations', 'versions')
MIG = os.path.join(VERSIONS, '7b3df81c3256_sr_patient_deliveries_1072.py')


def test_migration_keeps_one_head_and_a_short_id():
    from alembic.script import ScriptDirectory
    script = ScriptDirectory(os.path.join(VERSIONS, '..'))
    assert script.get_heads() == ['7b3df81c3256']
    assert all(len(r.revision) <= 32 for r in script.walk_revisions())


def test_migration_up_and_down(tmp_path):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    spec = importlib.util.spec_from_file_location('mig_1072', MIG)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.down_revision == 'sr_history_1054'

    eng = sa.create_engine(f'sqlite:///{tmp_path}/m.db')
    with eng.begin() as conn:
        conn.execute(sa.text('CREATE TABLE service_requests (id INTEGER PRIMARY KEY, '
                             'guid VARCHAR(36) UNIQUE NOT NULL)'))
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mod.upgrade()
        insp = sa.inspect(conn)
        assert 'service_request_patient_deliveries' in insp.get_table_names()
        cols = {c['name'] for c in insp.get_columns('service_request_patient_deliveries')}
        assert cols == {'guid', 'service_request_guid', 'patient_guid', 'care_unit_guid',
                        'status', 'created_by_user_guid', 'created_by_name', 'created_at',
                        'updated_at', 'last_report_at', 'last_report'}
        # the partial unique index works: two open rows refused, revoked + open fine
        conn.execute(sa.text("INSERT INTO service_requests (guid) VALUES ('s1')"))
        ins = sa.text("INSERT INTO service_request_patient_deliveries (guid, "
                      "service_request_guid, patient_guid, care_unit_guid, status, "
                      "created_at, updated_at) VALUES (:g, 's1', 'p', 'u', :st, "
                      "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)")
        conn.execute(ins, {'g': 'd1', 'st': 'revoked'})
        conn.execute(ins, {'g': 'd2', 'st': 'sent'})
        with pytest.raises(sa.exc.IntegrityError):
            with conn.begin_nested():
                conn.execute(ins, {'g': 'd3', 'st': 'in-progress'})
        with Operations.context(ctx):
            mod.downgrade()
        assert 'service_request_patient_deliveries' not in sa.inspect(conn).get_table_names()


# ── #1104: a next-of-kin relative reads the channel, read-only ───────────────
# The patientapp (having verified the active eps grant) calls the SAME reads
# with X-Acting-Proxy-User-Guid. The read audits as a proxy; the report route
# refuses a proxy by name. Grant enforcement is patientapp-brokered for v1.

_REL = str(uuid.uuid4())
_PH = dict(H, **{'X-Acting-Proxy-User-Guid': _REL})


def test_proxy_read_records_the_proxy_actor(client):
    sr = _sr(status='active')
    _send(sr)
    r = client.get(f'/api/v1/patient-channel/tasks?patient_guid={sr.patient_guid}',
                   headers=_PH)
    assert r.status_code == 200, r.get_data(as_text=True)
    assert any(i['service_request_guid'] == sr.guid for i in r.get_json()['items'])
    row = _audit('patient_channel.tasks.listed')[-1]
    assert str(row.user_guid) == _REL
    assert row.details.get('actor_type') == 'proxy'


def test_patient_read_is_not_recorded_as_a_proxy(client):
    sr = _sr(status='active')
    _send(sr)
    r = client.get(f'/api/v1/patient-channel/tasks?patient_guid={sr.patient_guid}',
                   headers=H)
    assert r.status_code == 200
    row = _audit('patient_channel.tasks.listed')[-1]
    assert not row.user_guid
    assert row.details.get('actor_type') == 'patient'


def test_proxy_may_not_report_and_nothing_is_mutated(client):
    sr = _sr(status='active')
    _send(sr)
    body = {'patient_guid': sr.patient_guid, 'status': 'completed'}
    r = client.post(f'/api/v1/patient-channel/tasks/{sr.guid}/status',
                    json=body, headers=_PH)
    assert r.status_code == 403
    assert r.get_json()['error'] == 'proxy_read_only'
    d = ServiceRequestPatientDelivery.query.filter_by(
        service_request_guid=sr.guid).first()
    assert d.status != 'completed'
    assert _audit('patient_channel.status.refused')


def test_patient_may_still_report(client):
    sr = _sr(status='active')
    _send(sr)
    body = {'patient_guid': sr.patient_guid, 'status': 'completed'}
    r = client.post(f'/api/v1/patient-channel/tasks/{sr.guid}/status',
                    json=body, headers=H)
    assert r.status_code == 200
