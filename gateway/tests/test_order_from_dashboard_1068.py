"""#1068 — dashboard's "Beställ vård" opens the create page with ?patient=<guid>.

Operator decision 2026-12-02: the button carries ONLY the patient (and the
care unit when dashboard knows it). The address is never trusted:

* the patient is preselected only when it is in the list this page builds
  itself for the selected unit and this user;
* a patient outside the user's units, or a malformed guid, gives a Swedish
  message and no preselection, and the raw value is never echoed or logged;
* without ?org=, the unit that holds the patient is chosen when exactly one of
  the user's units does; several -> the unit picker, patient remembered;
* the web POST re-checks the patient (patient_access, the one rule);
* the order's page links back to dashboard ONLY from DASHBOARD_BASE_URL plus
  the order's own patient guid — no return address is read from the query.

Through the real route, with real non-SU blobs.
"""
from unittest.mock import patch

import pytest

from app.models.audit_models import AuditLog
from app.models.service_request_models import ServiceRequest
from app.services import patient_service

# Two identifier spaces, kept distinct (#779): sso units vs ips clinics.
UNIT_A = "aaaaaaaa-0000-4000-8000-00000000000a"
UNIT_B = "bbbbbbbb-0000-4000-8000-00000000000b"
CLINIC_A = "c1c1c1c1-0000-4000-8000-0000000000ca"
CLINIC_B = "c2c2c2c2-0000-4000-8000-0000000000cb"
P_IN_A = "11111111-2222-4333-8444-555555555555"
P_OTHER = "99999999-8888-4777-8666-555555555555"
PNR = "19121212-1212"  # a personnummer pasted into the address

IPS_CLINICS = [
    {"guid": CLINIC_A, "organisation_guid": UNIT_A, "name": "Alfa VC"},
    {"guid": CLINIC_B, "organisation_guid": UNIT_B, "name": "Beta VC"},
]
PATIENTS_A = [
    {"guid": P_IN_A, "family_name": "Alfason", "given_name": "Ann", "birth_date": "1970-01-01"},
    {"guid": "33333333-2222-4333-8444-555555555555", "family_name": "Berg",
     "given_name": "Bo", "birth_date": "1980-01-01"},
]


def _blob(*units, su=False):
    return {"user_guid": "u-1068", "email": "t@example.test", "user_type": "professional",
            "is_su_admin": su, "display_name": "T", "session_phases": ["request"],
            "affiliations": [{"care_unit_guid": u, "care_unit_name": "Enhet " + u[:4]}
                             for u in units],
            "organization_ids": list(units)}


@pytest.fixture(autouse=True)
def _hygiene(db_session, app):
    prev = app.config.get("AUTH_DISABLED")
    app.config["AUTH_DISABLED"] = True
    db_session.query(AuditLog).delete(); db_session.commit()
    yield
    app.config["AUTH_DISABLED"] = prev


@pytest.fixture(autouse=True)
def _no_network():
    def boom(url, *a, **k):
        raise RuntimeError(f"a test reached the network: {url}")
    with patch("app.services.patient_service.requests.get", side_effect=boom), \
         patch("app.services.ips_client.is_sr_visible", return_value=True):
        yield


def _get(client, query, *, units=(UNIT_A,), su=False, patient_orgs=None, ips_status=200,
         patients_by_clinic=None):
    import app.routes.service_requests as mod
    by_clinic = patients_by_clinic or {CLINIC_A: PATIENTS_A, CLINIC_B: []}
    clinic_orgs = MagicMockList(patient_orgs, ips_status)
    with patch.object(mod, "get_current_access_blob", return_value=_blob(*units, su=su)), \
         patch.object(mod, "get_current_user_guid", return_value="u-1068"), \
         patch.object(patient_service, "list_clinics", return_value=IPS_CLINICS), \
         patch.object(patient_service, "list_clinic_patients",
                      side_effect=lambda c: by_clinic.get(c, [])), \
         patch.object(patient_service, "get_patient_clinic_orgs", clinic_orgs), \
         patch.object(mod.plan_definition_service, "list_plan_definitions",
                      return_value=([], 200)), \
         patch.object(mod.form_service, "list_forms", return_value=([], 200)):
        r = client.get("/service-requests/create" + query)
    return r, r.get_data(as_text=True), clinic_orgs


