"""Core ServiceRequest CRUD and workflow orchestration."""

import logging
from datetime import datetime, timezone
from app import db
from app.models.security_models import ProviderAccessToken
from app.models.service_request_models import ServiceRequest, ServiceRequestContractMatch, ServiceRequestForm
from app.services import action_limits, clinical_note
from app.services import patient_service, plan_definition_service, form_service
from app.services import context_service
from app.services.fhir_builder_service import build_service_request_resource, build_patient_excerpt
from app.services.audit_service import log_event
from app.services import scope_service
from app.services import ips_client
from app.services import sr_journal
from app.services.versioning import note_change, ServiceRequestLocked

#: #1054: the 409 an edit of a sent order answers with (sketch section 6:
#: after draft only status and note change; anything else is a new order).
def _locked(sr, fields):
    return ServiceRequestLocked(sr.guid, fields).as_response(), 409

logger = logging.getLogger(__name__)


def validate_journal_fields(payload, patient_guid, own_guid=None):
    """#1054: the JournalBestallning fields of a create or draft edit, normalised.
    Returns (fields, None) or (None, (error_body, status)). Only keys present in
    `payload` are returned, so a draft edit changes only what it names."""
    out = {}
    try:
        if 'reason' in payload:
            out['reason'] = sr_journal.normalise_reason(payload.get('reason'))
        enc_key = 'encounter_guid' if 'encounter_guid' in payload else (
            'encounter' if 'encounter' in payload else None)
        if enc_key:
            out['encounter_guid'] = sr_journal.normalise_encounter(payload.get(enc_key))
        si_key = 'supporting_info' if 'supporting_info' in payload else (
            'supportingInfo' if 'supportingInfo' in payload else None)
        if si_key:
            out['supporting_info'] = sr_journal.normalise_supporting_info(payload.get(si_key))
        if 'replaces' in payload:
            out['replaces'] = sr_journal.normalise_replaces(payload.get('replaces'))
    except sr_journal.JournalFieldInvalid as e:
        return None, ({'code': e.code, 'message': str(e)}, 400)
    for g in out.get('replaces') or []:
        if g == own_guid:
            return None, ({'code': 'replaces_self',
                           'message': 'an order cannot replace itself'}, 400)
        old = ServiceRequest.query.filter_by(guid=g).first()
        if old is None:
            return None, ({'code': 'replaces_not_found',
                           'message': f'replaces: ServiceRequest {g} not found'}, 404)
        if old.patient_guid != patient_guid:
            return None, ({'code': 'replaces_other_patient',
                           'message': f'replaces: ServiceRequest {g} is about another patient'}, 409)
        if old.status == 'draft':
            return None, ({'code': 'replaces_draft',
                           'message': f'ServiceRequest {g} is a draft; edit it instead of '
                                      'replacing it'}, 409)
        if old.status in ('revoked', 'entered-in-error'):
            return None, ({'code': 'replaces_terminal',
                           'message': f'ServiceRequest {g} is already {old.status}'}, 409)
    return out, None


