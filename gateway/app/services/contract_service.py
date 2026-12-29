from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
from flask import current_app

from app.services.session_headers import outbound_session_headers


def _headers():
    """Build headers for upstream Contract requests."""
    return {'Accept': 'application/fhir+json', **outbound_session_headers()}


def _contract_url(path=''):
    base = current_app.config['CONTRACT_BASE_URL'].rstrip('/')
    return f"{base}/fhir/Contract{path}"


PAGE_SIZE = 200
MAX_PAGES = 50


def _next_page_url(bundle, current_url):
    """The Bundle's `next` link, forced onto CONTRACT_BASE_URL's origin.

    The request carries session headers, so they never follow a link to
    another host (contract.pdhc may also advertise an internal one).
    """
    for link in bundle.get('link') or []:
        if link.get('relation') == 'next' and link.get('url'):
            nxt = urlsplit(urljoin(current_url, link['url']))
            base = urlsplit(_contract_url())
            return urlunsplit((base.scheme, base.netloc, nxt.path, nxt.query, ''))
    return None


def list_contracts():
    """List ALL contracts from contract.pdhc, following Bundle pages."""
    url = f'{_contract_url()}?_count={PAGE_SIZE}'
    contracts, seen = [], set()
    try:
        for _page in range(MAX_PAGES):
            resp = requests.get(url, headers=_headers(), timeout=15)
            resp.raise_for_status()
            data = resp.json()
            added = 0
            for entry in data.get('entry', []):
                resource = entry.get('resource', entry)
                key = resource.get('id')
                if key is not None and key in seen:
                    continue
                seen.add(key)
                contracts.append(resource)
                added += 1
            url = _next_page_url(data, url)
            # A page with nothing new means the server is repeating itself.
            if not url or not added:
                total = data.get('total')
                if isinstance(total, int) and total > len(contracts):
                    current_app.logger.warning(
                        'contract list truncated: got %d of %d',
                        len(contracts), total)
                return contracts, 200
        # Answering with a partial list would silently miss matches.
        return {'code': 'upstream_error',
                'message': f'Contract list exceeds {MAX_PAGES} pages'}, 502
    except requests.RequestException as e:
        return {'code': 'upstream_error', 'message': str(e)}, 502


def get_contract(guid):
    """Get a single contract by GUID."""
    try:
        resp = requests.get(_contract_url(f'/{guid}'), headers=_headers(), timeout=15)
        if resp.status_code == 404:
            return {'code': 'not_found', 'message': f'Contract {guid} not found'}, 404
        resp.raise_for_status()
        return resp.json(), resp.status_code
    except requests.RequestException as e:
        return {'code': 'upstream_error', 'message': str(e)}, 502


ACTIVE_CONTRACT_STATUSES = ('executed', 'active', 'offered', 'executable', 'renewed')


def find_matching_contracts(plan_definition_guid=None, plan_definition_fhir_id=None):
    """Find contracts whose topic references the given PlanDefinition.

    Accepts the database guid and/or the FHIR id and matches against either,
    since contracts may reference whichever was assigned at contract-creation time.
    """
    result, status = list_contracts()
    if status != 200:
        return result, status

    active = [c for c in result if c.get('status') in ACTIVE_CONTRACT_STATUSES]

    if not plan_definition_guid and not plan_definition_fhir_id:
        return active, 200

    candidate_refs = set()
    if plan_definition_guid:
        candidate_refs.add(f'PlanDefinition/{plan_definition_guid}')
    if plan_definition_fhir_id:
        candidate_refs.add(f'PlanDefinition/{plan_definition_fhir_id}')

    matched = []
    for c in active:
        for topic in c.get('topic', []):
            if topic.get('reference', '') in candidate_refs:
                matched.append(c)
                break
    return matched, 200
