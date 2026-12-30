"""Clinical Note in an order: header, length limit and FHIR shape (T-0011).

plan.pdhc schedules a Clinical Note as an ordinary activity with a transaction
on ONE canonical concept, and puts the heading its author should see in the
activity's ``note_header``. request freezes both in the order's snapshot and
passes them on to the provider, the patient app and gateway. The constants are
the shared contract "PDHC Clinical Note v1.0"; plan.pdhc is their owner
(planp/app/services/clinical_note.py).
"""
from __future__ import annotations

CONCEPT_GUID = '00000000-0000-4000-8000-00000000c101'
CONCEPT_NAME = 'Clinical Note'
CONCEPT_SYSTEM = 'https://plan.pdhc.se/concepts'
LOINC_SYSTEM = 'http://loinc.org'
LOINC_CODE = '34109-9'
LOINC_DISPLAY = 'Note'  # LOINC's own name for the code, not ours
RESPONSE_TYPE = 'text'
MAX_LENGTH = 1024

DEFAULT_HEADER = CONCEPT_NAME
HEADER_MAX_LENGTH = 120
HEADER_EXTENSION_URL = 'urn:pdhc:fhir:extension:clinical-note-header'


class InvalidNoteHeader(ValueError):
    pass


def is_note(tx) -> bool:
    """Is this transaction the canonical Clinical Note?"""
    return isinstance(tx, dict) and tx.get('concept_guid') == CONCEPT_GUID


def has_note(activity) -> bool:
    return isinstance(activity, dict) and any(
        is_note(t) for t in activity.get('transactions') or [])


def header(activity) -> str | None:
    """The heading of a Clinical Note activity; None for any other activity.
    An order frozen before plan.pdhc sent headers gets the default."""
    if not has_note(activity):
        return None
    value = activity.get('note_header')
    return (value.strip() if isinstance(value, str) else '') or DEFAULT_HEADER


def max_length(tx) -> int | None:
    """Longest answer accepted, in Unicode characters; None = none stated."""
    return MAX_LENGTH if is_note(tx) else tx.get('max_length')


def stamp(snapshot):
    """Write header, limit and answer type into a snapshot, IN PLACE, so the
    stored order describes itself without asking plan.pdhc. A header left on
    an activity that is no longer a Clinical Note is cleared."""
    for act in snapshot.get('activities') or []:
        if not isinstance(act, dict):
            continue
        if has_note(act) or act.get('note_header') is not None:
            act['note_header'] = header(act)
        for tx in act.get('transactions') or []:
            if is_note(tx):
                tx['max_length'] = MAX_LENGTH
                tx['response_type'] = RESPONSE_TYPE
    return snapshot


def validate(snapshot) -> None:
    """Refuse a draft edit whose header breaks the contract."""
    for act in snapshot.get('activities') or []:
        if not has_note(act):
            continue
        value = act.get('note_header')
        if value is not None and not isinstance(value, str):
            raise InvalidNoteHeader('note_header must be text')
        if value and len(value.strip()) > HEADER_MAX_LENGTH:
            raise InvalidNoteHeader(
                f'note_header is {len(value.strip())} characters; '
                f'at most {HEADER_MAX_LENGTH} are allowed')


def fhir_codings() -> list[dict]:
    """The concept's published identities, beside the wire's urn:pdhc:concept."""
    return [
        {'system': CONCEPT_SYSTEM, 'code': CONCEPT_GUID, 'display': CONCEPT_NAME},
        {'system': LOINC_SYSTEM, 'code': LOINC_CODE, 'display': LOINC_DISPLAY},
    ]


def fhir_extension(activity) -> dict:
    return {'url': HEADER_EXTENSION_URL, 'valueString': header(activity)}