def create_service_request(patient_guid, plan_definition_guid, user_guid, org_guid=None,
                           user_name=None, org_name=None,
                           contract_guid=None, notes=None, ip_address=None,
                           journal=None):
    """Create a draft ServiceRequest by fetching patient + PlanDefinition data.

    `journal` (#1054): the dict of create-payload keys reason, encounter_guid,
    replaces, supporting_info. Validated before anything is fetched.

    Returns:
        tuple: (result_dict, status_code)
    """
    journal_fields, err = validate_journal_fields(journal or {}, patient_guid)
    if err:
        log_event(user_guid=user_guid, action='service_request.create.refused',
                  resource_type='ServiceRequest', data_subject_guid=patient_guid,
                  details={'reason': err[0]['code']}, ip_address=ip_address)
        return err
    # Fetch patient from IPS
    patient_data, patient_status = patient_service.get_patient(patient_guid)
    if patient_status != 200:
        return {'code': 'patient_error', 'message': f'Could not fetch patient: {patient_data}'}, patient_status

    # Fetch PlanDefinition from Plan
    plandef_data, plandef_status = plan_definition_service.get_plan_definition(plan_definition_guid)
    if plandef_status != 200:
        return {'code': 'plandef_error', 'message': f'Could not fetch PlanDefinition: {plandef_data}'}, plandef_status

    # Contract scope check (ticket #135 / provider integration guide Phase G).
    # If contract_guid is set, refuse to author the SR when any concept in
    # the plan falls outside the contract's request_scope, or when the
    # contract is revoked/terminated/cancelled.
    if contract_guid:
        verdict, payload = scope_service.validate_snapshot_against_scope(
            plandef_data, contract_guid,
        )
        if verdict == 'contract_inactive':
            log_event(
                user_guid=user_guid,
                action='service_request.create.rejected',
                resource_type='Contract',
                resource_guid=contract_guid,
                details={
                    'reason': 'CONTRACT_INACTIVE',
                    'contract_status': payload.get('status'),
                    'patient_guid': patient_guid,
                    'plan_definition_guid': plan_definition_guid,
                },
                ip_address=ip_address,
            )
            return {
                'code': 'CONTRACT_INACTIVE',
                'message': f'Contract is {payload.get("status", "inactive")}',
            }, 403
        if verdict == 'out_of_scope':
            log_event(
                user_guid=user_guid,
                action='service_request.create.rejected',
                resource_type='Contract',
                resource_guid=contract_guid,
                details={
                    'reason': 'SCOPE_VIOLATION',
                    'out_of_scope_concept_guids':
                        payload.get('out_of_scope_concept_guids'),
                    'patient_guid': patient_guid,
                    'plan_definition_guid': plan_definition_guid,
                },
                ip_address=ip_address,
            )
            return {
                'code': 'SCOPE_VIOLATION',
                'message': "PlanDefinition references concepts outside the "
                           "contract's request_scope",
                'out_of_scope_concept_guids':
                    payload.get('out_of_scope_concept_guids'),
            }, 403

    patient_excerpt = build_patient_excerpt(patient_data)

    # #583: stamp each transaction with its concept's full definition
    # (response_type, response_type_name, unit) so the stored request is
    # self-describing and does not depend on a live plan.pdhc to be
    # interpreted later. No-op if plan.pdhc is unreachable.
    plandef_data = context_service.enrich_snapshot_concepts(plandef_data)

    # #774/#768: the organisation the PATIENT is affiliated with in ips, taken
    # NOW because ips keeps no assignment history — `patient_clinic_assignments`
    # has `assigned_at` and no end timestamp, so asking later returns today's
    # answer for an old request.
    #
    # Deliberately NOT `org_guid` below: that is the REQUESTER. Operator,
    # 2026-10-06: "requesting clinic is not the same as the patient affiliation
    # clinic." Two columns because they are two facts.
    #
    # Operator 2026-10-07: this REFUSES rather than storing NULL. #735 requires
    # the organisation on every datapoint, and a row without it is both
    # non-compliant and invisible to every org-scoped reader — collected, then
    # unreadable by whoever collected it. Several organisations resolve by
    # requesting_org_guid, which #226 already forces a multi-org caller to state
    # explicitly, so the tie-break is the caller's own declaration rather than
    # a rule invented here.
    try:
        patient_org_guid = patient_service.resolve_patient_org_guid(
            patient_guid, requesting_org_guid=org_guid)
    except patient_service.PatientOrgUnresolved as e:
        log_event(
            user_guid=user_guid,
            action='service_request.create.refused',
            resource_type='ServiceRequest',
            data_subject_guid=patient_guid,
            details={**e.as_details(),
                     'plan_definition_guid': plan_definition_guid,
                     'requesting_org_guid': org_guid},
            ip_address=ip_address,
        )
        # 404 for an unknown patient and 502 for an unreachable ips keep the
        # meanings the #779 gate already established on this route; the two
        # genuinely new refusals are 409, because the request is well-formed
        # and the platform's state is what blocks it.
        status = {'patient_not_found': 404,
                  'ips_unavailable': 502}.get(e.code, 409)
        return {'code': e.code, 'message': e.message}, status

    # 2026-11-19: the request is grounded in the patient's CarePlan for this
    # PlanDefinition (one shared plan per patient+plandef; created if none open).
    from app.services.care_plan_link import ensure_care_plan
    snapshot = action_limits.stamp_recommended(plandef_data)
    care_plan, care_plan_created = ensure_care_plan(
        patient_guid=patient_guid, plan_definition_guid=plan_definition_guid,
        snapshot=snapshot, created_by=user_guid)

    sr = ServiceRequest(
        status='draft',
        care_plan_guid=care_plan.guid,
        patient_guid=patient_guid,
        patient_org_guid=patient_org_guid,
        patient_excerpt=patient_excerpt,
        plan_definition_guid=plan_definition_guid,
        plan_definition_snapshot=snapshot,
        contract_guid=contract_guid,
        requester_user_guid=user_guid,
        requester_user_name=user_name,
        requester_org_guid=org_guid,
        requester_org_name=org_name,
        notes=notes,
        **journal_fields,
    )
    db.session.add(sr)
    db.session.commit()

    log_event(
        user_guid=user_guid,
        action='service_request.create',
        resource_type='ServiceRequest',
        resource_guid=sr.guid,
        details={'patient_guid': patient_guid,
                 'plan_definition_guid': plan_definition_guid,
                 # recorded so an absent affiliation is visible in the audit
                 # rather than only as a NULL column (#774)
                 'patient_org_guid': patient_org_guid,
                 'patient_org_resolved': patient_org_guid is not None,
                 'care_plan_guid': care_plan.guid,
                 'care_plan_created': care_plan_created,
                 'replaces': sr.replaces or [],
                 'encounter_guid': sr.encounter_guid},
        ip_address=ip_address,
    )

    # Ticket #152: now that the SR exists, enqueue an outbound
    # service_request.dispatched webhook for every provider org that
    # has an active push-mode PAT on this contract. Best-effort —
    # failures here must NOT roll back the SR commit, only get logged.
    if contract_guid:
        _enqueue_dispatch_webhooks(sr, contract_guid)

    return sr.to_dict(), 201


