"""API endpoints for the provider subscription feed.

These endpoints are consumed by provider.pdhc instances polling
for dispatched requests addressed to them."""

from flask import Blueprint, current_app, g, jsonify, request
from app.middleware.auth_middleware import requires_auth
from app.models.dispatch_models import DispatchRequest
from app.services import request_feed_service
from app.services.auth_service import get_current_access_blob
from app.services.reform_scope import caller_org_ids
from app.services.audit_service import audit_read, log_event
from app.services.html_sanitizer import clean_html

requests_bp = Blueprint('requests_api', __name__)


def _provider_identity(scope):
    """Which providers may this caller act as? From the credential, never
    from the request.

    Returns (allowed, None) where `allowed` is a set of provider guids, or
    None for unrestricted (SU admin, AUTH_DISABLED); else (None, refusal).
    A PAT acts as its own org and needs `scope`. A professional acts for the
    care units they are affiliated to; a service account may also name its
    SSO `organization_ids`.
    """
    if current_app.config.get('AUTH_DISABLED'):
        return None, None
    pat = g.get('provider_pat')
    if pat is not None:
        if not pat.has_scope(scope):
            return None, _forbidden(f'Token missing required scope: {scope}')
        return {pat.provider_org_guid}, None
    blob = get_current_access_blob() or {}
    if blob.get('is_su_admin'):
        return None, None
    orgs = set()
    if blob.get('user_type') in ('professional', 'service'):
        orgs.update(caller_org_ids(blob))
    if blob.get('user_type') == 'service':
        orgs.update(o for o in (blob.get('organization_ids') or []) if o)
    if not orgs:
        return None, _forbidden('No provider organisation on these credentials')
    return orgs, None


def _forbidden(message):
    return jsonify({'code': 'unauthorized', 'message': message}), 403


def _owned_or_404(request_guid, allowed):
    """Someone else's request answers exactly like a missing one."""
    if allowed is None:
        return None
    row = DispatchRequest.query.filter_by(guid=request_guid).first()
    if row and row.provider_guid in allowed:
        return None
    return jsonify({'code': 'not_found',
                    'message': f'Request {request_guid} not found'}), 404


@requests_bp.route('/requests', methods=['GET'])
@requires_auth
@audit_read('request.list', resource_type='ServiceRequest')
def list_requests():
    """List dispatched requests for a provider.

    Query params:
        provider_guid: The provider to filter on. Optional when the
            credential names exactly one provider; it may only narrow to a
            provider the credential already holds.
        since: ISO-8601 datetime — only return requests updated after this.
        cursor: Opaque cursor for pagination.
        status: Filter by dispatch status.
        _count: Max results (default 100).
    """
    allowed, refused = _provider_identity('read')
    if refused:
        return refused
    provider_guid = request.args.get('provider_guid')
    if allowed is not None:
        if not provider_guid and len(allowed) == 1:
            provider_guid = next(iter(allowed))
        elif provider_guid and provider_guid not in allowed:
            return _forbidden('provider_guid does not belong to these credentials')
    if not provider_guid:
        return jsonify({
            'code': 'bad_request',
            'message': 'provider_guid query parameter is required',
        }), 400

    provider_guid = clean_html(provider_guid)
    since = request.args.get('since')
    cursor = request.args.get('cursor')
    status = request.args.get('status')
    limit = min(int(request.args.get('_count', 100)), 500)

    data = request_feed_service.list_requests_for_provider(
        provider_guid=provider_guid,
        since=since,
        cursor=cursor,
        status=status,
        limit=limit,
    )

    return jsonify(data), 200


@requests_bp.route('/requests/<request_guid>', methods=['GET'])
@requires_auth
@audit_read('request.read', resource_type='ServiceRequest', guid_arg='request_guid')
def get_request(request_guid):
    """Get a single dispatched request by GUID."""
    request_guid = clean_html(request_guid)
    allowed, refused = _provider_identity('read')
    if refused:
        return refused
    missing = _owned_or_404(request_guid, allowed)
    if missing:
        return missing
    data, status = request_feed_service.get_single_request(request_guid)
    return jsonify(data), status


@requests_bp.route('/requests/<request_guid>/status', methods=['PUT'])
@requires_auth
def update_request_status(request_guid):
    """Update the provider-side status on a dispatched request.

    Body:
        provider_guid: Must match the request's provider and, outside
            AUTH_DISABLED, a provider the credential holds. Optional when the
            credential names exactly one.
        status (required): One of: acknowledged, in_progress, completed, rejected.
    """
    request_guid = clean_html(request_guid)
    payload = request.get_json(silent=True)
    if not payload:
        return jsonify({'code': 'bad_request', 'message': 'Request body required'}), 400

    allowed, refused = _provider_identity('write')
    if refused:
        return refused
    provider_guid = payload.get('provider_guid')
    if allowed is not None:
        if not provider_guid and len(allowed) == 1:
            provider_guid = next(iter(allowed))
        elif provider_guid and provider_guid not in allowed:
            return _forbidden('provider_guid does not belong to these credentials')
    new_status = payload.get('status')

    if not provider_guid or not new_status:
        return jsonify({
            'code': 'bad_request',
            'message': 'provider_guid and status are required',
        }), 400

    provider_guid = clean_html(provider_guid)
    new_status = clean_html(new_status)

    missing = _owned_or_404(request_guid, allowed)
    if missing:
        return missing

    data, status_code = request_feed_service.update_provider_status(
        request_guid=request_guid,
        provider_guid=provider_guid,
        new_status=new_status,
    )

    if status_code == 200:
        log_event(
            user_guid=provider_guid,
            action='request.status_update',
            resource_type='DispatchRequest',
            resource_guid=request_guid,
            details={'new_status': new_status, 'provider_guid': provider_guid},
            ip_address=request.remote_addr,
        )

    return jsonify(data), status_code
