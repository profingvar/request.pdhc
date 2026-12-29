import os
from datetime import timedelta
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from flask_login import LoginManager
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from dotenv import load_dotenv
from werkzeug.middleware.proxy_fix import ProxyFix

db = SQLAlchemy()
migrate = Migrate()
login_manager = LoginManager()
limiter = Limiter(key_func=get_remote_address)


def create_app(testing=False):
    load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))

    app = Flask(__name__)
    app.config.from_object('app.config.Config')

    if testing:
        app.config['TESTING'] = True
        app.config['SQLALCHEMY_DATABASE_URI'] = app.config.get(
            'TEST_DATABASE_URL', app.config['SQLALCHEMY_DATABASE_URI']
        )

    # One trusted proxy: the host nginx, which appends X-Forwarded-For and
    # sets X-Forwarded-Proto. Without this every client shares the proxy's
    # address for rate limiting and in the audit log. X-Forwarded-Host is not
    # trusted: nginx does not set it, so a client could.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

    if not os.environ.get('HMAC_SECRET'):
        app.logger.warning(
            'HMAC_SECRET is not set: data-exchange grants are signed with '
            'FLASK_SECRET_KEY. Set a separate HMAC_SECRET; changing it '
            'invalidates grants already issued.')

    db.init_app(app)
    migrate.init_app(app, db)
    login_manager.init_app(app)
    login_manager.login_view = 'auth.login'
    limiter.init_app(app)

    app.permanent_session_lifetime = timedelta(hours=8)

    # Auto-login for local dev when AUTH_DISABLED
    if app.config.get('AUTH_DISABLED'):
        @app.before_request
        def _auto_login():
            from flask_login import login_user, current_user
            from flask import session
            if not current_user.is_authenticated:
                session.permanent = True
                # Create a mock user object for dev
                from app.services.auth_service import create_dev_user
                user = create_dev_user()
                if user:
                    login_user(user)

    # Import models so they are registered with SQLAlchemy.
    # #320: removed `export_models` — see deletion below.
    from app.models import dispatch_models, audit_models, service_request_models, security_models  # noqa: F401
    # #1054: version history of orders and care plans, append-only.
    from app.models import care_plan_models, history_models  # noqa: F401
    from app.services import history_guard, versioning
    history_guard.install()
    versioning.install()

    @login_manager.user_loader
    def load_user(user_id):
        from app.models.dispatch_models import LocalUser
        return LocalUser.query.get(int(user_id))

    # Register API blueprints
    from app.api.auth import auth_bp
    app.register_blueprint(auth_bp, url_prefix='/api/v1/auth')

    from app.api.patients import patients_bp
    app.register_blueprint(patients_bp, url_prefix='/api/v1')

    from app.api.dispatch import dispatch_bp
    app.register_blueprint(dispatch_bp, url_prefix='/api/v1')

    from app.api.providers import providers_bp
    app.register_blueprint(providers_bp, url_prefix='/api/v1')

    # #320 (2026-06-28): removed legacy export_bp + careplans_bp +
    # export_web_bp + careplans_web_bp. These all called the dead
    # careplan_service.get_careplan proxy (which hit a plan.pdhc URL
    # that never existed). The replacement is the #310 patient-specific
    # CarePlan API at /api/v1/careplans (registered below).

    from app.api.requests import requests_bp
    app.register_blueprint(requests_bp, url_prefix='/api/v1')

    from app.api.service_requests import service_requests_bp
    app.register_blueprint(service_requests_bp, url_prefix='/api/v1')

    # #310: patient-specific CarePlan instance (the real one).
    # Distinct from the legacy `careplans_bp` (CarePlan proxy to
    # plan.pdhc, kept for now under /api/v1/CarePlan).
    from app.api.care_plans import care_plans_bp
    app.register_blueprint(care_plans_bp, url_prefix='/api/v1')

    # #1045: one patient's access log, for a person (loggkontroll).
    from app.api.access_log import access_log_bp
    app.register_blueprint(access_log_bp, url_prefix='/api/v1')

    # #1059 record.pdhc extract: everything request holds about one patient
    from app.api.patient_extract import patient_extract_bp
    app.register_blueprint(patient_extract_bp, url_prefix='/api/v1')

    from app.api.capability import capability_bp
    app.register_blueprint(capability_bp, url_prefix='/api/v1')

    from app.api.provider import provider_bp
    app.register_blueprint(provider_bp, url_prefix='/api/v1')

    from app.api.admin_tokens import admin_tokens_bp
    app.register_blueprint(admin_tokens_bp, url_prefix='/api/v1')

    from app.api.internal import internal_bp
    app.register_blueprint(internal_bp, url_prefix='/api/v1')

    # Register web UI blueprints
    from app.routes.main import main_bp
    app.register_blueprint(main_bp)

    from app.routes.patients import patients_web_bp
    app.register_blueprint(patients_web_bp)

    from app.routes.dispatch import dispatch_web_bp
    app.register_blueprint(dispatch_web_bp)

    # #320: removed export_web_bp (web for the dead /CarePlan/<guid>/export
    # routes). The dispatch web blueprint (above) is unaffected.

    from app.routes.service_requests import service_requests_web_bp
    app.register_blueprint(service_requests_web_bp)

    from app.routes.docs import docs_bp
    app.register_blueprint(docs_bp)

    from app.routes.api_docs import api_docs_bp
    app.register_blueprint(api_docs_bp)

    # Health endpoint
    @app.route('/api/health')
    def health():
        from flask import jsonify
        from sqlalchemy import text
        db_ok = False
        try:
            db.session.execute(text('SELECT 1'))
            db_ok = True
        except Exception:
            pass
        status = 'ok' if db_ok else 'degraded'
        code = 200 if db_ok else 503
        resp = jsonify({
            'status': status,
            'database': 'connected' if db_ok else 'unavailable',
            'service': 'request.pdhc',
            'version': os.environ.get('APP_VERSION', 'dev'),
        })
        # Ticket #70 / CLAUDE.md §10: let www.pdhc.se/services.html read the
        # JSON body cross-origin so it can drive real status/DB dots. Specific
        # origin + Vary: Origin (not "*") keeps future Allow-Credentials
        # spec-compliant.
        resp.headers['Access-Control-Allow-Origin'] = 'https://www.pdhc.se'
        resp.headers['Access-Control-Allow-Methods'] = 'GET'
        resp.headers['Vary'] = 'Origin'
        resp.headers['Cache-Control'] = 'no-store'
        return resp, code

    # JSON error handlers for API routes
    @app.errorhandler(400)
    def bad_request(e):
        from flask import jsonify, request
        if request.path.startswith('/api/'):
            return jsonify({'code': 'bad_request', 'message': str(e)}), 400
        return e

    @app.errorhandler(401)
    def unauthorized(e):
        from flask import jsonify, request, redirect, url_for
        if request.path.startswith('/api/'):
            return jsonify({'code': 'unauthenticated', 'message': 'Authentication required'}), 401
        return redirect(url_for('auth.login', next=request.url))

    @app.errorhandler(403)
    def forbidden(e):
        from flask import jsonify, request
        if request.path.startswith('/api/'):
            return jsonify({'code': 'unauthorized', 'message': 'Insufficient permissions'}), 403
        return e

    @app.errorhandler(404)
    def not_found(e):
        from flask import jsonify, request
        if request.path.startswith('/api/'):
            return jsonify({'code': 'not_found', 'message': 'Resource not found'}), 404
        return e

    @app.errorhandler(versioning.ServiceRequestLocked)
    def service_request_locked(e):
        # #1054: a change the journal rule forbids, from ANY code path (the
        # before_flush hook raises it), answers 409 by name, never 500.
        from flask import jsonify, request, flash, redirect
        db.session.rollback()
        if request.path.startswith('/api/'):
            return jsonify(e.as_response()), 409
        flash(str(e), 'danger')
        return redirect(request.referrer or '/'), 303

    @app.errorhandler(500)
    def internal_error(e):
        from flask import jsonify, request
        if request.path.startswith('/api/'):
            return jsonify({'code': 'internal_error', 'message': 'Internal server error'}), 500
        return e

    # CLI commands — provider lifecycle (ticket #136)
    _register_provider_cli(app)

    import click

    @app.cli.command('link-care-plans')
    @click.option('--apply', is_flag=True, help='write; default is a dry run')
    def link_care_plans_cmd(apply):
        """2026-11-19: attach every ServiceRequest without a CarePlan to the
        patient's shared CarePlan for its PlanDefinition (created if none)."""
        from app.services.care_plan_link import link_existing
        r = link_existing(apply=apply)
        click.echo(f"{'APPLIED' if apply else 'DRY RUN'}: {r['requests']} request(s) "
                   f"in {r['groups']} patient+plandef group(s); plans reused "
                   f"{r['plans_reused']}, plans created {r['plans_created']}")

    # #1043: Questionnaires a ServiceRequest references by canonical url.
    @app.cli.group('questionnaire')
    def questionnaire_group():
        """FHIR Questionnaires held by request.pdhc (PROMs, patient EPS form)."""

    @questionnaire_group.command('import')
    @click.argument('file', type=click.Path(exists=True, dir_okay=False))
    def questionnaire_import(file):
        """Store a FHIR Questionnaire JSON file. Idempotent; a changed file
        under an existing url+version is refused (publish a new version)."""
        import json as _json
        from app.services import questionnaire_service as qs
        with open(file, encoding='utf-8') as fh:
            resource = _json.load(fh)
        try:
            row, created = qs.import_questionnaire(resource, created_by='cli')
        except qs.QuestionnaireInvalid as e:
            raise click.ClickException(f'{e.code}: {e}')
        click.echo(f"{'IMPORTED' if created else 'UNCHANGED'}: {row.url}|{row.version} "
                   f"guid={row.guid} sha256={row.content_hash[:12]}")

    @questionnaire_group.command('list')
    def questionnaire_list():
        from app.services import questionnaire_service as qs
        for r in qs.list_questionnaires():
            click.echo(f"{r['url']}|{r['version']}  {r['title'] or ''}  guid={r['guid']}")

    @app.cli.command('seed-1177-pat')
    def seed_1177_pat():
        """Issue a push PAT for 1177.pdhc.se webhook delivery."""
        from app.services.pat_service import issue_pat
        push_auth_key = app.config.get('FORMS_1177_API_KEY')
        if not push_auth_key:
            raise click.ClickException('FORMS_1177_API_KEY is not set')
        data, status = issue_pat(
            provider_org_guid='14b25a1f-63b4-4369-810b-15388d22947b',
            contract_guid='df1e2436-4fb8-4a31-a06b-d89f9efc1800',
            scopes='read,write',
            delivery_mode='push',
            push_endpoint_url='https://1177.pdhc.se/api/webhook/inbound',
            push_auth_key=push_auth_key,
            created_by_user_guid='system',
        )
        if status == 201:
            print(f'PAT issued for 1177: guid={data["guid"]}')
            print(f'Raw token (save this): {data["raw_token"]}')
        else:
            print(f'Error: {data}')

    return app