def _enqueue_dispatch_webhooks(sr, contract_guid):
    """For each active push-mode PAT on this contract, enqueue a
    service_request.dispatched webhook (ticket #152).

    Looks up ProviderAccessToken rows directly — one PAT per
    provider_org_guid + contract pair. delivery_mode='push' with a
    non-empty push_endpoint_url is the precondition for getting a
    webhook; poll-mode providers will see the SR via /provider/feed
    instead.
    """
    try:
        from app.services.webhook_dispatcher import (
            enqueue_service_request_dispatched,
        )
        pats = ProviderAccessToken.query.filter_by(
            contract_guid=contract_guid,
            delivery_mode='push',
            status='active',
        ).all()
        for pat in pats:
            url = pat.push_endpoint_url
            if not url:
                continue
            try:
                enqueue_service_request_dispatched(
                    sr, pat.provider_org_guid, url,
                )
            except Exception as e:
                # One bad provider must not break the whole fan-out
                logger.exception(
                    'dispatcher enqueue failed for sr=%s org=%s: %s',
                    sr.guid, pat.provider_org_guid, e,
                )
    except Exception as e:
        # Defensive — service-request creation is the load-bearing
        # transaction; webhook enqueue is opportunistic.
        logger.exception(
            'webhook enqueue fan-out failed for sr=%s contract=%s: %s',
            sr.guid, contract_guid, e,
        )


def get_service_request(guid):
    """Get a single ServiceRequest by GUID.

    Spärr (PDL Ch 4 § 4 / ticket #228): if the patient has an active
    block whose source_scope_id matches the SR's requester_org_guid,
    return 404 — the SR row reveals the patient was the subject of a
    service request from the blocked org, which is the same privacy
    boundary as the underlying observation read.
    """
    sr = ServiceRequest.query.filter_by(guid=guid).first()
    if not sr:
        return {'code': 'not_found', 'message': 'ServiceRequest not found'}, 404
    if not ips_client.is_sr_visible(sr):
        return {'code': 'not_found', 'message': 'ServiceRequest not found'}, 404
    return sr.to_dict(), 200


