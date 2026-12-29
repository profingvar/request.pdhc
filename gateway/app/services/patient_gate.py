"""Request-level patient gate for the Patient API and the /patients pages.

The access RULE is `patient_access.evaluate` (care-unit affiliation vs the
patient's clinic organisations, #981). This module adds what the Patient
routes need around it: who may ask at all (a person or service account that
is professional/SU, never a provider token or a patient login), the audit row
on refusal, and the scoping of a patient LIST.
"""
import re

from flask import current_app, g, request

from app.services import patient_access, patient_service
from app.services.audit_service import log_event
from app.services.auth_service import (get_current_access_blob,
                                       get_current_user_guid)
from app.services.reform_scope import caller_org_ids

# The guid is pasted into an eps URL, so nothing that could re-shape it.
_GUID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')

_MESSAGES = {
    'provider_token': 'Provider tokens may not read patient records.',
    'not_professional': 'Professional or service access required.',
    'patient_not_found': 'Patient not found',
    'ips_lookup_failed': 'Could not verify patient affiliation; try again shortly.',
    'patient_org_mismatch': ('Patient is not assigned to any clinic in your '
                             'organisations (PDL Ch 4 §§ 1-2).'),
}


def _refusal(verb, reason, status, code, patient_guid=None, details=None):
    log_event(user_guid=get_current_user_guid(),
              action=f'patient.{verb}.denied', resource_type='Patient',
              resource_guid=patient_guid, data_subject_guid=patient_guid,
              ip_address=request.remote_addr,
              details={'reason': reason, **(details or {})})
    return {'code': code, 'message': _MESSAGES[reason]}, status


def _caller(verb, patient_guid=None):
    """(blob, None) for an admissible caller, else (None, refusal)."""
    if g.get('provider_pat') is not None:
        return None, _refusal(verb, 'provider_token', 403, 'forbidden', patient_guid)
    blob = get_current_access_blob()
    if not blob:
        return None, ({'code': 'unauthenticated',
                       'message': 'Authentication required'}, 401)
    if not (blob.get('is_su_admin')
            or blob.get('user_type') in ('professional', 'service')):
        return None, _refusal(verb, 'not_professional', 403, 'forbidden', patient_guid)
    return blob, None


def check_patient(patient_guid, verb):
    """None when the caller may reach this patient, else (body, status)."""
    if current_app.config.get('AUTH_DISABLED'):
        return None
    blob, refused = _caller(verb, patient_guid)
    if refused:
        return refused
    if not _GUID_RE.match(patient_guid or ''):
        return _refusal(verb, 'patient_not_found', 404, 'not_found')
    decision = patient_access.evaluate(blob, patient_guid)
    patient_access.note_subject(patient_guid)
    if not decision.allowed:
        return _refusal(verb, decision.reason, decision.status, decision.code,
                        patient_guid, decision.details)
    if decision.is_su and verb in ('update', 'delete'):
        log_event(user_guid=get_current_user_guid(),
                  action=f'patient.{verb}.admin_bypass', resource_type='Patient',
                  resource_guid=patient_guid, data_subject_guid=patient_guid,
                  ip_address=request.remote_addr,
                  details={'reason': 'caller_is_su_admin'})
    return None


def _assigned_patients(blob):
    """(ids, complete) for the patients of the caller's clinics.

    `complete` is True when every record carried the FHIR resource id, so an id
    that is not in `ids` can be rejected without asking eps again.
    """
    orgs = set(caller_org_ids(blob))
    ids, complete = set(), True
    if not orgs:
        return ids, True
    for clinic in patient_service.list_clinics():
        if clinic.get('organisation_guid') not in orgs or not clinic.get('guid'):
            continue
        for p in patient_service.list_clinic_patients(clinic['guid']):
            ids.update(str(p[k]) for k in ('guid', 'id', 'resource_id') if p.get(k))
            complete = complete and bool(p.get('resource_id'))
    return ids, complete


def scope_patient_list(data):
    """Cut an eps patient search result down to the caller's own patients.

    Returns (data, 200) or (error_body, status). Fails closed: if eps cannot
    say who the caller's patients are, nothing is returned.
    """
    if current_app.config.get('AUTH_DISABLED'):
        return data, 200
    blob, refused = _caller('list')
    if refused:
        return refused
    if blob.get('is_su_admin'):
        return data, 200

    unavailable = ({'code': 'upstream_error',
                    'message': _MESSAGES['ips_lookup_failed']}, 502)
    try:
        ids, complete = _assigned_patients(blob)
    except patient_service.PatientListUnavailable as e:
        current_app.logger.error('patient list scope: %s', e)
        return unavailable

    orgs = set(caller_org_ids(blob))

    def mine(resource):
        if resource.get('resourceType', 'Patient') != 'Patient':
            return False
        pid = str(resource.get('id') or resource.get('guid') or '')
        if pid in ids:
            return True
        if complete or not orgs or not _GUID_RE.match(pid):
            return False
        decision = patient_access.evaluate(blob, pid)
        if decision.status == 502:
            raise patient_service.PatientListUnavailable(decision.reason)
        return decision.allowed

    try:
        if isinstance(data, list):
            return [p for p in data if mine(p)], 200
        entries = [e for e in data.get('entry', []) if mine(e.get('resource', e))]
    except patient_service.PatientListUnavailable as e:
        current_app.logger.error('patient list scope: %s', e)
        return unavailable
    # `total` and `link` describe the unscoped result; do not pass them on.
    scoped = {k: v for k, v in data.items() if k not in ('entry', 'total', 'link')}
    scoped.update(entry=entries, total=len(entries))
    return scoped, 200