class MagicMockList:
    """get_patient_clinic_orgs stand-in that records whether it was asked."""

    def __init__(self, orgs, status):
        self.calls = []
        self.orgs, self.status = orgs, status

    def __call__(self, patient_guid):
        self.calls.append(patient_guid)
        pairs = [((CLINIC_A if o == UNIT_A else CLINIC_B), o) for o in (self.orgs or [])]
        return pairs, self.status


def _selected(body, guid):
    return f'<option value="{guid}" selected>' in body


def _preselect_rows():
    return AuditLog.query.filter_by(action="service_request.web.create.preselect_refused").all()


# ── preselect ────────────────────────────────────────────────────────────────

def test_a_patient_in_the_units_list_is_PRESELECTED(client):
    r, body, _ = _get(client, f"?org={UNIT_A}&patient={P_IN_A}")
    assert r.status_code == 200
    assert _selected(body, P_IN_A)
    assert 'id="patient-notice"' not in body
    assert not _preselect_rows()


def test_a_patient_guid_in_upper_case_still_matches(client):
    r, body, _ = _get(client, f"?org={UNIT_A}&patient={P_IN_A.upper()}")
    assert _selected(body, P_IN_A)


def test_a_patient_OUTSIDE_the_unit_list_is_not_preselected_and_says_so(client):
    r, body, _ = _get(client, f"?org={UNIT_A}&patient={P_OTHER}")
    assert r.status_code == 200
    assert " selected>" not in body.split('id="patient_guid"', 1)[1].split("</select>", 1)[0]
    assert "finns inte bland patienterna för den valda vårdenheten" in body
    assert P_OTHER not in body, "the refused guid is not echoed into the page"
    rows = _preselect_rows()
    assert len(rows) == 1 and rows[0].details["reason"] == "not_in_unit_list"


def test_a_patient_at_ANOTHER_users_unit_without_org_is_refused(client):
    """No ?org=, two affiliations (A, B); ips says the patient is at E only."""
    r, body, asked = _get(client, f"?patient={P_OTHER}", units=(UNIT_A, UNIT_B),
                          patient_orgs=["eeeeeeee-0000-4000-8000-00000000000e"])
    assert asked.calls == [P_OTHER]
    assert "inte listad vid någon av dina vårdenheter" in body
    assert P_OTHER not in body
    assert not _selected(body, P_OTHER)
    assert _preselect_rows()[0].details["reason"] == "patient_org_mismatch"


def test_a_foreign_org_in_the_address_does_not_widen_anything(client):
    r, body, _ = _get(client, f"?org={UNIT_B}&patient={P_IN_A}", units=(UNIT_A,))
    assert "not one of yours" in body
    # single affiliation -> A is chosen; the patient IS in A's list
    assert _selected(body, P_IN_A)
    assert f'value="{UNIT_B}"' not in body


# ── malformed ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("bad", [PNR, "not-a-guid", P_IN_A + "x", "'><script>", "1" * 36])
def test_a_malformed_guid_gives_a_message_not_an_error_page(client, bad):
    from urllib.parse import quote
    r, body, asked = _get(client, f"?org={UNIT_A}&patient={quote(bad)}")
    assert r.status_code == 200
    assert "inget giltigt patient-id" in body
    assert bad not in body, "the raw value is never echoed"
    assert " selected>" not in body.split('id="patient_guid"', 1)[1].split("</select>", 1)[0]
    assert asked.calls == [], "a malformed value is never sent to ips"
    rows = _preselect_rows()
    assert len(rows) == 1 and rows[0].details == {"reason": "malformed_patient_guid"}
    assert rows[0].data_subject_guid is None and rows[0].resource_guid is None