def list_service_requests(user_guid=None, org_guids=None, is_su_admin=False,
                          status_filter=None, include_archived=False, page=1, per_page=50):
    """List ServiceRequests, filtered by CARE UNIT for non-SU users.

    `org_guids` is EVERY unit the caller is affiliated to (caller_org_ids),
    not the first one: the main rule (operator 2026-11-13) affiliates a
    professional to several units, and taking `[0]` hid the requests of all
    but one of them.

    A non-SU caller with NO unit gets an EMPTY page, here, in the service.
    It used to be `if not is_su_admin and org_guid:`, which SKIPPED the filter
    for a caller without one and showed every ServiceRequest. #991 closed
    that on the API route only; the two web lists still widened. Absence of
    an affiliation must narrow, never widen — so the rule lives where no
    caller can forget it.

    Spärr (PDL Ch 4 § 4 / ticket #228): after org-scoping, drop SRs
    whose patient has blocked the SR's requester_org. The IPS lookup
    is batched per unique patient_guid in the page and cache-bounded
    at 30 s TTL.
    """
    query = ServiceRequest.query

    if not is_su_admin:
        units = sorted({str(g) for g in (org_guids or ()) if g})
        if not units:
            return {'items': [], 'total': 0, 'page': page, 'per_page': per_page}, 200
        query = query.filter(ServiceRequest.requester_org_guid.in_(units))

    if status_filter:
        query = query.filter_by(status=status_filter)
    elif not include_archived:
        query = query.filter(ServiceRequest.status.notin_(['archived', 'revoked']))

    query = query.order_by(ServiceRequest.created_at.desc())
    # Apply spärr filter after the query: the filter is per-patient (not
    # per-org) and would be expensive to push into SQL. We fetch the
    # page first, then drop blocked SRs. The visible count may be < the
    # page cap; the caller should treat per_page as a soft upper bound.
    items = query.offset((page - 1) * per_page).limit(per_page).all()
    if items:
        # One cached ips /blocks/check per unique (patient, requester_org).
        items = ips_client.filter_visible_srs(items)
    # Total uses an unfiltered count for pagination math — exposing
    # the blocked count would itself leak "the patient has blocks";
    # the page is smaller than total when spärr fires, which is the
    # correct privacy behaviour.
    total = query.count()

    return {
        'items': [sr.to_dict() for sr in items],
        'total': total,
        'page': page,
        'per_page': per_page,
    }, 200


def update_plan_definition_snapshot(guid, edited_snapshot, user_guid=None, ip_address=None):
    """Update the editable PlanDefinition snapshot. Only allowed in draft status."""
    sr = ServiceRequest.query.filter_by(guid=guid).first()
    if not sr:
        return {'code': 'not_found', 'message': 'ServiceRequest not found'}, 404
    if sr.status != 'draft':
        return _locked(sr, ['plan_definition_snapshot'])

    try:
        merged, changes = action_limits.merge_edit(sr.plan_definition_snapshot, edited_snapshot)
    except action_limits.InvalidActionLimit as e:
        return {'code': 'invalid_action_limit', 'message': str(e)}, 400
    try:
        clinical_note.validate(merged)
    except clinical_note.InvalidNoteHeader as e:
        return {'code': 'invalid_note_header', 'message': str(e)}, 400
    clinical_note.stamp(merged)
    note_change(sr, user_guid, 'draft edit: PlanDefinition snapshot', 'edit_plandef')
    sr.plan_definition_snapshot = merged
    db.session.commit()

    log_event(
        user_guid=user_guid,
        action='service_request.edit_plandef',
        resource_type='ServiceRequest',
        resource_guid=sr.guid,
        data_subject_guid=sr.patient_guid,
        details={'action_limit_changes': changes},
        ip_address=ip_address,
    )

    return sr.to_dict(), 200


