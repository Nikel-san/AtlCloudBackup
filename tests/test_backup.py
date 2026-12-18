import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

import backup
import playwright_backup


class PlaywrightAuthenticationTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            'HOST_URL': 'tenant.atlassian.net',
            'USER_EMAIL': 'service@example.com',
            'USER_PASSWORD': 'password',
            'API_TOKEN': 'api-token',
            'INCLUDE_ATTACHMENTS': False,
        }
        self.atlas = playwright_backup.PlaywrightAtlassian(self.config)

    def test_persistent_profiles_are_separate_and_reject_unsafe_tenant(self):
        other = playwright_backup.PlaywrightAtlassian(
            dict(self.config, HOST_URL='other.atlassian.net')
        )
        self.assertNotEqual(self.atlas._profile_dir, other._profile_dir)
        self.assertEqual(os.path.basename(self.atlas._profile_dir), 'tenant.atlassian.net')
        with self.assertRaises(ValueError):
            playwright_backup.PlaywrightAtlassian(dict(self.config, TENANT='../other'))
        pw = Mock()
        context = pw.chromium.launch_persistent_context.return_value
        page = Mock()
        context.pages = [page]
        self.assertEqual(self.atlas._launch(pw), (context, page))
        pw.chromium.launch_persistent_context.assert_called_once_with(
            user_data_dir=self.atlas._profile_dir, headless=True
        )

    def test_existing_session_and_expired_session_open_both_backup_pages(self):
        for path in ('/secure/admin/CloudExport.jspa',
                     '/wiki/plugins/servlet/ondemandbackupmanager/admin'):
            for expired in (False, True):
                with self.subTest(path=path, expired=expired):
                    page = Mock()
                    target = 'https://tenant.atlassian.net' + path
                    page.url = target
                    page.locator.return_value.first.is_visible.return_value = False
                    if expired:
                        def navigate(*args, **kwargs):
                            page.url = ('https://id.atlassian.com/login'
                                        if page.goto.call_count == 1 else target)
                        page.goto.side_effect = navigate
                    with patch.object(self.atlas, '_login') as login:
                        self.atlas._open_backup_page(page, target)
                    self.assertEqual(login.call_count, int(expired))
                    self.assertEqual(page.goto.call_count, 2 if expired else 1)
                    for call in page.goto.call_args_list:
                        self.assertEqual(call.kwargs['wait_until'], 'domcontentloaded')

    def test_login_redirect_to_backup_page_does_not_navigate_again(self):
        target = 'https://tenant.atlassian.net/secure/admin/CloudExport.jspa'
        page = Mock(url=target)
        page.goto.side_effect = lambda *args, **kwargs: setattr(
            page, 'url', 'https://id.atlassian.com/login'
        )
        with patch.object(self.atlas, '_login', side_effect=lambda p: setattr(
            p, 'url', target + '?redirected=true'
        )), patch.object(self.atlas, '_handle_websudo'):
            self.atlas._open_backup_page(page, target)
        page.goto.assert_called_once_with(target, wait_until='domcontentloaded', timeout=300000)

    def test_aborted_navigation_allows_redirect_but_other_errors_propagate(self):
        target = 'https://tenant.atlassian.net/secure/admin/CloudExport.jspa'
        for abort_after_login in (False, True):
            with self.subTest(abort_after_login=abort_after_login):
                page = Mock(url=target)

                def navigate(*args, **kwargs):
                    if page.goto.call_count == 1 and abort_after_login:
                        page.url = 'https://id.atlassian.com/login'
                        return
                    page.url = target
                    raise playwright_backup.PlaywrightError('net::ERR_ABORTED')

                page.goto.side_effect = navigate
                with patch.object(self.atlas, '_login'), patch.object(self.atlas, '_handle_websudo') as websudo:
                    self.atlas._open_backup_page(page, target)
                self.assertEqual(page.goto.call_count, 2 if abort_after_login else 1)
                websudo.assert_called_once_with(page)

        page = Mock(url=target)
        page.goto.side_effect = playwright_backup.PlaywrightError('net::ERR_FAILED')
        with self.assertRaisesRegex(playwright_backup.PlaywrightError, 'ERR_FAILED'):
            self.atlas._open_backup_page(page, target)

    def test_websudo_uses_password_and_rejects_unexpected_host(self):
        page = Mock(url='https://tenant.atlassian.net/secure/admin/WebSudoAuthenticate.jspa')
        password = page.locator.return_value.first
        password.is_visible.return_value = True
        self.atlas._handle_websudo(page)
        password.fill.assert_called_once_with('password')
        password.wait_for.assert_called_once_with(state='hidden', timeout=300000)
        page.url = 'https://attacker.invalid/verify'
        password.fill.reset_mock()
        with self.assertRaises(RuntimeError):
            self.atlas._handle_websudo(page)
        password.fill.assert_not_called()

    def test_login_uses_direct_selectors_and_service_password(self):
        for already_on_login in (True, False):
            with self.subTest(already_on_login=already_on_login):
                page = Mock(url=(
                    'https://id.atlassian.com/login' if already_on_login
                    else 'https://tenant.atlassian.net/'
                ))
                email, password, submit = Mock(), Mock(), Mock()
                locators = {
                    'input#username, input[name="username"], input[type="email"]': email,
                    'input#password, input[name="password"], input[type="password"]': password,
                    'button#login-submit, button[type="submit"]': submit,
                }
                page.locator.side_effect = lambda selector: Mock(first=locators[selector])
                with patch.object(self.atlas, '_handle_mfa') as handle_mfa:
                    self.atlas._do_login_flow(page)
                if already_on_login:
                    page.goto.assert_not_called()
                else:
                    page.goto.assert_called_once_with(
                        'https://tenant.atlassian.net/login',
                        wait_until='domcontentloaded', timeout=300000,
                    )
                email.wait_for.assert_called_once_with(state='visible', timeout=30000)
                email.fill.assert_called_once_with('service@example.com')
                password.wait_for.assert_called_once_with(state='visible', timeout=30000)
                password.fill.assert_called_once_with('password')
                self.assertEqual(submit.click.call_count, 2)
                self.assertEqual(page.wait_for_url.call_count, 2)
                first_wait, final_wait = page.wait_for_url.call_args_list
                self.assertEqual(first_wait.kwargs['timeout'], 300000)
                self.assertFalse(first_wait.args[0]('https://id.atlassian.com/login'))
                self.assertTrue(first_wait.args[0]('https://id.atlassian.com/verify'))
                self.assertTrue(first_wait.args[0]('https://tenant.atlassian.net/backup'))
                self.assertEqual(final_wait.kwargs['timeout'], 300000)
                self.assertFalse(final_wait.args[0]('https://id.atlassian.com/verify'))
                self.assertTrue(final_wait.args[0]('https://tenant.atlassian.net/backup'))
                handle_mfa.assert_called_once_with(page)

    def test_login_rejects_unexpected_host_before_entering_credentials(self):
        page = Mock(url='https://attacker.invalid/login')
        with self.assertRaisesRegex(RuntimeError, 'unexpected login host'):
            self.atlas._do_login_flow(page)
        page.locator.assert_not_called()

    def test_login_checks_mfa_after_initial_timeout_and_reports_final_timeout(self):
        page = Mock(url='https://id.atlassian.com/login')
        timeout = playwright_backup.PlaywrightTimeoutError('timed out')
        page.wait_for_url.side_effect = [timeout, timeout]
        with patch.object(self.atlas, '_handle_mfa') as handle_mfa:
            with self.assertRaisesRegex(RuntimeError, 'redirect to the tenant timed out'):
                self.atlas._do_login_flow(page)
        handle_mfa.assert_called_once_with(page)
        self.assertEqual(page.wait_for_url.call_count, 2)

    def test_login_does_not_suppress_unexpected_wait_errors(self):
        page = Mock(url='https://id.atlassian.com/login')
        page.wait_for_url.side_effect = playwright_backup.PlaywrightError('page closed')
        with patch.object(self.atlas, '_handle_mfa') as handle_mfa:
            with self.assertRaisesRegex(playwright_backup.PlaywrightError, 'page closed'):
                self.atlas._do_login_flow(page)
        handle_mfa.assert_not_called()

    def test_failed_websudo_is_reported(self):
        page = Mock(url='https://tenant.atlassian.net/secure/admin/WebSudoAuthenticate.jspa')
        password = page.locator.return_value.first
        password.is_visible.return_value = True
        password.wait_for.side_effect = playwright_backup.PlaywrightTimeoutError('timed out')
        with self.assertRaisesRegex(RuntimeError, 'WebSudo authentication failed'):
            self.atlas._handle_websudo(page)

    def test_totp_is_submitted_and_missing_totp_fails_headless(self):
        page = Mock(url='https://id.atlassian.com/verify')
        code = page.locator.return_value.first
        code.is_visible.return_value = True
        with self.assertRaises(RuntimeError):
            self.atlas._handle_mfa(page)
        self.atlas.config['TOTP_SECRET'] = 'JBSWY3DPEHPK3PXP'
        with patch('pyotp.TOTP') as totp:
            totp.return_value.now.return_value = '123456'
            self.atlas._handle_mfa(page)
        code.fill.assert_called_once_with('123456')
        code.wait_for.assert_any_call(state='hidden', timeout=300000)

    def test_browser_cookies_are_available_for_downloads_and_uploads(self):
        context = Mock()
        context.cookies.return_value = [{
            'name': 'session', 'value': 'value', 'domain': '.tenant.atlassian.net',
            'path': '/wiki', 'secure': True, 'expires': -1,
        }]
        self.atlas._inject_cookies_into_session(context)
        cookie = next(iter(self.atlas.session.cookies))
        self.assertEqual((cookie.name, cookie.domain, cookie.path),
                         ('session', '.tenant.atlassian.net', '/wiki'))
        self.assertTrue(cookie.secure)
        self.assertIsNone(self.atlas.session.auth)

    def test_playwright_requires_service_password(self):
        with self.assertRaisesRegex(ValueError, 'USER_PASSWORD'):
            playwright_backup.PlaywrightAtlassian(dict(self.config, USER_PASSWORD=''))

    def test_disabled_backup_button_waits_or_returns_existing_link(self):
        for product in ('jira', 'confluence'):
            for outcome in ('enabled', 'existing', 'missing'):
                with self.subTest(product=product, outcome=outcome):
                    page = Mock()
                    link = Mock()
                    link.is_visible.side_effect = [False, outcome != 'missing']
                    link.get_attribute.return_value = (
                        '/plugins/servlet/export/download' if product == 'jira'
                        else '/wiki/download/new.zip'
                    )
                    button = page.get_by_role.return_value.and_.return_value.first
                    button.is_disabled.return_value = True
                    page.get_by_label.return_value.is_visible.return_value = False
                    page.locator.side_effect = lambda selector: (
                        Mock(first=link) if selector.startswith(('a[', 'span#backupLocation'))
                        else Mock()
                    )
                    with patch.object(self.atlas, '_open_backup_page'), \
                            patch.object(self.atlas, '_check_backup_rate_limit') as check_rate_limit, \
                            patch('playwright_backup.time.sleep'), \
                            patch('playwright_backup.expect') as expect:
                        if outcome != 'enabled':
                            expect.return_value.to_be_enabled.side_effect = AssertionError('timed out')
                        run_backup = getattr(self.atlas, f'_do_{product}_backup')
                        if outcome == 'missing':
                            with self.assertRaisesRegex(RuntimeError, 'disabled'):
                                run_backup(page)
                        else:
                            self.assertEqual(
                                run_backup(page),
                                'https://tenant.atlassian.net' + link.get_attribute.return_value,
                            )

                    expect.assert_called_once_with(button)
                    expect.return_value.to_be_enabled.assert_called_once_with(timeout=120_000)
                    if outcome == 'enabled':
                        button.click.assert_called_once()
                        check_rate_limit.assert_called_once_with(page)
                    else:
                        button.click.assert_not_called()
                        check_rate_limit.assert_not_called()

    def test_backup_button_uses_visible_fallback_and_surfaces_errors(self):
        page = Mock()
        role_button = page.get_by_role.return_value.and_.return_value.first
        role_button.wait_for.side_effect = playwright_backup.PlaywrightTimeoutError('not visible')
        fallback = page.locator.return_value.and_.return_value.first
        fallback.is_disabled.return_value = False

        self.assertTrue(self.atlas._click_backup_button(page))
        self.assertEqual(
            [call.kwargs['name'] for call in page.get_by_role.call_args_list],
            ['Create backup for cloud', 'Backup', 'Start backup', 'Export', 'Submit'],
        )
        self.assertTrue(all(call.kwargs['exact'] for call in page.get_by_role.call_args_list))
        page.locator.assert_any_call(
            'input[value="Create backup for cloud"]:visible, #submit:visible, '
            'input[type="submit"]:visible, button[type="submit"]:visible'
        )
        fallback.click.assert_called_once_with(timeout=5_000)

        fallback.click.side_effect = playwright_backup.PlaywrightError('page closed')
        with self.assertRaisesRegex(playwright_backup.PlaywrightError, 'page closed'):
            self.atlas._click_backup_button(page)

    def test_rate_limit_is_checked_only_after_click_and_returns_existing_link(self):
        for product in ('jira', 'confluence'):
            with self.subTest(product=product):
                page = Mock()
                link = page.locator.return_value.first
                link.is_visible.return_value = True
                link.get_attribute.return_value = '/backup.zip'
                page.get_by_label.return_value.is_visible.return_value = False
                with patch.object(self.atlas, '_open_backup_page'), \
                        patch.object(self.atlas, '_click_backup_button', return_value=True) as click, \
                        patch.object(self.atlas, '_check_backup_rate_limit') as check_rate_limit, \
                        patch.object(self.atlas, 'is_already_downloaded', return_value=True), \
                        patch('playwright_backup.time.sleep'):
                    def check_after_click(checked_page):
                        click.assert_called_once_with(checked_page)
                        raise RuntimeError('rate limited')

                    check_rate_limit.side_effect = check_after_click
                    self.assertEqual(
                        getattr(self.atlas, f'_do_{product}_backup')(page),
                        'https://tenant.atlassian.net/backup.zip',
                    )
                    check_rate_limit.assert_called_once_with(page)

    def test_confluence_rate_limit_finds_existing_link_before_or_after_click(self):
        for outcome in ('captured', 'late', 'disabled', 'missing'):
            with self.subTest(outcome=outcome):
                page = Mock()
                link = Mock()
                link.is_visible.side_effect = (
                    [True] if outcome == 'captured'
                    else [False, outcome != 'missing']
                )
                link.get_attribute.return_value = '/wiki/download/backup.zip'
                page.locator.side_effect = lambda selector: (
                    Mock(first=link) if selector == playwright_backup._CONFLUENCE_BACKUP_LINK_SELECTOR
                    else Mock()
                )
                with patch.object(self.atlas, '_open_backup_page'), \
                        patch.object(self.atlas, '_click_backup_button',
                                     return_value=outcome != 'disabled'), \
                        patch.object(self.atlas, '_check_backup_rate_limit',
                                     side_effect=RuntimeError('rate limited')) as check_rate_limit:
                    if outcome == 'missing':
                        with self.assertRaisesRegex(
                            RuntimeError,
                            '^Backup rate limit reached and no previous backup link is available on the page\\.$',
                        ):
                            self.atlas._do_confluence_backup(page)
                    else:
                        self.assertEqual(
                            self.atlas._do_confluence_backup(page),
                            'https://tenant.atlassian.net/wiki/download/backup.zip',
                        )
                link.wait_for.assert_called_once_with(state='visible', timeout=10_000)
                if outcome == 'disabled':
                    check_rate_limit.assert_not_called()
                else:
                    check_rate_limit.assert_called_once_with(page)

    def test_confluence_fallback_link_selectors_in_browser(self):
        cases = (
            ('<a href="/wiki/download/file">file</a>', '/wiki/download/file'),
            ('<a href="/download/file">file</a>', '/download/file'),
            ('<a href="/files/file.zip">file</a>', '/files/file.zip'),
            ('<a href="/files/file">Download</a>', '/files/file'),
            ('<div id="backupLocation"><a href="/files/file">file</a></div>', '/files/file'),
            ('<span id="backupLocation"><a href="/files/file">file</a></span>', '/files/file'),
        )
        with playwright_backup.sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch(headless=True)
            except playwright_backup.PlaywrightError:
                try:
                    browser = playwright.chromium.launch(channel='chrome', headless=True)
                except playwright_backup.PlaywrightError:
                    self.skipTest('No Playwright Chromium or Chrome browser is available')
            try:
                page = browser.new_page()
                for html, href in cases:
                    for clicked in (True, False):
                        with self.subTest(html=html, clicked=clicked):
                            page.set_content(
                                '<a href="/download/hidden" style="display:none">hidden</a>' + html
                            )
                            with patch.object(self.atlas, '_open_backup_page'), \
                                    patch.object(self.atlas, '_click_backup_button', return_value=clicked), \
                                    patch.object(self.atlas, '_check_backup_rate_limit',
                                                 side_effect=RuntimeError('rate limited')):
                                self.assertEqual(
                                    self.atlas._do_confluence_backup(page),
                                    'https://tenant.atlassian.net' + href,
                                )
            finally:
                browser.close()

    def test_jira_waits_for_new_link_after_click(self):
        page = Mock()
        link = page.locator.return_value.first
        link.is_visible.return_value = True
        link.get_attribute.side_effect = [
            '/plugins/servlet/export/old.zip',
            '/plugins/servlet/export/new.zip',
        ]
        page.get_by_label.return_value.is_visible.return_value = False
        with patch.object(self.atlas, '_open_backup_page'), \
                patch.object(self.atlas, '_check_backup_rate_limit'), \
                patch.object(self.atlas, '_click_backup_button', return_value=True), \
                patch('playwright_backup.time.sleep'), \
                patch('playwright_backup.expect') as expect:
            self.assertEqual(
                self.atlas._do_jira_backup(page),
                'https://tenant.atlassian.net/plugins/servlet/export/new.zip',
            )
        expect.assert_called_once_with(link)
        expect.return_value.not_to_have_attribute.assert_called_once_with(
            'href', '/plugins/servlet/export/old.zip', timeout=600_000,
        )


