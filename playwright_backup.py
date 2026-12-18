"""
playwright_backup.py – Playwright-based Web UI backup driver for Atlassian Cloud.

This module provides a drop-in replacement for the REST-API-based ``Atlassian``
class in ``backup.py``.  It launches a Chromium browser, authenticates through
the Atlassian Cloud web UI, triggers a backup, waits for it to finish, and
returns the download URL.  All upload / file-handling helpers (download_file,
stream_to_s3, …) are inherited unchanged from the base ``Atlassian`` class so
that the rest of ``backup.py`` does not need to know which backend is being used.

Usage
-----
Instantiate ``PlaywrightAtlassian`` exactly like ``Atlassian`` and call the
same public methods:

    from playwright_backup import PlaywrightAtlassian
    atlass = PlaywrightAtlassian(config)
    url = atlass.create_jira_backup()

The class reads these additional keys from *config*:

* ``PLAYWRIGHT_HEADLESS`` (bool, default ``True``) – run browser headless.
* ``PLAYWRIGHT_MFA_TIMEOUT`` (int, default ``120``) – seconds to wait for
  manual MFA completion when running in headed mode.
* ``PLAYWRIGHT_LOGIN_TIMEOUT`` (int, default ``300``) – seconds to wait for
  each navigation step during login (page load, network idle, etc.).
* ``USER_PASSWORD`` – password of the dedicated Atlassian service account.
* ``BROWSER_PROFILES_DIR`` – directory containing persistent tenant profiles.
* ``TENANT`` – optional profile name, defaulting to the configured host name.
* ``TOTP_SECRET`` – optional authenticator secret for automated two-step login.
"""

import time
import os
import re
from urllib.parse import urljoin, urlsplit

from backup import Atlassian

try:
    from playwright.sync_api import (
        sync_playwright, expect, Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError,
    )
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        "playwright is required for Playwright mode. "
        "Install it with:  pip install playwright && playwright install chromium"
    ) from exc


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Seconds to wait after triggering a Confluence backup before polling for the
# new download link.  The page often still shows the *previous* backup's link
# immediately after the button is clicked; this delay gives the server time to
# start generating a new backup and update the link.
_CONFLUENCE_BACKUP_INITIAL_WAIT: int = 30

# Maximum seconds to wait for a new Confluence backup download link to appear.
_CONFLUENCE_BACKUP_LINK_TIMEOUT: int = 3600  # 10 minutes

# Seconds between polling attempts when waiting for a new backup link.
_CONFLUENCE_BACKUP_POLL_INTERVAL: int = 5

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_SSO_INDICATORS = [
    "okta.com",
    "onelogin.com",
    "auth0.com",
    "microsoft.com/adfs",
    "microsoftonline.com",
    "login.microsoftonline",
    "shibboleth",
    "pingidentity",
    "google.com/accounts",
]


def _is_sso_page(url: str) -> bool:
    """Return True when the current URL looks like a third-party SSO page."""
    url_lower = url.lower()
    return any(indicator in url_lower for indicator in _SSO_INDICATORS)


# ---------------------------------------------------------------------------
# PlaywrightAtlassian
# ---------------------------------------------------------------------------