def finalize_service_request(guid, user_guid=None, ip_address=None):
    """Finalize a draft ServiceRequest: build FHIR resource, set status to active."""
    sr = ServiceRequest.query.filter_by(guid=guid).first()
    if not sr:
        return {'code': 'not_found', 'message': 'ServiceRequest not found'}, 404
    if sr.status != 'draft':
        return {'code': 'invalid_status', 'message': 'Can only finalize a draft ServiceRequest'}, 400

    # #1054 bestallning-1: a JOURNAL order (one that names its encounter,
    # plan D2) states its question - as a reason or a note. Ordinary platform
    # orders without an encounter are not held to it (yet).
    if sr.encounter_guid and not sr_journal.reason_or_note_present(sr):
        return {'code': 'reason_or_note_required',
                'message': 'A journal order (with an encounter) needs a reason or a '
                           'note before it is sent (bestallning-1).'}, 409
    # the orders this one replaces must still be revocable now
    replaced = []
    for g in sr.replaces or []:
        old = ServiceRequest.query.filter_by(guid=g).first()
        if old is None or old.patient_guid != sr.patient_guid:
            return {'code': 'replaces_not_found',
                    'message': f'replaces: ServiceRequest {g} not found'}, 409
        if old.status in ('active', 'on-hold'):
            if ServiceRequestContractMatch.query.filter_by(
                    service_request_guid=g, status='accepted').count():
                return {'code': 'replaced_has_accepted',
                        'message': f'ServiceRequest {g} has an accepted provider match '
                                   'and cannot be revoked; it cannot be replaced'}, 409
            replaced.append(old)

    note_change(sr, user_guid, 'finalized: sent', 'finalize')
    # Snapshot attached forms (freeze Questionnaire + render-ready at point-of-issue)
    for srf in sr.forms:
        # #1043: a Questionnaire attached from request.pdhc's own registry was
        # frozen at attach time and is unknown to plan.pdhc's form catalogue.
        if srf.questionnaire_url:
            continue
        q_data, q_status = form_service.get_questionnaire(srf.form_guid)
        if q_status == 200:
            srf.form_snapshot = q_data
        rr_data, rr_status = form_service.get_render_ready(srf.form_guid)
        if rr_status == 200:
            srf.render_ready_snapshot = rr_data

    # Build the FHIR R5 ServiceRequest with contained CarePlan + Questionnaires
    sr.fhir_resource = build_service_request_resource(sr)
    sr.status = 'active'

    # #984: each diagnosis-review step becomes its own active ServiceRequest
    # (performer: clinician, in icd11.pdhc), in the same transaction. A step
    # without its required code scope refuses the finalize, by name, before
    # anything is written.
    from app.services import diagnosis_review
    try:
        children = diagnosis_review.create_for_order(
            sr, user_guid=user_guid, ip_address=ip_address)
    except diagnosis_review.DiagnosisReviewStepInvalid as e:
        db.session.rollback()
        return {'code': e.code, 'message': str(e)}, 409
    # #1054: the replaced orders are revoked in the same transaction, each
    # leaving a version that says by which order.
    revoked_reviews = []
    for old in replaced:
        revoked_reviews += _revoke(old, user_guid,
                                   f'ersatt av beställning {sr.guid}',
                                   action='replaced')
    db.session.commit()

    details = {}
    if children:
        details['diagnosis_review_guids'] = [c.guid for c in children]
    if replaced:
        details['replaced'] = [o.guid for o in replaced]
    log_event(
        user_guid=user_guid,
        action='service_request.finalize',
        resource_type='ServiceRequest',
        resource_guid=sr.guid,
        data_subject_guid=sr.patient_guid,
        details=details or None,
        ip_address=ip_address,
    )
    from app.services import patient_channel_service
    for old in replaced:
        patient_channel_service.audit_revoked(
            old, getattr(old, '_revoked_patient_deliveries', []), user_guid,
            f'order replaced by {sr.guid}')
        log_event(user_guid=user_guid, action='service_request.revoke',
                  resource_type='ServiceRequest', resource_guid=old.guid,
                  data_subject_guid=old.patient_guid,
                  details={'reason': f'replaced by {sr.guid}', 'replaced_by': sr.guid,
                           'diagnosis_reviews_revoked': [c.guid for c in revoked_reviews]},
                  ip_address=ip_address)

    return sr.to_dict(), 200