class HandleCompletedBackupTests(unittest.TestCase):
    def test_runs_post_backup_command_after_successful_backup(self):
        atlas = Mock()
        atlas.generate_filename.return_value = 'confluence_backup.zip'
        atlas.is_already_downloaded.return_value = None
        config = {
            'DOWNLOAD_LOCALLY': True,
            'UNZIP_BACKUP': True,
            'POST_BACKUP_COMMAND': 'restic backup /app/backups',
        }

        with patch('backup.run_post_backup_command') as run_post_backup_command:
            backup.handle_completed_backup(atlas, config, 'https://example.invalid/fileId=abc', 'confluence')

        expected_backup_path = os.path.join(os.path.dirname(os.path.abspath(backup.__file__)), 'backups', 'confluence')
        atlas.download_file.assert_called_once_with('https://example.invalid/fileId=abc', 'confluence_backup.zip')
        atlas.unzip_backup.assert_called_once_with('confluence_backup.zip', 'confluence')
        run_post_backup_command.assert_called_once_with(config, backup_path=expected_backup_path, backup_type='confluence')

    def test_runs_post_backup_command_with_zip_path_when_unzip_disabled(self):
        atlas = Mock()
        atlas.generate_filename.return_value = 'jira_backup.zip'
        atlas.is_already_downloaded.return_value = None
        config = {
            'DOWNLOAD_LOCALLY': True,
            'UNZIP_BACKUP': False,
            'POST_BACKUP_COMMAND': 'echo done',
        }

        with patch('backup.run_post_backup_command') as run_post_backup_command:
            backup.handle_completed_backup(atlas, config, 'https://example.invalid/fileId=abc', 'jira')

        expected_backup_path = os.path.join(os.path.dirname(os.path.abspath(backup.__file__)), 'backups', 'jira_backup.zip')
        atlas.download_file.assert_called_once_with('https://example.invalid/fileId=abc', 'jira_backup.zip')
        atlas.unzip_backup.assert_not_called()
        run_post_backup_command.assert_called_once_with(config, backup_path=expected_backup_path, backup_type='jira')

    def test_skips_post_backup_command_when_backup_already_exists(self):
        atlas = Mock()
        atlas.generate_filename.return_value = 'jira_backup.zip'
        atlas.is_already_downloaded.return_value = 'jira_backup.zip'
        config = {
            'DOWNLOAD_LOCALLY': True,
            'POST_BACKUP_COMMAND': 'restic backup /app/backups',
        }

        with patch('backup.run_post_backup_command') as run_post_backup_command:
            backup.handle_completed_backup(atlas, config, 'https://example.invalid/fileId=abc', 'jira')

        atlas.download_file.assert_not_called()
        run_post_backup_command.assert_not_called()


