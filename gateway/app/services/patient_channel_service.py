"""#1072 — an order sent to the PATIENT, delivered by patientapp.pdhc.

Contract: plans/patientapp_patient_tasks.md, section "request.pdhc".

The patient is a special case, not a provider: no contract, no PAT, no grant,
and a patient delivery never appears on a provider feed (those read
ServiceRequestContractMatch only). gateway.pdhc reaches the three read/report
functions below over the internal key, after its own check that the patient
is listed at the care unit; what this module adds is that the delivery must
exist, be non-revoked, belong to THIS patient, and that the order is active.
Every way of failing that is the same 404, so a caller learns nothing about an
order that is not this patient's.
"""
import re
from datetime import datetime, timezone

from app import db
from app.models.service_request_models import (
    ServiceRequest, ServiceRequestPatientDelivery,
)
from app.services.audit_service import log_event

#: delivery statuses a non-revoked delivery may have
OPEN = ('sent', 'in-progress')
REPORTABLE = ('in-progress', 'completed')

_GUID_RE = re.compile(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-'
                      r'[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')

NOT_FOUND = ({'error': 'not_found'}, 404)
BAD_PATIENT = ({'error': 'invalid_patient_guid',
                'message': 'patient_guid must be a guid'}, 400)


def valid_guid(value):
    return isinstance(value, str) and bool(_GUID_RE.match(value))


def current_delivery(sr_guid):
    """The order's non-revoked delivery, or None."""
    return ServiceRequestPatientDelivery.query.filter(
        ServiceRequestPatientDelivery.service_request_guid == sr_guid,
        ServiceRequestPatientDelivery.status != 'revoked',
    ).first()


# ── sending (care side, the SR page) ────────────────────────────────────

def send_to_patient(sr_guid, user_guid=None, user_name=None, ip_address=None):
    """Send an ACTIVE order that has a patient_org_guid to its patient.

    Idempotent: a second send returns the existing delivery (200,
    already_sent=True) and creates nothing. Every call is audited.
    """
    sr = ServiceRequest.query.filter_by(guid=sr_guid).first()
    if sr is None:
        return {'code': 'not_found', 'message': 'ServiceRequest not found'}, 404
    from app.services.diagnosis_review import dispatch_refusal
    refusal = dispatch_refusal(sr)
    if refusal:
        return refusal

    def refused(code, message, status):
        log_event(user_guid=user_guid, action='service_request.send_to_patient.refused',
                  resource_type='ServiceRequest', resource_guid=sr.guid,
                  data_subject_guid=sr.patient_guid, ip_address=ip_address,
                  details={'reason': code, 'sr_status': sr.status})
        return {'code': code, 'message': message}, status

    if sr.status != 'active':
        return refused('invalid_status',
                       'Bara en aktiv beställning kan skickas till patienten.', 400)
    if not sr.patient_org_guid:
        return refused('patient_org_missing',
                       'Beställningen saknar patientens vårdenhet och kan inte '
                       'skickas till patienten.', 400)

    existing = current_delivery(sr.guid)
    if existing is not None:
        log_event(user_guid=user_guid, action='service_request.send_to_patient',
                  resource_type='ServiceRequest', resource_guid=sr.guid,
                  data_subject_guid=sr.patient_guid, ip_address=ip_address,
                  details={'delivery_guid': existing.guid, 'already_sent': True,
                           'delivery_status': existing.status})
        return {'delivery': existing.to_dict(), 'already_sent': True}, 200

    delivery = ServiceRequestPatientDelivery(
        service_request_guid=sr.guid,
        patient_guid=sr.patient_guid,
        care_unit_guid=sr.patient_org_guid,
        status='sent',
        created_by_user_guid=user_guid,
        created_by_name=user_name,
    )
    db.session.add(delivery)
    db.session.flush()

    # The derived resource now names the patient as a performer; a change
    # allowed after draft, and versioned (#1054), like a provider dispatch.
    from app.services.versioning import note_change
    from app.services.fhir_builder_service import build_service_request_resource
    note_change(sr, user_guid, 'sent to the patient (patientapp)', 'send_to_patient')
    sr.fhir_resource = build_service_request_resource(sr)
    db.session.commit()

    log_event(user_guid=user_guid, action='service_request.send_to_patient',
              resource_type='ServiceRequest', resource_guid=sr.guid,
              data_subject_guid=sr.patient_guid, ip_address=ip_address,
              details={'delivery_guid': delivery.guid, 'already_sent': False,
                       'care_unit_guid': delivery.care_unit_guid})
    return {'delivery': delivery.to_dict(), 'already_sent': False}, 201


