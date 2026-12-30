"""T-0011 — a scheduled Clinical Note keeps its header, its limit and its
CarePlan from plan.pdhc's snapshot to the provider, the patient app and gateway."""
import copy
import uuid
from unittest.mock import patch

import pytest
import requests

from app.models.care_plan_models import CarePlan
from app.models.service_request_models import ServiceRequest
from app.services import clinical_note as cn
from app.services import context_service as cs
from app.services import patient_channel_service, provider_feed_service
from app.services import service_request_service as srs
from app.services.fhir_builder_service import build_service_request_resource
from tests.test_dispatch_trigger import stubs  # noqa: F401  (fixture)
from tests.test_provider_feed_archived import _mk_match

GUID = '00000000-0000-4000-8000-00000000c101'
EXT = 'urn:pdhc:fhir:extension:clinical-note-header'
HEADER = 'Uppföljning <A & B>'
PROVIDER = 'prov-t0011'


def _plan(header=HEADER, goals=()):
    note = {'guid': 'a-note', 'activity_guid': 'a-note', 'sort_order': 0, 'title': 'Monthly note',
            'timing_type': 'once',
            'transactions': [{'guid': 't-note', 'transaction_guid': 't-note',
                              'concept_guid': GUID, 'concept_name': 'Clinical Note',
                              'requirement_type': 'required'}]}
    if header is not None:
        note['note_header'] = header
    return {'title': 'Plan', 'version': '1.0.0', 'goals': list(goals), 'activities': [
        note,
        {'guid': 'a-bp', 'activity_guid': 'a-bp', 'sort_order': 1, 'title': 'BP', 'note_header': None,
         'transactions': [{'guid': 't-bp', 'transaction_guid': 't-bp', 'concept_guid': 'c-bp',
                           'concept_name': 'bp', 'unit': 'mmHg'}]}]}


@pytest.fixture(autouse=True)
def _plan_down(db_session, monkeypatch, stubs):  # noqa: F811
    """plan.pdhc's lookups are unreachable: everything must come from the
    snapshot. Nothing leaves the machine."""
    monkeypatch.setattr(cs, '_plan_cache', {'ts': 0.0, 'rt': {}, 'rt_name': {}, 'unit': {},
                                            'scale': {}, 'valueset': {}, 'label': {}})

    def down(url, *a, **k):
        raise requests.ConnectionError(url)
    with patch('app.services.context_service.requests.get', side_effect=down), \
         patch('app.services.context_service._resolve_patient_demographics',
               return_value=(None, None, None)):
        yield


@pytest.fixture
def order(monkeypatch):
    def make(plan=None):
        monkeypatch.setattr(
            'app.services.service_request_service.plan_definition_service.get_plan_definition',
            lambda guid: (copy.deepcopy(plan or _plan()), 200))
        out, status = srs.create_service_request(
            patient_guid=str(uuid.uuid4()), plan_definition_guid=str(uuid.uuid4()),
            user_guid='u-t0011')
        assert status == 201, out
        return ServiceRequest.query.filter_by(guid=out['guid']).one()
    return make


def _sent(sr):
    out, status = srs.finalize_service_request(sr.guid, user_guid='u-t0011')
    assert status == 200, out
    return ServiceRequest.query.filter_by(guid=sr.guid).one()


def _by_guid(rows):
    return {t['transaction_guid']: t for t in rows}


# --- header rule ----------------------------------------------------------------

@pytest.mark.parametrize('given,expected', [
    ('Discharge', 'Discharge'), ('  Discharge ', 'Discharge'), (None, 'Clinical Note'),
    ('', 'Clinical Note'), ('  ', 'Clinical Note'), (7, 'Clinical Note')])
def test_header_defaults(given, expected):
    act = _plan()['activities'][0]
    act['note_header'] = given
    assert cn.header(act) == expected


def test_header_belongs_to_a_clinical_note_only():
    assert cn.header({'note_header': 'H', 'transactions': [{'concept_guid': 'x'}]}) is None
    assert cn.max_length({'concept_guid': 'x'}) is None
    assert cn.max_length({'concept_guid': 'x', 'max_length': 50}) == 50


# --- capture --------------------------------------------------------------------

def test_order_and_careplan_freeze_header_and_limit(order):
    sr = order()
    cp = CarePlan.query.filter_by(guid=sr.care_plan_guid).one()
    for snapshot in (sr.plan_definition_snapshot, cp.plan_definition_snapshot):
        note, bp = snapshot['activities']
        assert note['note_header'] == HEADER
        tx = note['transactions'][0]
        assert (tx['max_length'], tx['response_type']) == (1024, 'text')
        assert bp['note_header'] is None and 'max_length' not in bp['transactions'][0]


def test_plan_without_headers_gets_the_default(order):
    note = order(_plan(header=None)).plan_definition_snapshot['activities'][0]
    assert note['note_header'] == 'Clinical Note'


def test_careplan_context_carries_header_and_limit(order, client):
    sr = order()
    txs = _by_guid(client.get(f'/api/v1/careplans/{sr.care_plan_guid}/context')
                   .get_json()['transactions'])
    assert (txs['t-note']['note_header'], txs['t-note']['max_length']) == (HEADER, 1024)
    assert (txs['t-bp']['note_header'], txs['t-bp']['max_length']) == (None, None)


# --- draft edit -----------------------------------------------------------------

def _edit(sr, change):
    edited = copy.deepcopy(sr.plan_definition_snapshot)
    change(edited['activities'][0])
    return srs.update_plan_definition_snapshot(sr.guid, edited, user_guid='u-t0011')