class RunPostBackupCommandTests(unittest.TestCase):
    def test_logs_stdout_and_stderr_for_successful_command(self):
        stdout = io.StringIO()
        completed_process = Mock(returncode=0, stdout='done\n', stderr='warning\n')
        backup_path = '/app/backups/jira_backup.zip'
        backup_dir = '/app/backups'

        with patch('backup.subprocess.run', return_value=completed_process) as subprocess_run:
            with redirect_stdout(stdout):
                backup.run_post_backup_command(
                    {'POST_BACKUP_COMMAND': 'echo {backup_filename} {backup_type} {backup_dir} {backup_path}'},
                    backup_path=backup_path,
                    backup_type='jira'
                )

        subprocess_run.assert_called_once()
        called_command = subprocess_run.call_args.args[0]
        called_env = subprocess_run.call_args.kwargs['env']
        self.assertEqual(called_command, 'echo jira_backup.zip jira /app/backups /app/backups/jira_backup.zip')
        self.assertEqual(called_env['BACKUP_PATH'], backup_path)
        self.assertEqual(called_env['BACKUP_FILENAME'], 'jira_backup.zip')
        self.assertEqual(called_env['BACKUP_TYPE'], 'jira')
        self.assertEqual(called_env['BACKUP_DIR'], backup_dir)
        output = stdout.getvalue()
        self.assertIn('-> Running POST_BACKUP_COMMAND: echo jira_backup.zip jira /app/backups /app/backups/jira_backup.zip', output)
        self.assertIn('-> POST_BACKUP_COMMAND stdout:', output)
        self.assertIn('done', output)
        self.assertIn('-> POST_BACKUP_COMMAND stderr:', output)
        self.assertIn('warning', output)
        self.assertNotIn('exited with code', output)

    def test_warns_but_does_not_raise_for_non_zero_exit(self):
        stdout = io.StringIO()
        completed_process = Mock(returncode=23, stdout='', stderr='restic failed\n')

        with patch('backup.subprocess.run', return_value=completed_process):
            with redirect_stdout(stdout):
                backup.run_post_backup_command({'POST_BACKUP_COMMAND': 'restic backup /app/backups'})

        output = stdout.getvalue()
        self.assertIn('-> Warning: POST_BACKUP_COMMAND exited with code 23', output)
        self.assertIn('restic failed', output)

    def test_runs_command_unchanged_when_command_contains_literal_braces(self):
        stdout = io.StringIO()
        completed_process = Mock(returncode=0, stdout='', stderr='')

        with patch('backup.subprocess.run', return_value=completed_process) as subprocess_run:
            with redirect_stdout(stdout):
                backup.run_post_backup_command({'POST_BACKUP_COMMAND': 'echo {1..3}'})

        self.assertEqual(subprocess_run.call_args.args[0], 'echo {1..3}')
        output = stdout.getvalue()
        self.assertIn('placeholder substitution failed', output)