def archive_service_request(guid, user_guid=None, ip_address=None):
    """Archive a ServiceRequest."""
    sr = ServiceRequest.query.filter_by(guid=guid).first()
    if not sr:
        return {'code': 'not_found', 'message': 'ServiceRequest not found'}, 404
    if sr.status == 'archived':
        return {'code': 'already_archived', 'message': 'Already archived'}, 400
    if sr.status in ('revoked', 'entered-in-error'):
        # #1054: a revoked order stays revoked (it used to become archived).
        return {'code': 'status_transition_refused',
                'message': f'A {sr.status} ServiceRequest cannot be archived'}, 409

    note_change(sr, user_guid, 'archived', 'archive')
    sr.status = 'archived'
    # #1072: an archived order leaves the patient app too.
    from app.services import patient_channel_service
    ended = patient_channel_service.revoke_open_deliveries(sr)
    db.session.commit()
    patient_channel_service.audit_revoked(sr, ended, user_guid, 'order archived')

    log_event(
        user_guid=user_guid,
        action='service_request.archive',
        resource_type='ServiceRequest',
        resource_guid=sr.guid,
        data_subject_guid=sr.patient_guid,
        ip_address=ip_address,
    )

    return sr.to_dict(), 200


def _annotate(sr, text, user_guid, kind='note'):
    """Append a post-draft note (#1054). A NEW list is assigned, so the ORM
    sees the change (an in-place append to a JSON column is invisible)."""
    sr.annotations = list(sr.annotations or []) + [{
        'text': text, 'time': datetime.now(timezone.utc).isoformat(),
        'author_guid': user_guid, 'kind': kind}]


def _revoke(sr, user_guid, reason, action='revoke'):
    """Revoke `sr` and its open diagnosis reviews; no commit. The reason is
    recorded as a note on the order (sketch section 6: "Orsak i note") and as the
    change reason of the version it ends. Returns the revoked reviews."""
    note_change(sr, user_guid, reason or 'revoked', action)
    if reason:
        _annotate(sr, f'Makulerad: {reason}', user_guid, kind='revocation')
    sr.status = 'revoked'
    # #984: an order's open diagnosis reviews go with it — a revoked order
    # must not leave a clinician's task active in icd11.pdhc. Completed ones
    # are history and stay as they are.
    from app.services import diagnosis_review
    with db.session.no_autoflush:
        open_reviews = ServiceRequest.query.filter(
            ServiceRequest.based_on_guid == sr.guid,
            ServiceRequest.kind == diagnosis_review.KIND,
            ServiceRequest.status.in_(('draft', 'active')),
        ).all()
    for child in open_reviews:
        note_change(child, user_guid, f'order ServiceRequest/{sr.guid} revoked',
                    'revoke_cascade')
        child.status = 'revoked'
        child.fhir_resource = diagnosis_review.build_fhir_resource(child)
    # #1072: and its open patient delivery, so the task leaves the patient app.
    from app.services import patient_channel_service
    sr._revoked_patient_deliveries = patient_channel_service.revoke_open_deliveries(sr)
    return open_reviews


def revoke_service_request(guid, user_guid=None, ip_address=None, reason=None):
    """Revoke/cancel (makulera) a ServiceRequest. Only if no matches are
    accepted. `reason` (#1054) is required for a journal order (one with an
    encounter) and recorded on the order and its version history."""
    sr = ServiceRequest.query.filter_by(guid=guid).first()
    if not sr:
        return {'code': 'not_found', 'message': 'ServiceRequest not found'}, 404
    reason = (reason or '').strip() or None
    if sr.status in ('revoked', 'entered-in-error'):
        return {'code': 'status_transition_refused',
                'message': f'ServiceRequest is already {sr.status}'}, 409

    accepted = ServiceRequestContractMatch.query.filter_by(
        service_request_guid=guid, status='accepted'
    ).count()
    if accepted > 0:
        return {'code': 'has_accepted', 'message': 'Cannot revoke — has accepted matches'}, 400
    if sr.encounter_guid and not reason:
        return {'code': 'revocation_reason_required',
                'message': 'A journal order is revoked with a reason (makulering).'}, 400

    open_reviews = _revoke(sr, user_guid, reason)
    db.session.commit()
    from app.services import patient_channel_service
    patient_channel_service.audit_revoked(
        sr, getattr(sr, '_revoked_patient_deliveries', []), user_guid, 'order revoked')

    details = {}
    if open_reviews:
        details['diagnosis_reviews_revoked'] = [c.guid for c in open_reviews]
    if reason:
        details['reason'] = reason
    log_event(
        user_guid=user_guid,
        action='service_request.revoke',
        resource_type='ServiceRequest',
        resource_guid=sr.guid,
        data_subject_guid=sr.patient_guid,
        details=details or None,
        ip_address=ip_address,
    )

    return sr.to_dict(), 200


