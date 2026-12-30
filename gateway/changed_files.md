- 2026-10-09 gateway/app/services/patient_service.py — validate_identifiers + IdentifierCheckUnavailable (#813)
- 2026-10-09 gateway/app/routes/patients.py — _personnummer_problem -> _personnummer_shape_problem; verdict from ips; third `unverified` state
- 2026-10-09 gateway/app/templates/patients/view.html — renders invalid vs unverified distinctly
- 2026-10-09 gateway/tests/test_personnummer_asks_ips.py (NEW)
- 2026-10-09 gateway/tests/test_patient_view_hierarchy.py — renamed import; corrected the false note

- 2026-12-03 gateway/app/templates/base.html, gateway/tests/test_menu_rules_1069.py — #1069 menu after the common rules (two rows, PDHC / services first, user shown, API admin-only on row 1)

- 2026-12-30 T-0005: gateway/Dockerfile — python:3.12-slim (PDHC-MDR-02 A2); gateway/app/services/history_guard.py — table allow-list `_guarded()` + documented S608 suppressions; gateway/tests/test_history_guard_allowlist_t0005.py (NEW). DEBT-03 PIN audit: no change needed (all literals synthetic)