def _make_atlas(tmp_dir):
    """Create a minimal Atlassian instance whose backups dir is tmp_dir."""
    config = {
        'USER_EMAIL': 'user@example.com',
        'API_TOKEN': 'token',
        'HOST_URL': 'example.atlassian.net',
        'INCLUDE_ATTACHMENTS': 'true',
    }
    atlas = backup.Atlassian(config)
    # Redirect the backups dir to tmp_dir
    atlas._backups_dir = tmp_dir
    return atlas


class BackupRegistryTests(unittest.TestCase):
    """Tests for the local UUID registry written by _record_uuid_in_registry."""

    UUID = '12345678-1234-1234-1234-123456789abc'

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        config = {
            'USER_EMAIL': 'u@example.com',
            'API_TOKEN': 't',
            'HOST_URL': 'x.atlassian.net',
            'INCLUDE_ATTACHMENTS': 'true',
        }
        self.atlas = backup.Atlassian(config)

    def _set_registry_path(self):
        """Patch _registry_path so it uses the temp directory."""
        registry_path = os.path.join(self.tmp, '.backup_registry.json')
        self.atlas._registry_path = lambda: registry_path
        return registry_path

    def test_record_uuid_creates_registry_with_entry(self):
        self._set_registry_path()
        self.atlas._record_uuid_in_registry(self.UUID, filename='jira_file.zip', backup_type='jira')
        registry = self.atlas._load_registry()
        self.assertIn(self.UUID, registry)
        entry = registry[self.UUID]
        self.assertEqual(entry['filename'], 'jira_file.zip')
        self.assertEqual(entry['backup_type'], 'jira')
        self.assertIn('downloaded_at', entry)

    def test_record_uuid_appends_without_overwriting_others(self):
        self._set_registry_path()
        other_uuid = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        self.atlas._record_uuid_in_registry(other_uuid, filename='old.zip', backup_type='confluence')
        self.atlas._record_uuid_in_registry(self.UUID, filename='new.zip', backup_type='jira')
        registry = self.atlas._load_registry()
        self.assertIn(other_uuid, registry)
        self.assertIn(self.UUID, registry)

    def test_load_registry_returns_empty_dict_when_file_missing(self):
        self._set_registry_path()
        result = self.atlas._load_registry()
        self.assertEqual(result, {})

    def test_load_registry_returns_empty_dict_on_corrupt_json(self):
        registry_path = self._set_registry_path()
        os.makedirs(os.path.dirname(registry_path), exist_ok=True)
        with open(registry_path, 'w') as f:
            f.write('NOT JSON{{')
        result = self.atlas._load_registry()
        self.assertEqual(result, {})