def revoke_open_deliveries(sr, user_guid=None, reason='order revoked'):
    """Revoke the order's open (sent / in-progress) delivery; no commit.

    Called wherever an order leaves `active` (revoke, archive, auto-archive).
    A COMPLETED delivery is history and stays completed, as an order's
    completed diagnosis reviews do in the same cascade; the patient's access
    ends anyway, because every patient-channel read also requires the order
    to be active. Returns the revoked deliveries.
    """
    with db.session.no_autoflush:
        rows = ServiceRequestPatientDelivery.query.filter(
            ServiceRequestPatientDelivery.service_request_guid == sr.guid,
            ServiceRequestPatientDelivery.status.in_(OPEN),
        ).all()
    for d in rows:
        d.status = 'revoked'
        d.updated_at = datetime.now(timezone.utc)
    return rows


def audit_revoked(sr, rows, user_guid=None, reason=None):
    for d in rows:
        log_event(user_guid=user_guid, action='service_request.patient_delivery.revoked',
                  resource_type='ServiceRequest', resource_guid=sr.guid,
                  data_subject_guid=sr.patient_guid,
                  details={'delivery_guid': d.guid, 'reason': reason})


# ── the patient channel (gateway, internal key) ─────────────────────────

def _lookup(sr_guid, patient_guid):
    """(sr, delivery) for this patient's live delivery, or (None, None).
    Unknown order, no delivery, revoked delivery, another patient's order,
    or an order that is no longer active: all the same None."""
    if not valid_guid(sr_guid):
        return None, None
    sr = ServiceRequest.query.filter_by(guid=sr_guid).first()
    if sr is None or sr.status != 'active' or sr.patient_guid != patient_guid:
        return None, None
    d = current_delivery(sr.guid)
    if d is None or d.patient_guid != patient_guid:
        return None, None
    return sr, d


def list_tasks(patient_guid, ip_address=None, proxy_user_guid=None):
    # #1104: proxy_user_guid names a next-of-kin relative reading on the
    # patient's behalf. Grant enforcement is PATIENTAPP-BROKERED for v1 — the
    # patientapp verified the active eps grant before calling, and this channel
    # trusts its own service key; here we only RECORD the proxy actor so a
    # proxy read is distinguishable from the patient's own (a future hardening
    # could re-verify the grant via eps from here).
    if not valid_guid(patient_guid):
        return BAD_PATIENT
    rows = db.session.query(ServiceRequestPatientDelivery, ServiceRequest).join(
        ServiceRequest,
        ServiceRequest.guid == ServiceRequestPatientDelivery.service_request_guid,
    ).filter(
        ServiceRequestPatientDelivery.patient_guid == patient_guid,
        ServiceRequestPatientDelivery.status != 'revoked',
        ServiceRequest.patient_guid == patient_guid,
        ServiceRequest.status == 'active',
    ).order_by(ServiceRequestPatientDelivery.created_at.desc()).all()
    items = [{
        'service_request_guid': sr.guid,
        'title': (sr.plan_definition_snapshot or {}).get('title'),
        'delivery_status': d.status,
        'sr_status': sr.status,
        'is_open': sr.status == 'active',
        'period_start': sr.period_start.isoformat() if sr.period_start else None,
        'period_end': sr.period_end.isoformat() if sr.period_end else None,
        'requesting_org_name': sr.requester_org_name,
        'patient_guid': d.patient_guid,
        'care_plan_guid': sr.care_plan_guid,  # T-0011
        'care_unit_guid': d.care_unit_guid,
        'sent_at': d.created_at.isoformat() if d.created_at else None,
    } for d, sr in rows]
    log_event(action='patient_channel.tasks.listed', resource_type='ServiceRequest',
              user_guid=proxy_user_guid,
              data_subject_guid=patient_guid, ip_address=ip_address,
              details={'returned': len(items), 'source': 'gateway.pdhc',
                       'actor_type': 'proxy' if proxy_user_guid else 'patient'})
    return {'items': items}, 200