class PlaywrightAtlassian(Atlassian):
    """Drives the Atlassian Cloud web UI via Playwright to create backups.

    All upload / download helpers are inherited from :class:`~backup.Atlassian`
    so only the backup-creation methods are overridden here.
    """

    def __init__(self, config):
        for key in ("HOST_URL", "USER_EMAIL", "USER_PASSWORD", "API_TOKEN"):
            if not isinstance(config.get(key), str) or not config[key].strip():
                raise ValueError(f"{key} must be configured for Playwright mode")
        super().__init__(config)
        self._headless: bool = config.get("PLAYWRIGHT_HEADLESS", True)
        self._mfa_timeout: int = int(config.get("PLAYWRIGHT_MFA_TIMEOUT", 120))
        self._login_timeout: int = int(config.get("PLAYWRIGHT_LOGIN_TIMEOUT", 300))
        host = urlsplit("//" + config["HOST_URL"])
        if not host.hostname or host.path or host.username or host.password:
            raise ValueError("HOST_URL must contain a host name, not a URL or path")
        self._host_name = host.hostname
        tenant = config.get("TENANT") or self._host_name
        if not isinstance(tenant, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", tenant) or tenant.endswith("."):
            raise ValueError("TENANT must be a single safe directory name")
        if tenant.split(".")[0].upper() in (
            "CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "COM5",
            "COM6", "COM7", "COM8", "COM9", "LPT1", "LPT2", "LPT3", "LPT4",
            "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
        ):
            raise ValueError("TENANT is a reserved directory name")
        profiles_dir = config.get("BROWSER_PROFILES_DIR") or "browser_profiles"
        if not isinstance(profiles_dir, str):
            raise ValueError("BROWSER_PROFILES_DIR must be a directory path")
        self._profile_dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), profiles_dir, tenant
        )

    # ------------------------------------------------------------------
    # Public API (mirroring Atlassian)
    # ------------------------------------------------------------------

    def create_jira_backup(self) -> str:
        """Trigger a Jira backup via the web UI and return the download URL."""
        with sync_playwright() as pw:
            context, page = self._launch(pw)
            try:
                url = self._do_jira_backup(page)
                self._inject_cookies_into_session(context)
                return url
            finally:
                context.close()

    def create_confluence_backup(self) -> str:
        """Trigger a Confluence backup via the web UI and return the download URL."""
        with sync_playwright() as pw:
            context, page = self._launch(pw)
            try:
                url = self._do_confluence_backup(page)
                self._inject_cookies_into_session(context)
                return url
            finally:
                context.close()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _launch(self, pw):
        """Launch a persistent Chromium context for this tenant."""
        context = pw.chromium.launch_persistent_context(
            user_data_dir=self._profile_dir, headless=self._headless
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()
        except Exception:
            context.close()
            raise
        return context, page

    def _login(self, page) -> None:
        """Authenticate when the persistent session has expired."""
        self._do_login_flow(page)

    def _do_login_flow(self, page) -> None:
        """Perform the actual login sequence: email → password → MFA."""
        user_email = self.config["USER_EMAIL"]
        user_password = self.config["USER_PASSWORD"]
        login_timeout_ms = self._login_timeout * 1_000
        print(f"-> Authenticating as {user_email}...")
        if not self._is_auth_redirect(page.url):
            host = self.config["HOST_URL"]
            login_url = f"https://{host}/login"
            print(f"-> Navigating to login page: {login_url}")
            page.goto(login_url, wait_until="domcontentloaded", timeout=login_timeout_ms)

        self._check_for_sso(page)
        self._check_login_origin(page)

        # ---- Email step ----
        email_input = page.locator('input#username, input[name="username"], input[type="email"]').first
        email_input.wait_for(state="visible", timeout=30_000)
        email_input.fill(user_email)
        submit_btn = page.locator('button#login-submit, button[type="submit"]').first
        submit_btn.click()

        self._check_for_sso(page)
        self._check_login_origin(page)

        # ---- Password step ----
        password_input = page.locator('input#password, input[name="password"], input[type="password"]').first
        password_input.wait_for(state="visible", timeout=30_000)
        password_input.fill(user_password)
        submit_btn = page.locator('button#login-submit, button[type="submit"]').first
        submit_btn.click()

        try:
            page.wait_for_url(
                lambda url: not self._is_auth_redirect(url) or any(
                    indicator in url.lower()
                    for indicator in ("verify", "mfa", "two-step", "two-factor", "verification")
                ),
                timeout=login_timeout_ms,
            )
        except PlaywrightTimeoutError:
            print("-> Warning: login redirect timed out; checking for MFA on the current page")
        self._handle_mfa(page)
        try:
            page.wait_for_url(
                lambda url: urlsplit(url).hostname == self._host_name,
                timeout=login_timeout_ms,
            )
        except PlaywrightTimeoutError as exc:
            raise RuntimeError("Login failed: redirect to the tenant timed out") from exc
        print("-> Login completed")

    def _check_for_sso(self, page) -> None:
        """Raise an informative error when the browser lands on a third-party SSO page."""
        if _is_sso_page(page.url):
            raise RuntimeError(
                f"Playwright mode does not support third-party SSO login.\n"
                f"Current URL: {page.url}\n"
                f"Please use the standard REST API mode (without --playwright) or configure "
                f"your Atlassian account to allow API-token authentication."
            )

    def _check_login_origin(self, page) -> None:
        current_url = urlsplit(page.url)
        if current_url.scheme != "https" or current_url.hostname not in (self._host_name, "id.atlassian.com"):
            raise RuntimeError("Refusing to enter credentials on an unexpected login host")

    def _handle_mfa(self, page) -> None:
        """Handle authenticator codes automatically or allow manual headed MFA."""
        # Heuristic: if we are still on a login / verification page after auth
        mfa_indicators = ["verify", "mfa", "two-step", "two-factor", "verification"]
        code_field = page.locator(
            'input[autocomplete="one-time-code"], input[name="code"], '
            'input[name="verificationCode"], input[name="otp"], input#code'
        ).first
        if any(indicator in page.url.lower() for indicator in mfa_indicators) or code_field.is_visible():
            secret = self.config.get("TOTP_SECRET")
            if secret:
                self._check_login_origin(page)
                try:
                    import pyotp
                except ImportError as exc:
                    raise RuntimeError("TOTP_SECRET requires pyotp; install requirements.txt") from exc
                try:
                    code_field.wait_for(state="visible", timeout=self._login_timeout * 1_000)
                    code = pyotp.TOTP(secret).now()
                except (TypeError, ValueError) as exc:
                    raise ValueError("TOTP_SECRET is not a valid authenticator secret") from exc
                code_field.fill(code)
                page.get_by_role("button", name=re.compile(r"verify|continue|log in|submit", re.I)).click()
                try:
                    code_field.wait_for(state="hidden", timeout=self._login_timeout * 1_000)
                except PlaywrightTimeoutError as exc:
                    raise RuntimeError("Two-step verification failed or timed out") from exc
                return
            if not self._headless:
                print(
                    f"-> MFA / two-step verification detected.\n"
                    f"   Complete it in the browser window within {self._mfa_timeout} seconds."
                )
                deadline = time.time() + self._mfa_timeout
                login_timeout_ms = self._login_timeout * 1_000
                while time.time() < deadline:
                    if urlsplit(page.url).hostname == self._host_name and not any(i in page.url.lower() for i in mfa_indicators):
                        print("-> MFA completed, continuing.")
                        try:
                            page.wait_for_load_state("networkidle", timeout=login_timeout_ms)
                        except PlaywrightTimeoutError:
                            print("-> Warning: page did not reach networkidle after MFA; continuing")
                        return
                    time.sleep(2)
                raise TimeoutError(
                    f"MFA was not completed within {self._mfa_timeout} seconds."
                )
            else:
                raise RuntimeError(
                    "MFA / two-step verification is required but Playwright is running in "
                    "headless mode.  Set PLAYWRIGHT_HEADLESS: false in config.yaml and retry."
                )

    def _open_backup_page(self, page, backup_page: str) -> None:
        def navigate():
            try:
                page.goto(backup_page, wait_until="domcontentloaded", timeout=self._login_timeout * 1_000)
            except PlaywrightError as exc:
                if "ERR_ABORTED" not in str(exc):
                    raise
                print("-> Navigation aborted by a redirect; checking the current page")

        navigate()
        self._check_for_sso(page)
        if self._is_auth_redirect(page.url):
            print("-> Session expired or not authenticated; logging in")
            self._login(page)
            if page.url.split("?")[0] != backup_page.split("?")[0]:
                navigate()
            self._check_for_sso(page)
            if self._is_auth_redirect(page.url):
                raise RuntimeError("Login failed: the backup page still requires authentication")
        current_url = urlsplit(page.url)
        if current_url.scheme != "https" or current_url.hostname != self._host_name:
            raise RuntimeError("Backup page redirected to an unexpected host")
        self._handle_websudo(page)

    def _handle_websudo(self, page) -> None:
        password = page.locator('input[type="password"]:visible').first
        if not password.is_visible():
            return
        current_url = urlsplit(page.url)
        if current_url.scheme != "https" or current_url.hostname != self._host_name:
            raise RuntimeError("Refusing to enter the WebSudo password on an unexpected host")
        print("-> Completing WebSudo authentication")
        password.fill(self.config["USER_PASSWORD"])
        form = password.locator("xpath=ancestor::form").first
        form.locator('button[type="submit"], input[type="submit"], button:not([type])').first.click()
        try:
            password.wait_for(state="hidden", timeout=self._login_timeout * 1_000)
        except PlaywrightTimeoutError as exc:
            raise RuntimeError("WebSudo authentication failed or timed out") from exc
        page.wait_for_load_state("load", timeout=self._login_timeout * 1_000)
        if self._is_auth_redirect(page.url):
            raise RuntimeError("WebSudo authentication redirected to login")
        current_url = urlsplit(page.url)
        if current_url.scheme != "https" or current_url.hostname != self._host_name:
            raise RuntimeError("WebSudo redirected to an unexpected host")

    def _is_auth_redirect(self, url: str) -> bool:
        """Return True when *url* indicates an authentication redirect."""
        url_lower = url.lower()
        auth_indicators = ["atlassian.com/login", "/login", "id.atlassian.com"]
        return any(ind in url_lower for ind in auth_indicators)

    def _click_backup_button(self, page) -> bool:
        """Click a visible backup button, or return False if it stays disabled."""
        eligible = page.locator(
            ':visible:not(header *):not(nav *):not([role="banner"] *):not([role="navigation"] *)'
        )
        for name in ("Create backup for cloud", "Backup", "Start backup", "Export", "Submit"):
            button = page.get_by_role("button", name=name, exact=True).and_(eligible).first
            try:
                button.wait_for(state="visible", timeout=5_000)
                break
            except PlaywrightTimeoutError:
                continue
        else:
            button = page.locator(
                'input[value="Create backup for cloud"]:visible, #submit:visible, '
                'input[type="submit"]:visible, button[type="submit"]:visible'
            ).and_(eligible).first
            button.wait_for(state="visible", timeout=5_000)

        if button.is_disabled():
            print("-> Backup button is disabled; waiting up to 120 seconds for it to become enabled.")
            try:
                expect(button).to_be_enabled(timeout=120_000)
            except AssertionError:
                if button.is_disabled():
                    return False
                raise
        button.click(timeout=5_000)
        return True

    def _disabled_backup_link(self, page, selector: str) -> str:
        """Return a visible existing backup link after the button remains disabled."""
        link = page.locator(selector).first
        if link.is_visible():
            href = link.get_attribute("href")
            if href:
                url = urljoin(f"https://{self.config['HOST_URL']}/", href)
                print(f"-> Backup button remained disabled; using existing backup: {url}")
                return url
        raise RuntimeError("Backup button remained disabled after 120 seconds and no existing backup link was found.")

    def _do_jira_backup(self, page) -> str:
        """Navigate to the Jira Cloud Export admin page, trigger backup, return URL."""
        host = self.config["HOST_URL"]
        backup_page = f"https://{host}/secure/admin/CloudExport.jspa"
        print(f"-> Navigating to Jira Cloud Export page: {backup_page}")
        self._open_backup_page(page, backup_page)

        # ---- Wait for the page JS to finish rendering ----
        # The Jira export page renders the previous backup download link via
        # JavaScript *after* the initial HTML load event fires.  Give it 10 s to
        # appear before we try to read it, otherwise we may capture an empty link
        # and lose the fallback URL we need when the site is rate-limited.
        print("-> Waiting 10 s for page to render existing backup link…")
        time.sleep(10)

        # ---- Pre-click: read any existing backup link already on the page ----
        # We always capture this before touching the button so we can fall back to
        # it both for CHECK_EXISTING_BACKUP and for rate-limit recovery below.
        pre_click_href: str = ""
        try:
            pre_click_locator = page.locator('a[href*="/plugins/servlet/export/"]:visible').first
            if pre_click_locator.is_visible(timeout=10_000):
                pre_click_href = pre_click_locator.get_attribute("href") or ""
                if pre_click_href:
                    print(f"-> Existing backup link found on page: {pre_click_href}")
        except Exception:
            pass

        # ---- Pre-click: check for a rate-limit message already on the page ----
        # Atlassian shows the rate-limit banner as soon as the export page loads
        # when a recent backup already exists; we must handle it before clicking.
        try:
            self._check_backup_rate_limit(page, wait_ms=0)
        except RuntimeError:
            # Page is already rate-limited – use the existing link if available.
            if pre_click_href:
                full_href = pre_click_href if pre_click_href.startswith("http") else f"https://{host}{pre_click_href}"
                print(f"-> Using existing Jira backup instead of creating a new one: {full_href}")
                return full_href
            # The Jira export page does not always render a visible download link
            # when rate-limited.  Fall back to the REST API to locate the last backup.
            api_url = self.get_existing_jira_backup()
            if api_url:
                print(f"-> Found existing Jira backup via REST API: {api_url}")
                print("-> Using existing backup instead of creating a new one.")
                return api_url
            raise

        # ---- Check for an existing backup we haven't downloaded yet ----
        # If CHECK_EXISTING_BACKUP is enabled and there is already a download link
        # on the page pointing to a backup UUID we don't have locally, return that
        # URL instead of triggering a new backup (covers the case where someone
        # manually created a backup via the web UI).
        if self.config.get("CHECK_EXISTING_BACKUP", False) and pre_click_href:
            full_href = pre_click_href if pre_click_href.startswith("http") else f"https://{host}{pre_click_href}"
            if not self.is_already_downloaded(full_href):
                print(f"-> Found existing Jira backup not yet downloaded locally: {full_href}")
                print("-> Skipping new backup creation and using existing backup.")
                return full_href

        # ---- Attachments checkbox ----
        include = str(self.config.get("INCLUDE_ATTACHMENTS", "false")).lower() == "true"
        try:
            checkbox = page.get_by_label("Include attachments", exact=False)
            if checkbox.is_visible():
                if include != checkbox.is_checked():
                    checkbox.click()
        except PlaywrightTimeoutError:
            pass

        # ---- Click the export / backup button ----
        if not self._click_backup_button(page):
            return self._disabled_backup_link(page, 'a[href*="/plugins/servlet/export/"]:visible')

        try:
            self._check_backup_rate_limit(page)
        except RuntimeError:
            if pre_click_href:
                full_href = pre_click_href if pre_click_href.startswith("http") else f"https://{host}{pre_click_href}"
                print(f"-> Using existing Jira backup instead of creating a new one: {full_href}")
                return full_href
            api_url = self.get_existing_jira_backup()
            if api_url:
                print(f"-> Found existing Jira backup via REST API: {api_url}")
                print("-> Using existing backup instead of creating a new one.")
                return api_url
            raise

        print("-> Backup process started, waiting for download link…")

        # ---- Wait for download link to become visible ----
        # Use a specific selector for the export servlet to avoid matching unrelated
        # /plugins/servlet/* links (e.g. /plugins/servlet/webhooks) that appear on
        # the same page before the real backup download link is ready.
        download_link = page.locator('a[href*="/plugins/servlet/export/"]:visible').first
        download_link.wait_for(state="visible", timeout=600_000)  # 10 min
        if pre_click_href:
            expect(download_link).not_to_have_attribute("href", pre_click_href, timeout=600_000)
        href = download_link.get_attribute("href")
        if not href.startswith("http"):
            href = f"https://{host}{href}"
        # Sanity-check: the href must look like an actual download, not an admin page.
        if not (href.endswith(".zip") or "fileId" in href or "export/download" in href):
            raise RuntimeError(
                f"Unexpected backup URL detected (possible page-layout mismatch): {href}\n"
                "The selector matched a non-backup link. Please report this issue."
            )
        print(f"-> Backup ready: {href}")
        return href

    def _do_confluence_backup(self, page) -> str:
        """Navigate to the Confluence Cloud backup admin page, trigger backup, return URL."""
        host = self.config["HOST_URL"]
        backup_page = f"https://{host}/wiki/plugins/servlet/ondemandbackupmanager/admin"
        print(f"-> Navigating to Confluence backup page: {backup_page}")
        self._open_backup_page(page, backup_page)

        # ---- Attachments checkbox ----
        # Confluence Cloud uses "cbAttachments2" as the checkbox name on the
        # ondemandbackupmanager page (there are two attachment checkboxes; the
        # relevant one for cloud backups has name="cbAttachments2").
        include = str(self.config.get("INCLUDE_ATTACHMENTS", "false")).lower() == "true"
        try:
            checkbox = page.locator('input[name="cbAttachments2"]')
            if checkbox.is_visible():
                if include != checkbox.is_checked():
                    checkbox.click()
        except Exception:
            pass

        # ---- Capture the existing backup link URL (if any) before clicking ----
        # The page may already show a link from a previous backup run.  We need
        # to wait for a *new* link that differs from the pre-click URL so that
        # we don't accidentally return the stale previous-backup URL.
        existing_href: str = ""
        try:
            existing_locator = page.locator('span#backupLocation a[href]:visible').first
            if existing_locator.is_visible(timeout=3_000):
                existing_href = existing_locator.get_attribute("href") or ""
        except Exception:
            pass

        # ---- Pre-click: check for a rate-limit message already on the page ----
        # Atlassian shows the rate-limit banner on page load when a recent backup
        # exists; handle it here so we don't needlessly click the button.
        try:
            self._check_backup_rate_limit(page, wait_ms=0)
        except RuntimeError:
            if existing_href:
                full_existing_href = existing_href if existing_href.startswith("http") else f"https://{host}{existing_href}"
                print(f"-> Using existing Confluence backup instead of creating a new one: {full_existing_href}")
                return full_existing_href
            raise

        # ---- Check for an existing backup we haven't downloaded yet ----
        # If CHECK_EXISTING_BACKUP is enabled and the page already shows a download
        # link pointing to a backup UUID we don't have locally, return that URL
        # instead of triggering a new backup (covers the case where someone manually
        # created a backup via the web UI).
        if self.config.get("CHECK_EXISTING_BACKUP", False) and existing_href:
            full_existing_href = existing_href if existing_href.startswith("http") else f"https://{host}{existing_href}"
            if not self.is_already_downloaded(full_existing_href):
                print(f"-> Found existing Confluence backup not yet downloaded locally: {full_existing_href}")
                print("-> Skipping new backup creation and using existing backup.")
                return full_existing_href

        # ---- Click the export / backup button ----
        if not self._click_backup_button(page):
            return self._disabled_backup_link(page, 'span#backupLocation a[href]:visible')

        try:
            self._check_backup_rate_limit(page)
        except RuntimeError:
            if existing_href:
                full_existing_href = existing_href if existing_href.startswith("http") else f"https://{host}{existing_href}"
                print(f"-> Using existing Confluence backup instead of creating a new one: {full_existing_href}")
                return full_existing_href
            raise

        print("-> Backup process started, waiting for download link…")

        # ---- Wait at least _CONFLUENCE_BACKUP_INITIAL_WAIT s before polling so
        #      the server has time to start generating the new backup and
        #      overwrite the old link. ----
        time.sleep(_CONFLUENCE_BACKUP_INITIAL_WAIT)

        # ---- Poll until a *new* backup download link appears ----
        # We retry for up to _CONFLUENCE_BACKUP_LINK_TIMEOUT seconds, checking
        # every _CONFLUENCE_BACKUP_POLL_INTERVAL seconds.
        deadline = time.time() + _CONFLUENCE_BACKUP_LINK_TIMEOUT
        href = ""
        while time.time() < deadline:
            try:
                link_locator = page.locator('span#backupLocation a[href]').first
                if link_locator.is_visible(timeout=5_000):
                    candidate = link_locator.get_attribute("href") or ""
                    if candidate and candidate != existing_href:
                        href = candidate
                        break
            except Exception:
                pass
            time.sleep(_CONFLUENCE_BACKUP_POLL_INTERVAL)

        if not href:
            raise TimeoutError(
                f"Confluence backup did not produce a new download link within "
                f"{_CONFLUENCE_BACKUP_LINK_TIMEOUT} seconds."
            )

        if not href.startswith("http"):
            href = f"https://{host}{href}"
        print(f"-> Backup ready: {href}")
        return href

    def _check_backup_rate_limit(self, page, wait_ms: int = 3_000) -> None:
        """Detect and surface the Atlassian backup-frequency rate-limit message.

        Can be called either immediately after page load (pass ``wait_ms=0``) to
        detect a rate-limit banner that Atlassian renders without any user action,
        or after a backup button is clicked (default ``wait_ms=3000``) to give the
        page time to render the banner.

        The message looks like::

            Sorry
            Backup frequency is limited. You can not make another backup right
            now. Approximate time till next allowed backup: HH hours and MM minutes

        When that message is found, its text is printed to the terminal and a
        :class:`RuntimeError` is raised so the caller exits cleanly without
        waiting unnecessarily for a download link that will never appear.
        """
        # Give the page a moment to render any error banner before we check.
        time.sleep(wait_ms / 1_000)

        rate_limit_keywords = [
            "sorry",
            "backup frequency is limited",
            "you can not make another backup",
            "you cannot make another backup",
            "approximate time till next allowed backup",
            "approximate time until next allowed backup",
        ]

        try:
            page_text = page.locator("body").inner_text(timeout=5_000)
        except Exception:
            return  # If we can't read the page, proceed and let the caller handle it

        page_text_lower = page_text.lower()
        # Require at least one of the more specific keywords to avoid false positives
        # on generic "Sorry" messages unrelated to backup rate limiting.
        specific_keywords = rate_limit_keywords[1:]
        if any(kw in page_text_lower for kw in specific_keywords):
            # Try to extract the exact message paragraph for a clean terminal output.
            message_lines = []
            for line in page_text.splitlines():
                line_stripped = line.strip()
                if not line_stripped:
                    continue
                line_lower = line_stripped.lower()
                if any(kw in line_lower for kw in rate_limit_keywords):
                    message_lines.append(line_stripped)
            message = "\n".join(message_lines) if message_lines else "Backup frequency is limited."
            print(f"-> Rate limit message from site:\n{message}")
            raise RuntimeError(message)

    def _inject_cookies_into_session(self, context) -> None:
        """Transfer cookies from the browser context into the requests.Session."""
        self.session.cookies.clear()
        for cookie in context.cookies():
            self.session.cookies.set(
                cookie["name"],
                cookie["value"],
                domain=cookie.get("domain", ""),
                path=cookie.get("path", "/"),
                secure=cookie.get("secure", False),
                expires=int(cookie["expires"]) if cookie.get("expires", -1) > 0 else None,
            )
        self.session.auth = None