#: draft-only keys a PATCH may set (#1054); `note` is allowed in every status.
DRAFT_PATCH_KEYS = frozenset({'notes', 'priority', 'reason', 'encounter_guid', 'encounter',
                              'supporting_info', 'supportingInfo', 'replaces'})
PRIORITIES = frozenset({'routine', 'urgent', 'asap', 'stat'})


def patch_service_request(guid, payload, user_guid=None, ip_address=None):
    """#1054: change an order. In draft: the keys in DRAFT_PATCH_KEYS, and
    `note`. After draft: ONLY `note`, which is APPENDED (author, time) - any
    other key is 409 service_request_locked with how to replace the order.
    Status changes have their own routes (finalize / archive / revoke)."""
    sr = ServiceRequest.query.filter_by(guid=guid).first()
    if not sr:
        return {'code': 'not_found', 'message': 'ServiceRequest not found'}, 404
    if not isinstance(payload, dict) or not payload:
        return {'code': 'bad_request', 'message': 'a JSON object body is required'}, 400
    if 'status' in payload:
        return {'code': 'use_status_route',
                'message': 'status changes through /finalize, /archive or /revoke'}, 400
    keys = set(payload) - {'note'}
    unknown = keys - DRAFT_PATCH_KEYS
    if sr.status != 'draft' and keys:
        return _locked(sr, keys)
    if unknown:
        return {'code': 'bad_request',
                'message': f'unknown field(s): {", ".join(sorted(unknown))}'}, 400
    note = payload.get('note')
    if note is not None and (not isinstance(note, str) or not note.strip()):
        return {'code': 'bad_request', 'message': 'note must be non-empty text'}, 400

    fields, err = validate_journal_fields(
        {k: v for k, v in payload.items() if k in DRAFT_PATCH_KEYS},
        sr.patient_guid, own_guid=sr.guid)
    if err:
        return err
    if 'priority' in payload:
        if payload['priority'] not in PRIORITIES:
            return {'code': 'bad_request',
                    'message': f'priority must be one of {sorted(PRIORITIES)}'}, 400
        fields['priority'] = payload['priority']
    if 'notes' in payload:
        fields['notes'] = (payload['notes'] or None)

    note_change(sr, user_guid, 'note added' if not fields else 'draft edit',
                'add_note' if not fields else 'edit_draft')
    for k, v in fields.items():
        setattr(sr, k, v)
    if note is not None:
        _annotate(sr, note.strip(), user_guid)
    db.session.commit()
    log_event(user_guid=user_guid,
              action='service_request.add_note' if not fields else 'service_request.edit_draft',
              resource_type='ServiceRequest', resource_guid=sr.guid,
              data_subject_guid=sr.patient_guid,
              details={'fields': sorted(fields), 'note_added': note is not None,
                       'version': sr.version},
              ip_address=ip_address)
    return sr.to_dict(), 200


def check_auto_archive():
    """Archive ServiceRequests past their period_end."""
    now = datetime.now(timezone.utc)
    expired = ServiceRequest.query.filter(
        ServiceRequest.status == 'active',
        ServiceRequest.period_end.isnot(None),
        ServiceRequest.period_end < now,
    ).all()

    from app.services import patient_channel_service
    count = 0
    ended = []
    for sr in expired:
        note_change(sr, None, 'validity period ended', 'auto_archive_expired')
        sr.status = 'archived'
        ended.append((sr, patient_channel_service.revoke_open_deliveries(sr)))
        count += 1

    if count:
        db.session.commit()
        for sr, rows in ended:
            patient_channel_service.audit_revoked(sr, rows, None, 'validity period ended')
        # #1054: this status change was the one without an audit row.
        for sr in expired:
            log_event(action='service_request.auto_archive',
                      resource_type='ServiceRequest', resource_guid=sr.guid,
                      data_subject_guid=sr.patient_guid,
                      details={'reason': 'period_end_passed'})

    return count


# ---------------------------------------------------------------------------
# Form attachment CRUD
# ---------------------------------------------------------------------------