def test_a_personnummer_never_reaches_the_app_log(client, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    _get(client, f"?patient={PNR}")
    assert PNR not in caplog.text
    assert "191212" not in " ".join(str(r.details) for r in AuditLog.query.all())


# ── absent org ───────────────────────────────────────────────────────────────

def test_absent_org_picks_the_one_user_unit_that_holds_the_patient(client):
    r, body, asked = _get(client, f"?patient={P_IN_A}", units=(UNIT_A, UNIT_B),
                          patient_orgs=[UNIT_A])
    assert asked.calls == [P_IN_A]
    assert f'name="requesting_org_guid" value="{UNIT_A}"' in body
    assert _selected(body, P_IN_A)


def test_absent_org_and_patient_at_SEVERAL_units_shows_the_picker_and_remembers(client):
    r, body, _ = _get(client, f"?patient={P_IN_A}", units=(UNIT_A, UNIT_B),
                      patient_orgs=[UNIT_A, UNIT_B])
    assert "Välj vårdenhet" in body
    assert "Pick a care unit above to see its patients." in body
    assert f'<input type="hidden" name="patient" value="{P_IN_A}">' in body


def test_absent_org_and_ips_down_fails_closed_with_a_message(client):
    r, body, _ = _get(client, f"?patient={P_IN_A}", units=(UNIT_A, UNIT_B),
                      patient_orgs=[], ips_status=502)
    assert r.status_code == 200
    assert "kunde inte kontrolleras" in body
    assert not _selected(body, P_IN_A)


def test_single_affiliation_does_not_need_the_ips_org_lookup(client):
    r, body, asked = _get(client, f"?patient={P_IN_A}", units=(UNIT_A,))
    assert asked.calls == []
    assert _selected(body, P_IN_A)


# ── POST re-check ────────────────────────────────────────────────────────────

def test_the_web_POST_refuses_a_patient_outside_the_users_units(client, db_session):
    import app.routes.service_requests as mod
    with patch.object(mod, "get_current_access_blob", return_value=_blob(UNIT_A)), \
         patch.object(mod, "get_current_user_guid", return_value="u-1068"), \
         patch("app.services.patient_access.patient_service.get_patient_clinic_orgs",
               return_value=([(CLINIC_B, UNIT_B)], 200)), \
         patch.object(mod.service_request_service, "create_service_request") as create:
        r = client.post("/service-requests/create",
                        data={"patient_guid": P_OTHER, "plan_definition_guid": "pd-1",
                              "requesting_org_guid": UNIT_A})
    assert r.status_code == 302
    create.assert_not_called()
    rows = AuditLog.query.filter_by(action="service_request.web.create.denied").all()
    assert len(rows) == 1 and rows[0].details["reason"] == "patient_org_mismatch"


def test_the_web_POST_lets_an_own_patient_through(client, db_session):
    import app.routes.service_requests as mod
    with patch.object(mod, "get_current_access_blob", return_value=_blob(UNIT_A)), \
         patch.object(mod, "get_current_user_guid", return_value="u-1068"), \
         patch("app.services.patient_access.patient_service.get_patient_clinic_orgs",
               return_value=([(CLINIC_A, UNIT_A)], 200)), \
         patch.object(mod.service_request_service, "create_service_request",
                      return_value=({"guid": "sr-x"}, 201)) as create:
        r = client.post("/service-requests/create",
                        data={"patient_guid": P_IN_A, "plan_definition_guid": "pd-1",
                              "requesting_org_guid": UNIT_A})
    create.assert_called_once()
    assert r.status_code == 302 and r.headers["Location"].endswith("/service-requests/sr-x")


# ── return link ──────────────────────────────────────────────────────────────

@pytest.fixture
def sr(db_session):
    row = ServiceRequest(patient_guid=P_IN_A, plan_definition_guid="pd-1068",
                         requester_user_guid="u-x", requester_org_guid=UNIT_A, status="draft")
    db_session.add(row); db_session.commit()
    yield row.guid
    db_session.query(ServiceRequest).filter_by(guid=row.guid).delete(); db_session.commit()


def _view(client, app, sr_guid, base, query=""):
    import app.routes.service_requests as mod
    app.config["DASHBOARD_BASE_URL"] = base
    try:
        with patch.object(mod, "get_current_access_blob", return_value=_blob(UNIT_A)), \
             patch.object(mod, "get_current_user_guid", return_value="u-1068"), \
             patch("app.services.patient_access.patient_service.get_patient_clinic_orgs",
                   return_value=([(CLINIC_A, UNIT_A)], 200)), \
             patch.object(mod, "_get_sso_org_name", return_value="Alfa"), \
             patch.object(mod, "list_matches_for_request", return_value=({"matches": []}, 200)), \
             patch.object(mod, "list_receipts_for_request", return_value=({"receipts": []}, 200)), \
             patch.object(mod.form_service, "list_forms", return_value=([], 200)):
            r = client.get(f"/service-requests/{sr_guid}{query}")
    finally:
        app.config["DASHBOARD_BASE_URL"] = ""
    return r, r.get_data(as_text=True)


def test_the_return_link_is_present_when_configured(client, app, sr):
    r, body = _view(client, app, sr, "https://dashboard.example.test/")
    assert r.status_code == 200
    assert (f'href="https://dashboard.example.test/dashboard/view/{P_IN_A}"' in body)
    assert "Tillbaka till patienten" in body


def test_the_return_link_is_ABSENT_when_unset(client, app, sr):
    r, body = _view(client, app, sr, "")
    assert r.status_code == 200
    assert "Tillbaka till patienten" not in body
    assert "/dashboard/view/" not in body


@pytest.mark.parametrize("q", ["?return=https://evil.example/x", "?next=https://evil.example/x",
                               "?return_url=//evil.example", "?dashboard=https://evil.example"])
def test_no_return_url_is_ever_taken_from_the_query(client, app, sr, q):
    r, body = _view(client, app, sr, "https://dashboard.example.test", q)
    assert "evil.example" not in body
    assert f'href="https://dashboard.example.test/dashboard/view/{P_IN_A}"' in body


def test_a_non_http_base_is_not_rendered(client, app, sr):
    r, body = _view(client, app, sr, "javascript:alert(1)")
    assert "Tillbaka till patienten" not in body


# ── the login round-trip keeps the create URL, and only same-host URLs ──────

@pytest.mark.parametrize("nxt,ok", [
    ("http://localhost/service-requests/create?patient=" + P_IN_A, True),
    ("/service-requests/create?patient=" + P_IN_A, True),
    ("https://evil.example/x", False),
    ("//evil.example/x", False),
    ("/\\evil.example", False),
    ("javascript:alert(1)", False),
    ("", False),
])
def test_login_next_is_limited_to_this_service(app, nxt, ok):
    from app.api.auth import safe_next
    with app.test_request_context("/api/v1/auth/login", base_url="http://localhost"):
        out = safe_next(nxt)
        assert (out == nxt) is ok
        if not ok:
            assert out == "/"


def test_login_route_stores_only_a_safe_next(app, client):
    app.config["AUTH_DISABLED"] = False
    try:
        with patch("app.api.auth.initiate_sso_login", return_value="https://sso.test/login"):
            client.get("/api/v1/auth/login?next=https://evil.example/x")
            with client.session_transaction() as s:
                assert s["sso_next"] == "/"
            client.get(f"/api/v1/auth/login?next=/service-requests/create%3Fpatient%3D{P_IN_A}")
            with client.session_transaction() as s:
                assert s["sso_next"] == f"/service-requests/create?patient={P_IN_A}"
    finally:
        app.config["AUTH_DISABLED"] = True