class IsAlreadyDownloadedRegistryTests(unittest.TestCase):
    """Tests that is_already_downloaded checks the registry for unzipped backups."""

    UUID = '12345678-1234-1234-1234-123456789abc'
    BACKUP_URL = 'https://x.atlassian.net/plugins/servlet/export/download?fileId=12345678-1234-1234-1234-123456789abc'

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        config = {
            'USER_EMAIL': 'u@example.com',
            'API_TOKEN': 't',
            'HOST_URL': 'x.atlassian.net',
            'INCLUDE_ATTACHMENTS': 'true',
        }
        self.atlas = backup.Atlassian(config)
        registry_path = os.path.join(self.tmp, '.backup_registry.json')
        self.atlas._registry_path = lambda: registry_path

    def _write_registry(self, data):
        path = self.atlas._registry_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            json.dump(data, f)

    def test_returns_filename_from_registry_when_zip_absent(self):
        self._write_registry({
            self.UUID: {'filename': 'jira_01052026_1030_{}.zip'.format(self.UUID), 'backup_type': 'jira', 'downloaded_at': '2026-05-01T10:30:00'},
        })
        # Patch out filesystem check so only the registry path is exercised
        with patch('os.path.isdir', return_value=False):
            result = self.atlas.is_already_downloaded(self.BACKUP_URL)
        self.assertEqual(result, 'jira_01052026_1030_{}.zip'.format(self.UUID))

    def test_returns_none_when_uuid_not_in_registry_or_filesystem(self):
        self._write_registry({})
        with patch('os.path.isdir', return_value=False):
            result = self.atlas.is_already_downloaded(self.BACKUP_URL)
        self.assertIsNone(result)