def _register_provider_cli(app):
    """flask provider … subcommands (ticket #136)."""
    import click

    @app.cli.group('provider')
    def provider_group():
        """Provider lifecycle: PATs and webhook signing secrets."""

    @provider_group.command('register-pat')
    @click.option('--org-guid', required=True)
    @click.option('--contract-guid', required=True)
    @click.option('--scopes', default='read,write')
    @click.option('--delivery-mode', type=click.Choice(['push', 'poll']),
                  default='poll')
    @click.option('--push-endpoint-url', default=None)
    @click.option('--expires-days', type=int, default=None)
    def cmd_register_pat(org_guid, contract_guid, scopes, delivery_mode,
                         push_endpoint_url, expires_days):
        """Issue a new PAT for a provider org+contract. Prints raw token once."""
        from app.services.pat_service import issue_pat
        data, status = issue_pat(
            provider_org_guid=org_guid,
            contract_guid=contract_guid,
            scopes=scopes,
            delivery_mode=delivery_mode,
            push_endpoint_url=push_endpoint_url,
            expires_days=expires_days,
            created_by_user_guid='cli',
        )
        if status != 201:
            click.echo(f'error: {data}', err=True)
            raise SystemExit(1)
        click.echo(f'pat_guid: {data["guid"]}')
        click.echo(f'raw_token (save this — shown only once): {data["raw_token"]}')

    @provider_group.command('rotate-pat')
    @click.option('--org-guid', required=True)
    @click.option('--contract-guid', required=True)
    @click.option('--expires-days', type=int, default=None)
    def cmd_rotate_pat(org_guid, contract_guid, expires_days):
        """Rotate a PAT: issue new active, mark old as deprecated (14d grace)."""
        from app.services.pat_service import rotate_pat
        data, status = rotate_pat(
            provider_org_guid=org_guid,
            contract_guid=contract_guid,
            expires_days=expires_days,
            created_by_user_guid='cli',
        )
        if status != 201:
            click.echo(f'error: {data}', err=True)
            raise SystemExit(1)
        click.echo(f'new_pat_guid: {data["guid"]}')
        click.echo(f'raw_token (save this — shown only once): {data["raw_token"]}')

    @provider_group.command('revoke-pat')
    @click.option('--pat-guid', required=True)
    def cmd_revoke_pat(pat_guid):
        """Revoke a PAT by its guid. Takes effect immediately."""
        from app.services.pat_service import revoke_pat
        data, status = revoke_pat(pat_guid, user_guid='cli')
        if status != 200:
            click.echo(f'error: {data}', err=True)
            raise SystemExit(1)
        click.echo(f'revoked: {data["guid"]}')

    @provider_group.command('revoke-grant')
    @click.option('--grant-guid', required=True)
    def cmd_revoke_grant(grant_guid):
        """Revoke a data-exchange grant by its guid. Takes effect immediately.

        Use this when a patient withdraws or a contract ends. Revoking the
        PAT instead cuts the provider off entirely; this withdraws one
        ServiceRequest's authorisation and leaves the rest working.
        """
        from app.services.grant_service import revoke_grant
        data, status = revoke_grant(grant_guid, user_guid='cli')
        if status != 200:
            click.echo(f'error: {data}', err=True)
            raise SystemExit(1)
        click.echo(f'revoked: {data["guid"]}')

    @provider_group.command('register-signing-secret')
    @click.option('--org-guid', required=True)
    def cmd_register_secret(org_guid):
        """Issue a webhook signing secret for an org. Prints plaintext once."""
        from app.services.webhook_secret_service import register_secret
        data, status = register_secret(
            provider_org_guid=org_guid, created_by_user_guid='cli',
        )
        if status != 201:
            click.echo(f'error: {data}', err=True)
            raise SystemExit(1)
        click.echo(f'secret_guid: {data["guid"]}')
        click.echo(f'secret_plaintext (save this — shown only once): '
                   f'{data["secret_plaintext"]}')

    @provider_group.command('rotate-signing-secret')
    @click.option('--org-guid', required=True)
    def cmd_rotate_secret(org_guid):
        """Rotate a webhook signing secret. 14d verification grace for the previous one."""
        from app.services.webhook_secret_service import rotate_secret
        data, status = rotate_secret(
            provider_org_guid=org_guid, created_by_user_guid='cli',
        )
        if status != 201:
            click.echo(f'error: {data}', err=True)
            raise SystemExit(1)
        click.echo(f'new_secret_guid: {data["guid"]}')
        click.echo(f'secret_plaintext (save this — shown only once): '
                   f'{data["secret_plaintext"]}')

    @provider_group.command('revoke-signing-secret')
    @click.option('--org-guid', required=True)
    def cmd_revoke_secret(org_guid):
        """Revoke every webhook signing secret (active + deprecated) for an org."""
        from app.services.webhook_secret_service import revoke_secret
        data, status = revoke_secret(
            provider_org_guid=org_guid, user_guid='cli',
        )
        if status != 200:
            click.echo(f'error: {data}', err=True)
            raise SystemExit(1)
        click.echo(f'revoked: {data["revoked_guids"]}')

    # ── Webhook dispatcher (ticket #140) ─────────────────────────

    @app.cli.group('webhook')
    def webhook_group():
        """Outbound webhook dispatcher controls."""

    @webhook_group.command('tick')
    @click.option('--limit', type=int, default=20)
    def cmd_webhook_tick(limit):
        """Process up to <limit> due deliveries and exit."""
        from app.services.webhook_dispatcher import tick
        counts = tick(limit=limit)
        click.echo(
            f'attempted={counts["attempted"]} '
            f'succeeded={counts["succeeded"]} '
            f'rescheduled={counts["rescheduled"]} '
            f'dead_lettered={counts["dead_lettered"]}'
        )

    @webhook_group.command('run-worker')
    @click.option('--interval', type=int, default=5,
                  help='Seconds between ticks (default 5).')
    @click.option('--limit', type=int, default=20,
                  help='Max deliveries per tick.')
    def cmd_webhook_worker(interval, limit):
        """Run the dispatcher loop until interrupted.

        Intended for start.sh invocation:
            flask webhook run-worker &
        """
        import time
        from app.services.webhook_dispatcher import tick
        click.echo(f'webhook worker starting; interval={interval}s')
        while True:
            try:
                counts = tick(limit=limit)
                if counts['attempted']:
                    click.echo(
                        f'tick: attempted={counts["attempted"]} '
                        f'succeeded={counts["succeeded"]} '
                        f'rescheduled={counts["rescheduled"]} '
                        f'dead_lettered={counts["dead_lettered"]}'
                    )
            except Exception as e:
                click.echo(f'tick error: {e}', err=True)
            time.sleep(interval)

    @webhook_group.command('list-pending')
    def cmd_webhook_list_pending():
        """Show pending + dead-lettered deliveries (for debugging)."""
        from app.models.security_models import WebhookDelivery
        rows = WebhookDelivery.query.filter(
            WebhookDelivery.status.in_(['pending', 'dead_letter'])
        ).order_by(WebhookDelivery.created_at.desc()).limit(50).all()
        for r in rows:
            click.echo(
                f'{r.guid}  {r.status}  attempts={r.attempt_count}  '
                f'{r.event_type}  org={r.provider_org_guid}  '
                f'next={r.next_attempt_at}'
            )

    @webhook_group.command('requeue')
    @click.option('--guid', required=True, help='WebhookDelivery guid')
    def cmd_webhook_requeue(guid):
        """Move a dead-lettered delivery back to pending with a fresh attempt window."""
        from datetime import datetime, timezone
        from app.models.security_models import WebhookDelivery
        row = WebhookDelivery.query.filter_by(guid=guid).first()
        if not row:
            click.echo('not found', err=True)
            raise SystemExit(1)
        row.status = WebhookDelivery.STATUS_PENDING
        row.attempt_count = 0
        row.next_attempt_at = datetime.now(timezone.utc)
        row.last_error = None
        db.session.commit()
        click.echo(f'requeued: {row.guid}')

    # ── Sandbox dispatch + signature helpers (ticket #141) ───────

    @provider_group.command('sandbox-dispatch')
    @click.option('--org-guid', required=True)
    @click.option('--contract-guid', required=True)
    @click.option('--concept-guid', 'concept_guids', multiple=True,
                  help='Repeatable. Sample concept GUIDs to embed in the SR.')
    @click.option('--webhook-url', default=None,
                  help='Override the PAT-configured webhook URL.')
    @click.option('--patient-guid', default='SANDBOX-PATIENT',
                  help='Synthetic patient guid. Defaults to SANDBOX-PATIENT.')
    @click.option('--immediate/--no-immediate', default=True,
                  help='Run tick() in-process after enqueuing.')
    def cmd_sandbox_dispatch(org_guid, contract_guid, concept_guids,
                             webhook_url, patient_guid, immediate):
        """End-to-end go-live rehearsal (ticket #141).

        Synthesises a service_request.dispatched event, signs it,
        sends it to the provider's webhook URL, then re-sends with the
        same X-PDHC-Event-Id to verify provider-side idempotency.
        Reports PASS/FAIL.

        #598: the logic lives in app.services.sandbox_service so this and
        POST /api/v1/admin/sandbox-dispatch cannot drift apart. This
        command is the rendering, not the implementation.
        """
        from app.services import sandbox_service

        # Resolved here rather than in the service so the CLI can give the
        # CLI-specific hint about --webhook-url.
        if not webhook_url:
            webhook_url = sandbox_service.resolve_webhook_url(
                org_guid, contract_guid,
            )
            if not webhook_url:
                click.echo('error: no active PAT with push_endpoint_url; '
                           'pass --webhook-url to override.', err=True)
                raise SystemExit(2)

        data, _ = sandbox_service.run_dispatch(
            provider_org_guid=org_guid,
            contract_guid=contract_guid,
            concept_guids=list(concept_guids),
            webhook_url=webhook_url,
            patient_guid=patient_guid,
            immediate=immediate,
        )

        click.echo(f'sandbox-dispatch  org={org_guid}  contract={contract_guid}')
        click.echo(f'  sr_guid={data["service_request_guid"]}  url={webhook_url}')
        d = data['delivery']
        click.echo(f'  delivery #1: status={d["status"]} '
                   f'code={d["response_code"]} '
                   f'event_id={d["event_id"]}')

        if data.get('stage') == 'first_delivery':
            click.echo(f'FAIL on first delivery: {data["message"]}', err=True)
            raise SystemExit(1)

        r = data['replay']
        click.echo(f'  delivery #2 (replay): code={r["response_code"]} '
                   f'event_id={r["event_id"]}  ok={r["ok"]}')

        if data['result'] != 'PASS':
            click.echo(f'FAIL on idempotent replay: provider did not return '
                       f'2xx — {data["message"]}', err=True)
            raise SystemExit(1)

        click.echo(f'PASS  delivery_guid_1={d["guid"]}')

    @provider_group.command('sandbox-sign')
    @click.option('--org-guid', required=True)
    @click.option('--payload-file', required=True,
                  type=click.Path(exists=True, dir_okay=False))
    def cmd_sandbox_sign(org_guid, payload_file):
        """Print the headers + body the dispatcher would send for a
        given payload file. Lets a provider engineer verify their
        local HMAC implementation against PDHC's signature.

        #598: shares app.services.sandbox_service with
        POST /api/v1/admin/sandbox-sign.
        """
        from app.services import sandbox_service

        with open(payload_file, 'rb') as fh:
            body = fh.read()

        data, status = sandbox_service.sign_payload(org_guid, body)
        if status != 200:
            click.echo(f'error: no active signing secret for org {org_guid}',
                       err=True)
            raise SystemExit(2)

        for name, value in data['headers'].items():
            click.echo(f'{name}: {value}')
        click.echo('')
        click.echo(data['body'])