def download(sr_guid, patient_guid, ip_address=None, proxy_user_guid=None):
    """The provider download dict, without a grant (#1072).

    #1104: ``proxy_user_guid`` names a next-of-kin relative reading on the
    patient's behalf (patientapp-brokered grant, as in ``list_tasks``); it only
    changes the audit actor, never what is returned.
    """
    if not valid_guid(patient_guid):
        return BAD_PATIENT
    sr, d = _lookup(sr_guid, patient_guid)
    if sr is None:
        return NOT_FOUND
    from app.services.provider_feed_service import bundle_dict
    out = bundle_dict(sr, grant_token=None, contract_guid=None, provider_org_guid=None)
    out['delivery_status'] = d.status
    log_event(action='bundle.downloaded.patient_channel', resource_type='ServiceRequest',
              resource_guid=sr.guid, user_guid=proxy_user_guid,
              data_subject_guid=sr.patient_guid,
              ip_address=ip_address,
              details={'delivery_guid': d.guid, 'source': 'gateway.pdhc',
                       'actor_type': 'proxy' if proxy_user_guid else 'patient'})
    return out, 200


def report_status(sr_guid, body, ip_address=None, proxy_user_guid=None):
    """gateway reports the outcome of a patient report.

    `completed` is sticky: a later `in-progress` report is recorded (last_report)
    but does not reopen a completed delivery.

    #1104: a next-of-kin proxy is READ-ONLY. This path mutates the delivery and
    stores observations, so a proxy must never reach it — refused by name. The
    patientapp also hides the control, but the channel enforces it regardless of
    the caller.
    """
    body = body if isinstance(body, dict) else {}
    if proxy_user_guid:
        _pg = body.get('patient_guid')
        log_event(action='patient_channel.status.refused',
                  resource_type='ServiceRequest', resource_guid=sr_guid,
                  user_guid=proxy_user_guid, ip_address=ip_address,
                  data_subject_guid=_pg if valid_guid(_pg) else None,
                  details={'reason': 'proxy_read_only', 'source': 'gateway.pdhc'})
        return {'error': 'proxy_read_only',
                'message': 'A next-of-kin proxy is read-only and cannot '
                           'report on a task.'}, 403
    patient_guid = body.get('patient_guid')
    if not valid_guid(patient_guid):
        return BAD_PATIENT
    status = body.get('status')
    if status not in REPORTABLE:
        return {'error': 'invalid_status',
                'message': 'status must be "in-progress" or "completed"'}, 400
    sr, d = _lookup(sr_guid, patient_guid)
    if sr is None:
        return NOT_FOUND
    now = datetime.now(timezone.utc)
    previous = d.status
    if d.status != 'completed':
        d.status = status
    d.last_report_at = now
    d.last_report = {
        'status': status,
        'observations_stored': body.get('observations_stored'),
        'items_extracted': body.get('items_extracted'),
        'reported_at': now.isoformat(),
    }
    d.updated_at = now
    db.session.commit()
    log_event(action='patient_channel.status.reported', resource_type='ServiceRequest',
              resource_guid=sr.guid, data_subject_guid=sr.patient_guid,
              ip_address=ip_address,
              details={'delivery_guid': d.guid, 'from': previous, 'to': d.status,
                       'reported': status, 'source': 'gateway.pdhc',
                       'observations_stored': body.get('observations_stored'),
                       'items_extracted': body.get('items_extracted')})
    return {'delivery_status': d.status}, 200