class UnzipBackupRegistryTests(unittest.TestCase):
    """Tests that unzip_backup records the UUID in the registry."""

    UUID = '12345678-1234-1234-1234-123456789abc'

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        config = {
            'USER_EMAIL': 'u@example.com',
            'API_TOKEN': 't',
            'HOST_URL': 'x.atlassian.net',
            'INCLUDE_ATTACHMENTS': 'true',
        }
        self.atlas = backup.Atlassian(config)
        registry_path = os.path.join(self.tmp, '.backup_registry.json')
        self.atlas._registry_path = lambda: registry_path

    def test_unzip_records_uuid_in_registry(self):
        import zipfile

        local_filename = 'jira_01052026_1030_{}.zip'.format(self.UUID)
        backups_dir = os.path.join(self.tmp, 'backups')
        os.makedirs(backups_dir, exist_ok=True)

        zip_path = os.path.join(backups_dir, local_filename)
        with zipfile.ZipFile(zip_path, 'w') as zf:
            zf.writestr('backup.xml', '<backup/>')

        with patch('backup.os.path.dirname', return_value=self.tmp), \
             patch('backup.os.path.abspath', side_effect=lambda p: p):
            self.atlas.unzip_backup(local_filename, 'jira')

        registry = self.atlas._load_registry()
        self.assertIn(self.UUID, registry)
        self.assertEqual(registry[self.UUID]['backup_type'], 'jira')
        # zip should have been removed
        self.assertFalse(os.path.exists(zip_path))