def test_draft_edit_changes_the_header(order):
    out, status = _edit(order(), lambda a: a.update(note_header='å' * 120))
    assert status == 200
    assert out['plan_definition_snapshot']['activities'][0]['note_header'] == 'å' * 120


@pytest.mark.parametrize('bad', ['x' * 121, 7])
def test_draft_edit_refuses_a_bad_header_and_stores_nothing(order, bad):
    sr = order()
    out, status = _edit(sr, lambda a: a.update(note_header=bad))
    assert (status, out['code']) == (400, 'invalid_note_header')
    kept = ServiceRequest.query.filter_by(guid=sr.guid).one().plan_definition_snapshot
    assert kept['activities'][0]['note_header'] == HEADER


def test_draft_edit_to_another_concept_drops_the_header(order):
    out, status = _edit(order(), lambda a: a['transactions'][0].update(concept_guid='c-other'))
    assert status == 200
    assert out['plan_definition_snapshot']['activities'][0]['note_header'] is None


# --- gateway context ------------------------------------------------------------

def test_context_gives_gateway_header_limit_and_careplan(order):
    sr = order()
    ctx = cs.get_sr_context(sr.guid)
    assert ctx['care_plan_guid'] == sr.care_plan_guid is not None
    txs = _by_guid(ctx['transactions'])
    assert {k: txs['t-note'][k] for k in ('note_header', 'max_length', 'response_type')} == {
        'note_header': HEADER, 'max_length': 1024, 'response_type': 'text'}
    assert txs['t-bp']['note_header'] is None and txs['t-bp']['max_length'] is None


def test_a_note_is_never_linked_to_a_unitless_goal():
    """The unit guard compares '' with '' for such a goal and would let it
    through; gateway would then store the note under the goal's concept."""
    goal = {'guid': 'g', 'concept_guid': 'c-stress', 'concept_name': 'stress'}
    snap = _plan(goals=[goal])
    snap['activities'][1]['transactions'][0].update(unit=None)
    txs = _by_guid(cs._extract_transactions(snap))
    assert txs['t-bp']['goal_concept_guid'] == 'c-stress'      # the guard's own behaviour
    assert [txs['t-note'][k] for k in ('goal_guid', 'goal_concept_guid', 'goal_concept_name')] \
        == [None, None, None]
    assert txs['t-note']['concept_guid'] == GUID


def test_answer_type_is_text_whatever_the_snapshot_says():
    assert cs._infer_response_type({'concept_guid': GUID, 'response_type': 'numeric',
                                    'expected_value': '5'}) == 'text'


# --- provider and patient payloads ----------------------------------------------

def _check_download(out, sr):
    assert out['care_plan_guid'] == out['care_plan']['care_plan_guid'] == sr.care_plan_guid
    note, bp = out['care_plan']['activities']
    assert note['note_header'] == HEADER and bp['note_header'] is None
    tx = note['transactions'][0]
    assert (tx['note_header'], tx['max_length'], tx['response_type']) == (HEADER, 1024, 'text')
    assert bp['transactions'][0]['max_length'] is None
    assert bp['transactions'][0]['note_header'] is None


def test_provider_download(order):
    sr = order()
    sr.contract_guid = str(uuid.uuid4())
    _mk_match(sr, PROVIDER)
    sr = _sent(sr)
    out, status = provider_feed_service.download_bundle(sr.guid, PROVIDER, sr.contract_guid)
    assert status == 200
    _check_download(out, sr)


def test_provider_feed_links_the_careplan_only_with_the_patient(order):
    sr = order()
    sr.contract_guid = str(uuid.uuid4())
    _mk_match(sr, PROVIDER)
    sr = _sent(sr)
    (plain,) = provider_feed_service.list_for_provider(PROVIDER)[0]['items']
    assert 'care_plan_guid' not in plain and 'patient_guid' not in plain
    (item,) = provider_feed_service.list_for_provider(PROVIDER, expose_patient_guid=True)[0]['items']
    assert item['care_plan_guid'] == sr.care_plan_guid


def test_patient_channel_task_and_download(order):
    sr = _sent(order())
    assert patient_channel_service.send_to_patient(sr.guid, user_guid='u')[1] == 201
    (task,) = patient_channel_service.list_tasks(sr.patient_guid)[0]['items']
    assert task['care_plan_guid'] == sr.care_plan_guid
    out, status = patient_channel_service.download(sr.guid, sr.patient_guid)
    assert status == 200
    _check_download(out, sr)


# --- FHIR -----------------------------------------------------------------------

def test_fhir_service_request_carries_header_coding_and_careplan(order):
    sr = _sent(order())
    for resource in (sr.fhir_resource, build_service_request_resource(sr)):
        assert {'reference': f'CarePlan/{sr.care_plan_guid}', 'type': 'CarePlan'} in resource['basedOn']
        plan = next(c for c in resource['contained'] if c['resourceType'] == 'CarePlan')
        assert plan['identifier'][0]['value'] == sr.care_plan_guid
        note, bp = plan['activity']
        assert note['extension'] == [{'url': EXT, 'valueString': HEADER}]
        assert [(c['system'], c['code'], c['display']) for c in
                note['performedActivity'][0]['concept']['coding']] == [
            ('urn:pdhc:concept', GUID, 'Clinical Note'),
            ('https://plan.pdhc.se/concepts', GUID, 'Clinical Note'),
            ('http://loinc.org', '34109-9', 'Note')]
        assert 'extension' not in bp
        assert len(bp['performedActivity'][0]['concept']['coding']) == 1
