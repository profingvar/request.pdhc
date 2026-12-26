"""seed-1177-pat takes the webhook key from configuration, never from source."""
from unittest.mock import patch


def _run(app, key):
    with patch.dict(app.config, {'FORMS_1177_API_KEY': key}), \
            patch('app.services.pat_service.issue_pat',
                  return_value=({'guid': 'g', 'raw_token': 't'}, 201)) as issue:
        return app.test_cli_runner().invoke(args=['seed-1177-pat']), issue


def test_uses_the_configured_key(app):
    result, issue = _run(app, 'configured-key')
    assert result.exit_code == 0, result.output
    assert issue.call_args.kwargs['push_auth_key'] == 'configured-key'


def test_refuses_without_a_key(app):
    result, issue = _run(app, '')
    assert result.exit_code != 0
    assert 'FORMS_1177_API_KEY' in result.output
    issue.assert_not_called()