def add_form_to_request(sr_guid, form_guid, form_version=None, sort_order=0,
                        user_guid=None, ip_address=None):
    """Attach a form from the Plan catalogue to a draft ServiceRequest."""
    sr = ServiceRequest.query.filter_by(guid=sr_guid).first()
    if not sr:
        return {'code': 'not_found', 'message': 'ServiceRequest not found'}, 404
    if sr.status != 'draft':
        return _locked(sr, ['forms'])

    existing = ServiceRequestForm.query.filter_by(
        service_request_guid=sr_guid, form_guid=form_guid
    ).first()
    if existing:
        return {'code': 'duplicate', 'message': 'Form already attached to this request'}, 409

    # #1043: the guid of a Questionnaire in request.pdhc's own registry (what
    # the form pickers list next to plan's catalogue) attaches that
    # Questionnaire, frozen now, rather than asking plan.pdhc for a form.
    from app.models.service_request_models import QuestionnaireResource
    from app.services import questionnaire_service
    registry_row = QuestionnaireResource.query.filter_by(guid=form_guid).first()
    if registry_row is not None:
        return questionnaire_service.attach_row(
            sr, registry_row, sort_order=sort_order,
            user_guid=user_guid, ip_address=ip_address)

    # Fetch display title from Plan catalogue
    form_data, form_status = form_service.get_form(form_guid)
    display_title = ''
    if form_status == 200 and isinstance(form_data, dict):
        display_title = form_data.get('title', form_data.get('name', ''))

    srf = ServiceRequestForm(
        service_request_guid=sr_guid,
        form_guid=form_guid,
        form_version=form_version,
        display_title=display_title,
        sort_order=sort_order,
    )
    db.session.add(srf)
    db.session.commit()

    log_event(
        user_guid=user_guid,
        action='service_request.add_form',
        resource_type='ServiceRequest',
        resource_guid=sr_guid,
        details={'form_guid': form_guid},
        ip_address=ip_address,
    )

    return srf.to_dict(), 201


def remove_form_from_request(sr_guid, form_sr_guid, user_guid=None, ip_address=None):
    """Remove an attached form from a draft ServiceRequest."""
    sr = ServiceRequest.query.filter_by(guid=sr_guid).first()
    if not sr:
        return {'code': 'not_found', 'message': 'ServiceRequest not found'}, 404
    if sr.status != 'draft':
        return _locked(sr, ['forms'])

    srf = ServiceRequestForm.query.filter_by(guid=form_sr_guid, service_request_guid=sr_guid).first()
    if not srf:
        return {'code': 'not_found', 'message': 'Form attachment not found'}, 404

    form_guid = srf.form_guid
    db.session.delete(srf)
    db.session.commit()

    log_event(
        user_guid=user_guid,
        action='service_request.remove_form',
        resource_type='ServiceRequest',
        resource_guid=sr_guid,
        details={'form_guid': form_guid},
        ip_address=ip_address,
    )

    return {'status': 'removed'}, 200


def reorder_forms(sr_guid, ordered_guids, user_guid=None, ip_address=None):
    """Bulk-update sort_order for attached forms."""
    sr = ServiceRequest.query.filter_by(guid=sr_guid).first()
    if not sr:
        return {'code': 'not_found', 'message': 'ServiceRequest not found'}, 404
    if sr.status != 'draft':
        return _locked(sr, ['forms'])

    for idx, fg in enumerate(ordered_guids):
        srf = ServiceRequestForm.query.filter_by(guid=fg, service_request_guid=sr_guid).first()
        if srf:
            srf.sort_order = idx

    db.session.commit()

    log_event(
        user_guid=user_guid,
        action='service_request.reorder_forms',
        resource_type='ServiceRequest',
        resource_guid=sr_guid,
        ip_address=ip_address,
    )

    return {'status': 'reordered'}, 200


def list_forms_for_request(sr_guid):
    """Return ordered list of attached forms for a ServiceRequest."""
    forms = ServiceRequestForm.query.filter_by(
        service_request_guid=sr_guid
    ).order_by(ServiceRequestForm.sort_order).all()
    return {'forms': [f.to_dict() for f in forms]}, 200
