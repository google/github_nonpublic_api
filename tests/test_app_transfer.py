# Copyright 2026 The Authors (see AUTHORS file)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Unit tests for app_transfer.py."""

from unittest import TestCase, mock
from urllib.parse import parse_qsl

import requests

from github_nonpublic_api import api
from github_nonpublic_api import app_pages
from github_nonpublic_api import app_transfer
from github_nonpublic_api import confirm_access
from github_nonpublic_api import forms
from tests.fakes import FakeGitHub
from tests.test_app_settings_pages import (
    APP_ENTERPRISE_SETTINGS_GENERAL_HTML, APP_SETTINGS_ADVANCED_HTML, APP_TRANSFER_PAGE_HTML,
    APP_TRANSFER_PENDING_ADVANCED_HTML, APP_TRANSFER_REFUSED_HTML, APP_TRANSFER_SUGGESTIONS_HTML)
from tests.test_confirm_access import (
    CONFIRM_ACCESS_ENTERPRISE_HTML, CONFIRM_ACCESS_HTML, CONFIRM_ACCESS_POST_HTML,
    CONFIRM_ACCESS_WRONG_PASSWORD_HTML, _without_confirm_access_markers)

BASE = 'https://github.example.com'
APP = BASE + '/organizations/test-org/settings/apps/test-app'
ADVANCED = APP + '/advanced'
SUGGESTIONS = APP + '/transfer_suggestions'
TRANSFER = APP + '/transfer'
ENTERPRISE_APP = BASE + '/enterprises/test-enterprise/settings/apps/test-app'
TRANSFER_PATH = '/enterprises/test-enterprise/settings/apps/transfers/1'
TRANSFER_PAGE = BASE + TRANSFER_PATH
ACCEPT = TRANSFER_PAGE + '/accept'
SUDO = BASE + '/sessions/sudo'
PASSWORD = 'PASSWORD-NOT-IN-MESSAGES'
NOT_FOUND = dict(status=404, body='Not Found')


def _read(path):
    with open(path, encoding='utf-8') as fp:
        return fp.read()


class ReadAppOwnershipTest(TestCase):

    def setUp(self):
        self.github = FakeGitHub(self)
        self.session = requests.Session()
        self.gh = api.Api(username='test-user', password=PASSWORD, session=self.session,
                          base_url=BASE)
        self.advanced = _read(APP_SETTINGS_ADVANCED_HTML)
        self.pending = _read(APP_TRANSFER_PENDING_ADVANCED_HTML)
        self.enterprise_general = _read(APP_ENTERPRISE_SETTINGS_GENERAL_HTML)
        self.enterprise_sudo_page = _read(CONFIRM_ACCESS_ENTERPRISE_HTML)

    def _read_ownership(self, org='test-org', app='test-app', enterprise='test-enterprise'):
        return app_transfer.read_app_ownership(
            self.session, BASE, org, app, enterprise,
            timeout=5, confirm_access=self.gh._access_confirmer(timeout=5))

    def _sent(self):
        return [(r.method, r.url.split('?')[0]) for r in self.github.requests]

    def test_organization_owned(self):
        self.github.get(ADVANCED, body=self.advanced)
        ownership = self._read_ownership()
        self.assertIs(ownership.state, app_transfer.OwnershipState.ORGANIZATION)
        self.assertIsNotNone(ownership.advanced_page)
        self.assertIsNone(ownership.transfer_path)
        self.assertEqual(self._sent(), [('GET', ADVANCED)])

    def test_pending_transfer_to_enterprise(self):
        self.github.get(ADVANCED, body=self.pending)
        ownership = self._read_ownership()
        self.assertIs(ownership.state, app_transfer.OwnershipState.TRANSFER_PENDING)
        self.assertIsNotNone(ownership.advanced_page)
        self.assertEqual(ownership.transfer_path, TRANSFER_PATH)

    def test_pending_transfer_to_enterprise_mixed_case_link(self):
        mixed = TRANSFER_PATH.replace('test-enterprise', 'Test-Enterprise')
        self.github.get(ADVANCED, body=self.pending.replace(TRANSFER_PATH, mixed))
        ownership = self._read_ownership()
        self.assertIs(ownership.state, app_transfer.OwnershipState.TRANSFER_PENDING)
        self.assertEqual(ownership.transfer_path, mixed)

    def test_pending_transfer_to_other_account_raises_invalid_change(self):
        other = '/organizations/other-org/settings/apps/transfers/9'
        self.github.get(ADVANCED, body=self.pending.replace(TRANSFER_PATH, other))
        with self.assertRaisesRegex(app_pages.InvalidAppChangeError, 'another account is pending'):
            self._read_ownership()

    def test_enterprise_owned_read_only_after_organization_404(self):
        self.github.get(ADVANCED, **NOT_FOUND)
        self.github.get(ENTERPRISE_APP, body=self.enterprise_general)
        ownership = self._read_ownership()
        self.assertIs(ownership.state, app_transfer.OwnershipState.ENTERPRISE)
        self.assertIsNone(ownership.advanced_page)
        self.assertIsNone(ownership.transfer_path)
        self.assertEqual(self._sent(), [('GET', ADVANCED), ('GET', ENTERPRISE_APP)])

    def test_absent_everywhere_raises_app_not_found(self):
        self.github.get(ADVANCED, **NOT_FOUND)
        self.github.get(ENTERPRISE_APP, **NOT_FOUND)
        with self.assertRaisesRegex(app_pages.AppNotFoundError, 'both app pages answered 404') as ctx:
            self._read_ownership()
        self.assertIn(ENTERPRISE_APP, ctx.exception.summary)
        self.assertEqual(self._sent(), [('GET', ADVANCED), ('GET', ENTERPRISE_APP)])

    def test_enterprise_page_without_basic_information_form_raises_page_shape(self):
        enterprise_advanced = self.advanced.replace(
            '/organizations/test-org/', '/enterprises/test-enterprise/')
        org_general = self.enterprise_general.replace(
            '/enterprises/test-enterprise/settings/apps/test-app',
            '/organizations/test-org/settings/apps/test-app')
        two_forms = self.enterprise_general + (
            '<form method="post" action="/enterprises/test-enterprise/settings/apps/test-app">'
            '<input type="hidden" name="_method" value="put"></form>')
        for name, body in (('empty', '<title>Ok</title>'),
                           ('enterprise advanced', enterprise_advanced),
                           ('org general', org_general),
                           ('two put forms', two_forms)):
            with self.subTest(name):
                self.github.reset()
                self.github.get(ADVANCED, **NOT_FOUND)
                self.github.get(ENTERPRISE_APP, body=body)
                with self.assertRaisesRegex(forms.PageShapeError, 'Basic information form'):
                    self._read_ownership()

    def test_advanced_page_ambiguous_or_missing_transfer_markers_raise_page_shape(self):
        without_form = self.advanced.replace('/transfer"', '/other"')
        both = self.advanced + f'<a href="{TRANSFER_PATH}">Pending</a>'
        two_links = self.pending + (
            '<a href="/enterprises/test-enterprise/settings/apps/transfers/2">Second</a>')
        two_forms = self.advanced + (
            '<form method="post" action="/organizations/test-org/settings/apps/test-app/transfer">'
            '<input type="hidden" name="_method" value="put"></form>')
        for name, body in (('neither', without_form), ('both', both), ('two links', two_links),
                           ('two transfer forms', two_forms)):
            with self.subTest(name):
                self.github.reset()
                self.github.get(ADVANCED, body=body)
                with self.assertRaisesRegex(forms.PageShapeError, 'one transfer form or one link'):
                    self._read_ownership()

    def test_redirected_pages_raise_page_shape(self):
        # Organization advanced page redirected elsewhere.
        self.github.get(ADVANCED, status=302, headers={'Location': BASE + '/organizations/test-org'})
        self.github.get(BASE + '/organizations/test-org', body=self.advanced)
        with self.assertRaisesRegex(forms.PageShapeError, 'redirected to another page'):
            self._read_ownership()
        # Enterprise page redirected elsewhere or off-host.
        for target in (BASE + '/enterprises/test-enterprise',
                       'https://other.example.com/enterprises/test-enterprise/settings/apps/test-app'):
            with self.subTest(target):
                self.github.reset()
                self.github.get(ADVANCED, **NOT_FOUND)
                self.github.get(ENTERPRISE_APP, status=302, headers={'Location': target})
                self.github.get(target, body=self.enterprise_general)
                with self.assertRaisesRegex(forms.PageShapeError, 'redirected to another page'):
                    self._read_ownership()

    def test_canonical_case_redirect_is_accepted(self):
        mixed = BASE + '/organizations/Test-Org/settings/apps/Test-App/advanced'
        self.github.get(mixed, status=301, headers={'Location': ADVANCED})
        self.github.get(ADVANCED, body=self.advanced)
        ownership = self._read_ownership(org='Test-Org', app='Test-App')
        self.assertIs(ownership.state, app_transfer.OwnershipState.ORGANIZATION)

    def test_confirm_access_in_place_of_enterprise_app_page(self):
        self.github.get(ADVANCED, **NOT_FOUND)
        self.github.get(ENTERPRISE_APP, body=self.enterprise_sudo_page)
        self.github.get(ENTERPRISE_APP, body=self.enterprise_general)
        self.github.post(SUDO, status=302, headers={'Location': ENTERPRISE_APP})
        ownership = self._read_ownership()
        self.assertIs(ownership.state, app_transfer.OwnershipState.ENTERPRISE)
        self.assertEqual(self._sent(), [
            ('GET', ADVANCED), ('GET', ENTERPRISE_APP), ('POST', SUDO), ('GET', ENTERPRISE_APP)])

    def test_malformed_arguments_raise_value_error_before_any_request(self):
        for kwargs in (dict(org='a/b'), dict(app='..'), dict(enterprise='ent?x=1')):
            with self.subTest(kwargs):
                with self.assertRaises(ValueError):
                    self._read_ownership(**kwargs)
        self.assertEqual(self.github.requests, [])


class ResolveTransferTargetTest(TestCase):

    def setUp(self):
        self.github = FakeGitHub(self)
        self.session = requests.Session()
        self.gh = api.Api(username='test-user', password=PASSWORD, session=self.session,
                          base_url=BASE)
        self.advanced = _read(APP_SETTINGS_ADVANCED_HTML)
        self.suggestions = _read(APP_TRANSFER_SUGGESTIONS_HTML)

    def _page_and_form(self, html=None):
        self.github.get(ADVANCED, body=self.advanced if html is None else html)
        page = self.session.get(ADVANCED, timeout=5)
        doc = forms.parse_page(page.text)
        form = app_pages.forms_with_action(
            doc, page.url, '/organizations/test-org/settings/apps/test-app/transfer', 'put')[0]
        return page, form

    def _resolve(self, enterprise='test-enterprise', html=None):
        page, form = self._page_and_form(html)
        return app_transfer.resolve_transfer_target(
            self.session, BASE, 'test-org', 'test-app', enterprise, page, form,
            timeout=5, confirm_access=self.gh._access_confirmer(timeout=5))

    def test_resolves_enterprise_badge_value_and_sends_autocomplete_headers(self):
        self.github.get(SUGGESTIONS, body=self.suggestions)
        self.assertEqual(self._resolve(), 'Business/0')
        req = self.github.requests[1]
        self.assertEqual(req.url, SUGGESTIONS + '?q=test-enterprise')
        self.assertEqual(req.headers['Accept'], 'text/fragment+html')
        self.assertEqual(req.headers['X-Requested-With'], 'XMLHttpRequest')

    def test_mixed_case_enterprise_name_matches_without_unicode_folding(self):
        self.github.get(SUGGESTIONS, body=self.suggestions)
        self.assertEqual(self._resolve(enterprise='Test-Enterprise'), 'Business/0')
        self.github.reset()
        self.github.get(SUGGESTIONS, body=self.suggestions.replace('test-enterprise', '\u212aube'))
        with self.assertRaises(app_pages.InvalidAppChangeError):
            self._resolve(enterprise='kube')

    def test_enterprise_not_suggested_or_other_enterprise_raises_invalid_change(self):
        for name, body in (
            ('empty', ''),
            ('other enterprise', self.suggestions.replace('test-enterprise', 'other-enterprise')),
            ('organization badge', self.suggestions.replace('Business/0', 'Organization/0')),
            ('trailing junk', self.suggestions.replace('Business/0', 'Business/0/extra')),
            ('two badge values', self.suggestions.replace(
                'data-transfer-to="Business/0"',
                'data-transfer-to="Business/0"><span data-transfer-to="Business/7"></span>')),
            ('two options', self.suggestions.replace(
                'role="option"', 'role="option"><span role="option"></span>')),
        ):
            with self.subTest(name):
                self.github.reset()
                self.github.get(SUGGESTIONS, body=body)
                with self.assertRaisesRegex(
                        app_pages.InvalidAppChangeError, "doesn't offer enterprise"):
                    self._resolve()

    def test_two_matching_suggestions_raise_page_shape(self):
        self.github.get(SUGGESTIONS, body=self.suggestions + self.suggestions)
        with self.assertRaisesRegex(forms.PageShapeError, '2 enterprise transfer targets'):
            self._resolve()

    def test_suggestions_404_raises_page_shape(self):
        self.github.get(SUGGESTIONS, **NOT_FOUND)
        with self.assertRaisesRegex(forms.PageShapeError, 'answered 404'):
            self._resolve()

    def test_suggestions_redirected_elsewhere_raise_page_shape(self):
        other = BASE + '/organizations/test-org'
        self.github.get(SUGGESTIONS, status=302, headers={'Location': other})
        self.github.get(other, body=self.suggestions)
        with self.assertRaisesRegex(forms.PageShapeError, 'redirected to another page'):
            self._resolve()

    def test_missing_or_off_origin_suggestions_source_raises_page_shape(self):
        src = 'src="/organizations/test-org/settings/apps/test-app/transfer_suggestions"'
        for name, html, pattern in (
            ('missing auto-complete', self.advanced.replace('auto-complete', 'div'),
             'Expected one <auto-complete>'),
            ('empty src', self.advanced.replace(src, 'src=""'), 'Expected one <auto-complete>'),
            ('whitespace src', self.advanced.replace(src, 'src="   "'),
             'Expected one <auto-complete>'),
            ('off-host src', self.advanced.replace(src, 'src="https://other.example.com/s"'),
             'another origin'),
            ('http src', self.advanced.replace(src, 'src="http://github.example.com/s"'),
             'another origin'),
        ):
            with self.subTest(name):
                self.github.reset()
                with self.assertRaisesRegex(forms.PageShapeError, pattern):
                    self._resolve(html=html)
                # Only the initial advanced-page GET in _page_and_form; no suggestions request.
                self.assertEqual(len(self.github.requests), 1)


class TransferAppToEnterpriseTest(TestCase):

    def setUp(self):
        self.github = FakeGitHub(self)
        self.session = requests.Session()
        self.gh = api.Api(username='test-user', password=PASSWORD, session=self.session,
                          base_url=BASE)
        self.advanced = _read(APP_SETTINGS_ADVANCED_HTML)
        self.pending = _read(APP_TRANSFER_PENDING_ADVANCED_HTML)
        self.transfer_page = _read(APP_TRANSFER_PAGE_HTML)
        self.refused = _read(APP_TRANSFER_REFUSED_HTML)
        self.suggestions = _read(APP_TRANSFER_SUGGESTIONS_HTML)
        self.enterprise_general = _read(APP_ENTERPRISE_SETTINGS_GENERAL_HTML)
        self.sudo_page = _read(CONFIRM_ACCESS_HTML)
        # GitHub's confirm access page in place of the enterprise app page,
        # whose forms carry the enterprise's slug instead of organization_id.
        self.enterprise_sudo_page = _read(CONFIRM_ACCESS_ENTERPRISE_HTML)
        # GitHub's confirm access page in place of the transfer POST, whose
        # forms post back to TRANSFER with its fields, and the same page in
        # place of the accept POST, posting back to ACCEPT.
        self.transfer_post_sudo_page = _read(CONFIRM_ACCESS_POST_HTML)
        self.accept_post_sudo_page = self.transfer_post_sudo_page.replace(
            'action="/organizations/test-org/settings/apps/test-app/transfer"',
            'action="/enterprises/test-enterprise/settings/apps/transfers/1/accept"')

    # GitHub's answers.

    def _organization_owned(self, advanced=None):
        self.github.get(ADVANCED, body=self.advanced if advanced is None else advanced)

    def _suggestions(self, body=None):
        self.github.get(SUGGESTIONS, body=self.suggestions if body is None else body)

    def _transfer_redirects_to_transfer_page(self):
        self.github.post(TRANSFER, status=302, headers={'Location': TRANSFER_PAGE})

    def _transfer_page(self, body=None, **kwargs):
        self.github.get(TRANSFER_PAGE, body=self.transfer_page if body is None else body, **kwargs)

    def _accept_redirects_to_enterprise_app(self):
        self.github.post(ACCEPT, status=302, headers={'Location': ENTERPRISE_APP})

    def _enterprise_app_page(self, body=None, **kwargs):
        self.github.get(
            ENTERPRISE_APP, body=self.enterprise_general if body is None else body, **kwargs)

    def _enterprise_owned_from_now_on(self):
        self.github.get(ADVANCED, **NOT_FOUND)
        self._enterprise_app_page()

    def _add_full_flow(self):
        self._organization_owned()
        self._suggestions()
        self._transfer_redirects_to_transfer_page()
        self._transfer_page()
        self._accept_redirects_to_enterprise_app()
        self._enterprise_owned_from_now_on()

    # Helpers.

    def _transfer(self, gh=None, **kwargs):
        return (gh or self.gh).transfer_app_to_enterprise(
            kwargs.pop('org_name', 'test-org'), kwargs.pop('app_slug', 'test-app'),
            kwargs.pop('enterprise_slug', 'test-enterprise'), **kwargs)

    def _sent(self):
        return [(r.method, r.url.split('?')[0]) for r in self.github.requests]

    def _posts(self):
        return [url for method, url in self._sent() if method == 'POST']

    def _assert_no_post(self):
        self.assertEqual(self._posts(), [])

    # Tests.

    def test_transfer_then_accept_returns_true(self):
        self._add_full_flow()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._sent(), [
            ('GET', ADVANCED),
            ('GET', SUGGESTIONS),
            ('POST', TRANSFER),
            ('GET', TRANSFER_PAGE),
            ('POST', ACCEPT),
            # The accept's redirect isn't followed; the ownership read decides.
            ('GET', ADVANCED),
            ('GET', ENTERPRISE_APP),
        ])
        suggestions = self.github.requests[1]
        self.assertEqual(parse_qsl(suggestions.url.split('?')[1]), [('q', 'test-enterprise')])
        self.assertEqual(suggestions.headers['Accept'], 'text/fragment+html')
        self.assertEqual(suggestions.headers['X-Requested-With'], 'XMLHttpRequest')
        self.assertEqual(parse_qsl(self.github.requests[4].body),
                         [('_method', 'put'), ('authenticity_token', 'FIXTURE_TOKEN')])

    def test_transfer_submits_badge_value_as_transfer_to(self):
        self._add_full_flow()
        self._transfer()
        body = self.github.requests[2].body
        self.assertEqual(parse_qsl(body), [
            ('_method', 'put'), ('authenticity_token', 'FIXTURE_TOKEN'),
            ('transfer_to', 'Business/0')])
        self.assertNotIn('test-enterprise', body)

    def test_timeout_is_passed_to_every_request(self):
        self._add_full_flow()
        self._transfer(timeout=11)
        self.assertEqual(set(self.github.timeouts), {11})

    def test_already_enterprise_owned_returns_false_without_post(self):
        self._enterprise_owned_from_now_on()
        self.assertIs(self._transfer(), False)
        self.assertEqual(self._sent(), [('GET', ADVANCED), ('GET', ENTERPRISE_APP)])

    def test_absent_everywhere_raises_app_not_found(self):
        self.github.get(ADVANCED, **NOT_FOUND)
        self.github.get(ENTERPRISE_APP, **NOT_FOUND)
        with self.assertRaises(api.AppNotFoundError) as ctx:
            self._transfer()
        self.assertIsInstance(ctx.exception, LookupError)
        self.assertIsInstance(ctx.exception, forms.FormError)
        self.assertIn('test-app', str(ctx.exception))
        self.assertEqual(ctx.exception.summary, 'HTTP 404 for GET ' + ENTERPRISE_APP)
        self._assert_no_post()

    def test_enterprise_page_read_only_after_organization_404(self):
        self._add_full_flow()
        self._transfer()
        sent = self._sent()
        # Read once, by the final ownership read, after the organization's 404.
        self.assertEqual(sent.count(('GET', ENTERPRISE_APP)), 1)
        self.assertEqual(sent[sent.index(('GET', ENTERPRISE_APP)) - 1], ('GET', ADVANCED))

    def _not_the_enterprise_general_page(self):
        """Pages answering 200 at the enterprise's app path that are not its
        general page with exactly one Basic information form."""
        general = self.enterprise_general
        start = general.index('<form data-turbo="false" class="edit_integration"')
        end = general.index('</form>', start) + len('</form>')
        return {
            'ok': 'ok',
            # Has a DELETE to the enterprise app path and a PUT to /transfer.
            'enterprise advanced page': self.advanced.replace(
                '/organizations/test-org/', '/enterprises/test-enterprise/'),
            # Its PUT goes to the organization's path.
            'organization general page': general.replace(
                '/enterprises/test-enterprise/settings/apps/test-app',
                '/organizations/test-org/settings/apps/test-app'),
            'two Basic information forms': general[:end] + general[start:end] + general[end:],
        }

    def test_enterprise_page_without_basic_information_form_raises_page_shape_before_post(self):
        for name, body in self._not_the_enterprise_general_page().items():
            with self.subTest(name):
                self.github.reset()
                self.github.get(ADVANCED, **NOT_FOUND)
                self._enterprise_app_page(body)
                with self.assertRaisesRegex(
                        forms.PageShapeError,
                        "enterprise's app page of app \\[test-app\\] to have one Basic information "
                        'form \\(a PUT to /enterprises/test-enterprise/settings/apps/test-app\\), '
                        'found [02]') as ctx:
                    self._transfer()
                self.assertNotIsInstance(ctx.exception, forms.OutcomeUnknownError)
                self.assertTrue(ctx.exception.summary.startswith(
                    'HTTP 200 at ' + ENTERPRISE_APP + ' (no redirect)'), ctx.exception.summary)
                self.assertTrue(ctx.exception.body_excerpt)
                self.assertNotIn('FIXTURE_TOKEN', str(ctx.exception) + ctx.exception.body_excerpt)
                self.assertEqual(self._sent(), [('GET', ADVANCED), ('GET', ENTERPRISE_APP)])

    def test_enterprise_page_without_basic_information_form_after_accept_raises_outcome_unknown(
            self):
        for name, body in self._not_the_enterprise_general_page().items():
            with self.subTest(name):
                self.github.reset()
                self._organization_owned()
                self._suggestions()
                self._transfer_redirects_to_transfer_page()
                self._transfer_page()
                self._accept_redirects_to_enterprise_app()
                self.github.get(ADVANCED, **NOT_FOUND)
                self._enterprise_app_page(body)
                with self.assertRaisesRegex(forms.OutcomeUnknownError,
                                            'unknown: .*one Basic information form') as ctx:
                    self._transfer()
                self.assertIsInstance(ctx.exception.__cause__, forms.PageShapeError)
                self.assertEqual(self._posts(), [TRANSFER, ACCEPT])

    def test_enterprise_page_without_basic_information_form_after_restart_raises_outcome_unknown(
            self):
        # The transfer POST was answered with the confirm access page, so the
        # ownership read that starts again decides its outcome.
        for name, body in self._not_the_enterprise_general_page().items():
            with self.subTest(name):
                self.github.reset()
                self.github.get(ADVANCED, body=self.advanced)
                self.github.get(ADVANCED, **NOT_FOUND)
                self._suggestions()
                self.github.post(TRANSFER, status=302, headers={'Location': SUDO})
                self.github.get(SUDO, body=self.sudo_page)
                self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
                self._enterprise_app_page(body)
                with self.assertRaisesRegex(forms.OutcomeUnknownError,
                                            'unknown: .*one Basic information form') as ctx:
                    self._transfer()
                self.assertIsInstance(ctx.exception.__cause__, forms.PageShapeError)
                self.assertEqual(self._posts(), [TRANSFER, SUDO])

    def test_advanced_page_without_transfer_form_or_link_raises_page_shape_before_post(self):
        page = self.advanced.replace('/settings/apps/test-app/transfer"', '/settings/apps/test-app/x"')
        self._organization_owned(page)
        with self.assertRaisesRegex(forms.PageShapeError, 'found 0 transfer forms') as ctx:
            self._transfer()
        self.assertTrue(ctx.exception.body_excerpt)
        self._assert_no_post()

    def test_advanced_page_with_transfer_form_and_link_raises_page_shape_before_post(self):
        page = self.advanced.replace(
            '</main>', '<a href="/enterprises/test-enterprise/settings/apps/transfers/1">x</a></main>')
        self._organization_owned(page)
        with self.assertRaisesRegex(forms.PageShapeError, 'found 1 transfer forms'):
            self._transfer()
        self._assert_no_post()

    def test_advanced_page_with_two_transfer_links_raises_page_shape_before_post(self):
        page = self.pending.replace(
            '</main>', '<a href="/enterprises/test-enterprise/settings/apps/transfers/2">x</a></main>')
        self._organization_owned(page)
        with self.assertRaisesRegex(forms.PageShapeError, 'transfers/2'):
            self._transfer()
        self._assert_no_post()

    def test_public_app_raises_invalid_change_before_post(self):
        page = self.advanced.replace('/settings/apps/test-app/public"', '/settings/apps/test-app/private"')
        self._organization_owned(page)
        with self.assertRaisesRegex(api.InvalidAppChangeError, 'is public') as ctx:
            self._transfer()
        self.assertIsInstance(ctx.exception, ValueError)
        self._assert_no_post()
        self.assertEqual(self._sent(), [('GET', ADVANCED)])

    def test_two_transfer_forms_raise_page_shape_before_post(self):
        start = self.advanced.index('<form class="d-flex flex-column flex-auto js-transfer-form"')
        end = self.advanced.index('</form>', start) + len('</form>')
        page = self.advanced.replace('</main>', self.advanced[start:end] + '</main>')
        self._organization_owned(page)
        with self.assertRaisesRegex(forms.PageShapeError, 'one transfer form'):
            self._transfer()
        self._assert_no_post()

    def test_enterprise_not_suggested_raises_invalid_change_before_post(self):
        self._organization_owned()
        self._suggestions(body='')
        with self.assertRaisesRegex(api.InvalidAppChangeError, "doesn't offer enterprise"):
            self._transfer()
        self._assert_no_post()

    def test_other_enterprise_suggested_raises_invalid_change_before_post(self):
        self._organization_owned()
        self._suggestions(body=self.suggestions.replace('test-enterprise', 'other-enterprise'))
        with self.assertRaisesRegex(api.InvalidAppChangeError, "doesn't offer enterprise"):
            self._transfer()
        self.assertEqual(self._sent(), [('GET', ADVANCED), ('GET', SUGGESTIONS)])

    def test_two_matching_suggestions_raise_page_shape_before_post(self):
        self._organization_owned()
        self._suggestions(body=self.suggestions + self.suggestions.split('-->', 1)[1].replace(
            'Business/0', 'Business/7'))
        with self.assertRaisesRegex(forms.PageShapeError, 'offers 2 enterprise transfer targets'):
            self._transfer()
        self._assert_no_post()

    def test_suggestion_without_business_badge_is_ignored(self):
        # An organization named like the enterprise comes first; only the
        # enterprise's Business/<id> entry is chosen.
        organization = self.suggestions.split('-->', 1)[1].replace(
            'Business/0', 'Organization/5').replace('Enterprise', 'Organization')
        self._organization_owned()
        self._suggestions(body=organization + self.suggestions)
        self._transfer_redirects_to_transfer_page()
        self._transfer_page()
        self._accept_redirects_to_enterprise_app()
        self._enterprise_owned_from_now_on()
        self.assertIs(self._transfer(), True)
        self.assertIn(('transfer_to', 'Business/0'), parse_qsl(self.github.requests[2].body))
        # Alone, the organization entry isn't a target.
        self.github.reset()
        self._organization_owned()
        self._suggestions(body=organization)
        with self.assertRaises(api.InvalidAppChangeError):
            self._transfer()
        self._assert_no_post()

    def test_suggestion_with_two_badge_values_is_ignored(self):
        self._organization_owned()
        self._suggestions(body=self.suggestions.replace(
            '<span data-transfer-to="Business/0"',
            '<span data-transfer-to="Business/7"></span><span data-transfer-to="Business/0"'))
        with self.assertRaises(api.InvalidAppChangeError):
            self._transfer()
        self._assert_no_post()

    def test_suggestion_must_be_exactly_a_business_value(self):
        self._organization_owned()
        self._suggestions(body=self.suggestions.replace(
            'data-transfer-to="Business/0"', 'data-transfer-to="Business/0/Organization/0"'))
        with self.assertRaises(api.InvalidAppChangeError):
            self._transfer()
        self._assert_no_post()

    def test_suggestion_with_two_options_is_ignored(self):
        option = ('<div label="test-enterprise" role="option" '
                  'data-autocomplete-value="test-enterprise"')
        self._organization_owned()
        self._suggestions(body=self.suggestions.replace(
            option, '<div role="option" data-autocomplete-value="test-enterprise"></div>' + option, 1))
        with self.assertRaises(api.InvalidAppChangeError):
            self._transfer()
        self._assert_no_post()

    def test_suggestion_name_is_compared_without_unicode_case_folding(self):
        # "\u212a" (the Kelvin sign) lowers to "k" with str.lower().
        self._organization_owned()
        self._suggestions(body=self.suggestions.replace(
            'data-autocomplete-value="test-enterprise"', 'data-autocomplete-value="test-\u212aprise"'))
        with self.assertRaises(api.InvalidAppChangeError):
            self._transfer(enterprise_slug='test-kprise')
        self._assert_no_post()

    def test_suggestions_404_raises_page_shape_before_post(self):
        self._organization_owned()
        self.github.get(SUGGESTIONS, **NOT_FOUND)
        with self.assertRaisesRegex(forms.PageShapeError, 'suggestions .* answered 404') as ctx:
            self._transfer()
        self.assertEqual(ctx.exception.summary, 'HTTP 404 for GET ' + SUGGESTIONS)
        self._assert_no_post()

    def test_suggestions_redirected_elsewhere_raise_page_shape_before_post(self):
        # Only the suggestions page itself may choose transfer_to, not
        # whatever page a redirect leads to, on this host or another.
        for target in ('https://other.example.com/organizations/test-org/settings/apps/test-app/'
                       'transfer_suggestions',
                       APP + '/advanced',
                       BASE + '/organizations/test-org/settings/apps/other-app/transfer_suggestions'):
            with self.subTest(target):
                self.github.reset()
                self._organization_owned()
                self.github.get(SUGGESTIONS, status=302, headers={'Location': target})
                self.github.get(target, body=self.suggestions.replace('Business/0', 'Business/9'))
                with self.assertRaisesRegex(forms.PageShapeError,
                                            'transfer_suggestions was redirected to another page'):
                    self._transfer()
                self.assertEqual(self._sent(), [('GET', ADVANCED), ('GET', SUGGESTIONS),
                                                ('GET', target)])

    def test_transfer_form_without_suggestions_source_raises_page_shape_before_post(self):
        src = ' src="/organizations/test-org/settings/apps/test-app/transfer_suggestions"'
        pages = (
            (self.advanced.replace('<auto-complete ', '<div ').replace('</auto-complete>', '</div>'),
             'found 0 <auto-complete> elements'),
            (self.advanced.replace(src, ''), 'found 1 <auto-complete> elements, 0 with a src'),
            (self.advanced.replace(src, src.replace('"/', '"https://other.example.com/')),
             'suggestions .* are on another origin'),
        )
        for page, message in pages:
            with self.subTest(message):
                self.github.reset()
                self._organization_owned(page)
                with self.assertRaisesRegex(forms.PageShapeError, message):
                    self._transfer()
                self.assertEqual(self._sent(), [('GET', ADVANCED)])

    def test_pending_on_entry_accepts_via_advanced_page_link_without_transfer_post(self):
        self.github.get(ADVANCED, body=self.pending)
        self._transfer_page()
        self._accept_redirects_to_enterprise_app()
        self.github.get(ADVANCED, **NOT_FOUND)
        self._enterprise_app_page()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._sent(), [
            ('GET', ADVANCED), ('GET', TRANSFER_PAGE), ('POST', ACCEPT),
            ('GET', ADVANCED), ('GET', ENTERPRISE_APP)])

    def test_pending_to_other_account_raises_invalid_change_before_post(self):
        for path in ('/enterprises/other-enterprise/settings/apps/transfers/1',
                     '/organizations/other-org/settings/apps/transfers/1'):
            with self.subTest(path):
                self.github.reset()
                self.github.get(ADVANCED, body=self.pending.replace(
                    '/enterprises/test-enterprise/settings/apps/transfers/1', path))
                with self.assertRaisesRegex(api.InvalidAppChangeError, 'another account'):
                    self._transfer()
                self.assertEqual(self._sent(), [('GET', ADVANCED)])

    def test_lost_transfer_answer_then_rerun_accepts_without_second_transfer_post(self):
        self._organization_owned()
        self._suggestions()
        self.github.post(TRANSFER, body=requests.ReadTimeout('read timed out'))
        with self.assertRaises(forms.OutcomeUnknownError):
            self._transfer()
        self.assertEqual(self._posts(), [TRANSFER])
        # GitHub created the transfer before the answer was lost.
        self.github.reset()
        self.github.get(ADVANCED, body=self.pending)
        self._transfer_page()
        self._accept_redirects_to_enterprise_app()
        self.github.get(ADVANCED, **NOT_FOUND)
        self._enterprise_app_page()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._posts(), [ACCEPT])

    def test_refused_transfer_raises_form_rejected_with_flash_text(self):
        self._organization_owned()
        self._suggestions()
        self.github.post(TRANSFER, status=302, headers={'Location': APP})
        self.github.get(APP, body=self.refused)
        with self.assertRaises(forms.FormRejectedError) as ctx:
            self._transfer()
        self.assertEqual(ctx.exception.errors, ['This GitHub App cannot be transferred.'])
        self.assertIn('This GitHub App cannot be transferred.', str(ctx.exception))
        self.assertNotIn('There was a problem', str(ctx.exception))
        self.assertEqual(self._sent(), [
            ('GET', ADVANCED), ('GET', SUGGESTIONS), ('POST', TRANSFER),
            ('GET', APP), ('GET', ADVANCED)])

    def test_redirect_elsewhere_then_pending_accepts_via_link(self):
        self.github.get(ADVANCED, body=self.advanced)
        self.github.get(ADVANCED, body=self.pending)
        self.github.get(ADVANCED, **NOT_FOUND)
        self._suggestions()
        self.github.post(TRANSFER, status=302, headers={'Location': APP})
        self.github.get(APP, body='<title>Test App</title>')
        self._transfer_page()
        self._accept_redirects_to_enterprise_app()
        self._enterprise_app_page()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._sent(), [
            ('GET', ADVANCED), ('GET', SUGGESTIONS), ('POST', TRANSFER), ('GET', APP),
            ('GET', ADVANCED), ('GET', TRANSFER_PAGE), ('POST', ACCEPT),
            ('GET', ADVANCED), ('GET', ENTERPRISE_APP)])

    def test_redirect_elsewhere_then_enterprise_owned_returns_true(self):
        self.github.get(ADVANCED, body=self.advanced)
        self.github.get(ADVANCED, **NOT_FOUND)
        self._suggestions()
        self.github.post(TRANSFER, status=302, headers={'Location': APP})
        self.github.get(APP, **NOT_FOUND)
        self._enterprise_app_page()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._posts(), [TRANSFER])

    def test_redirect_elsewhere_without_flash_and_unchanged_raises_verification_error(self):
        self._organization_owned()
        self._suggestions()
        self.github.post(TRANSFER, status=302, headers={'Location': APP})
        # Permanent notices outside the flash container don't count.
        self.github.get(APP, body=self.refused.replace(
            'This GitHub App cannot be transferred.', '').replace('flash-error  ', 'flash-notice'))
        with self.assertRaisesRegex(forms.VerificationError, 'ownership organization'):
            self._transfer()
        self.assertEqual(self._posts(), [TRANSFER])

    def test_redirect_to_other_host_not_followed(self):
        self._organization_owned()
        self._suggestions()
        self.github.post(TRANSFER, status=302,
                         headers={'Location': 'https://other.example.com/settings'})
        with self.assertRaisesRegex(forms.VerificationError, 'ownership organization'):
            self._transfer()
        self.assertNotIn('other.example.com', ' '.join(r.url for r in self.github.requests))
        self.assertEqual(self._posts(), [TRANSFER])

    def test_redirect_to_another_accounts_transfer_page_is_never_completed(self):
        # Another enterprise's transfer page, or that of an organization named
        # like the enterprise, is only opened once for its flash message, as
        # any other redirect target; its accept form is never submitted.
        ours = '/enterprises/test-enterprise/settings/apps/transfers/1'
        for path in ('/enterprises/other-enterprise/settings/apps/transfers/1',
                     '/organizations/test-enterprise/settings/apps/transfers/1'):
            with self.subTest(path):
                self.github.reset()
                self.github.get(ADVANCED, body=self.advanced)
                self.github.get(ADVANCED, body=self.pending.replace(ours, path))
                self._suggestions()
                self.github.post(TRANSFER, status=302, headers={'Location': BASE + path})
                self.github.get(BASE + path, body=self.transfer_page.replace(ours, path))
                with self.assertRaisesRegex(api.InvalidAppChangeError,
                                            'may have taken effect.*another account') as ctx:
                    self._transfer()
                self.assertNotIn('unchanged', str(ctx.exception))
                self.assertEqual(self._sent(), [
                    ('GET', ADVANCED), ('GET', SUGGESTIONS), ('POST', TRANSFER),
                    ('GET', BASE + path), ('GET', ADVANCED)])

    def test_redirect_to_sign_in_on_another_origin_lets_the_ownership_read_decide(self):
        for login in ('https://other.example.com/login', 'http://github.example.com/login'):
            with self.subTest(login):
                self.github.reset()
                self._organization_owned()
                self._suggestions()
                self.github.post(TRANSFER, status=302, headers={'Location': login})
                with self.assertRaisesRegex(forms.VerificationError, 'ownership organization'):
                    self._transfer()
                self.assertEqual(self._sent(), [
                    ('GET', ADVANCED), ('GET', SUGGESTIONS), ('POST', TRANSFER), ('GET', ADVANCED)])

    def test_redirect_over_http_is_not_followed(self):
        # Not to the transfer page, nor to read a flash message.
        for path in ('/enterprises/test-enterprise/settings/apps/transfers/1',
                     '/organizations/test-org/settings/apps/test-app'):
            with self.subTest(path):
                self.github.reset()
                self._organization_owned()
                self._suggestions()
                self.github.post(TRANSFER, status=302, headers={'Location': 'http://github.example.com' + path})
                with self.assertRaisesRegex(forms.VerificationError, 'ownership organization'):
                    self._transfer()
                self.assertNotIn('http:', ' '.join(r.url for r in self.github.requests))

    def test_flash_message_only_from_the_redirect_target_itself(self):
        # A page that the redirect's target redirects to, on another host,
        # doesn't supply the refusal's errors.
        elsewhere = 'https://other.example.com/x'
        for target in (elsewhere, APP.replace('https:', 'http:')):
            with self.subTest(target):
                self.github.reset()
                self._organization_owned()
                self._suggestions()
                self.github.post(TRANSFER, status=302, headers={'Location': APP})
                self.github.get(APP, status=302, headers={'Location': target})
                self.github.get(target, body=self.refused.replace(
                    'This GitHub App cannot be transferred.', 'Injected'))
                with self.assertRaisesRegex(forms.OutcomeUnknownError, 'redirected to another page'):
                    self._transfer()
                self.assertEqual(self._posts(), [TRANSFER])

    def test_http_forms_and_redirects_are_never_used(self):
        http_base = 'http://github.example.com'
        # The transfer form posting over http isn't the transfer form.
        self._organization_owned(self.advanced.replace(
            'action="/organizations/test-org/settings/apps/test-app/transfer"',
            f'action="{http_base}/organizations/test-org/settings/apps/test-app/transfer"'))
        with self.assertRaises(forms.PageShapeError):
            self._transfer()
        self._assert_no_post()
        # The transfer page redirected to http after the transfer POST.
        self.github.reset()
        self._organization_owned()
        self._suggestions()
        self._transfer_redirects_to_transfer_page()
        self._transfer_page(status=302, headers={'Location': TRANSFER_PAGE.replace('https:', 'http:')})
        self.github.get(TRANSFER_PAGE.replace('https:', 'http:'), body=self.transfer_page)
        with self.assertRaisesRegex(forms.OutcomeUnknownError, 'redirected to another page'):
            self._transfer()
        self.assertEqual(self._posts(), [TRANSFER])
        # The accept form posting over http isn't the accept form.
        self.github.reset()
        self.github.get(ADVANCED, body=self.pending)
        self._transfer_page(body=self.transfer_page.replace(
            'action="/enterprises/test-enterprise/settings/apps/transfers/1/accept"',
            f'action="{http_base}/enterprises/test-enterprise/settings/apps/transfers/1/accept"'))
        with self.assertRaisesRegex(forms.PageShapeError, 'found 0'):
            self._transfer()
        self._assert_no_post()

    def test_sign_in_after_a_post_raises_outcome_unknown(self):
        # Opening the transfer page that the transfer POST redirected to.
        self._organization_owned()
        self._suggestions()
        self._transfer_redirects_to_transfer_page()
        self._transfer_page(status=302, headers={'Location': BASE + '/login'})
        self.github.get(BASE + '/login', body='<title>Sign in</title>')
        with self.assertRaisesRegex(forms.OutcomeUnknownError,
                                    'POST of this call may have taken effect, but opening the '
                                    'transfer page .* failed, so whether it took effect is '
                                    'unknown') as ctx:
            self._transfer()
        self.assertIs(type(ctx.exception.__cause__), api.LoginChallengeError)
        self.assertEqual(self._posts(), [TRANSFER])
        # Reading the suggestions after a restart.
        self.github.reset()
        self._organization_owned()
        self.github.get(SUGGESTIONS, body=self.suggestions)
        self.github.get(SUGGESTIONS, status=302, headers={'Location': BASE + '/login'})
        self.github.get(BASE + '/login', body='<title>Sign in</title>')
        self.github.post(TRANSFER, status=302, headers={'Location': SUDO})
        self.github.get(SUDO, body=self.sudo_page)
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        with self.assertRaisesRegex(forms.OutcomeUnknownError,
                                    'POST of this call may have taken effect, but reading the '
                                    'transfer suggestions failed') as ctx:
            self._transfer()
        self.assertIs(type(ctx.exception.__cause__), api.LoginChallengeError)
        self.assertEqual(self._posts(), [TRANSFER, SUDO])
        # GitHub answered the transfer POST with a confirm access page that
        # can't be answered.
        self.github.reset()
        self._organization_owned()
        self._suggestions()
        self.github.post(TRANSFER, status=302, headers={'Location': SUDO})
        self.github.get(SUDO, body='<title>Confirm access</title><p>Use your passkey.</p>')
        with self.assertRaisesRegex(forms.OutcomeUnknownError,
                                    "confirm access page, and access couldn't be confirmed, so "
                                    'whether the POST took effect is unknown') as ctx:
            self._transfer()
        self.assertIs(type(ctx.exception.__cause__), api.LoginChallengeError)
        self.assertEqual(self._posts(), [TRANSFER])

    def test_confirmation_answered_307_after_the_transfer_post_is_outcome_unknown(self):
        self._organization_owned()
        self._suggestions()
        self.github.post(TRANSFER, status=302, headers={'Location': SUDO})
        self.github.get(SUDO, body=self.sudo_page)
        self.github.post(SUDO, status=307, headers={'Location': TRANSFER})
        with self.assertRaisesRegex(forms.OutcomeUnknownError, 'sent again') as ctx:
            self._transfer()
        self.assertIs(type(ctx.exception.__cause__), api.LoginChallengeError)
        self.assertEqual(self._posts(), [TRANSFER, SUDO])

    def test_redirect_without_location_lets_the_ownership_read_decide(self):
        for name, headers in (('missing', {}), ('empty', {'Location': ''}),
                              ('whitespace', {'Location': '   '})):
            with self.subTest(name):
                self.github.reset()
                self._organization_owned()
                self._suggestions()
                self.github.post(TRANSFER, status=302, headers=headers)
                with self.assertRaisesRegex(forms.VerificationError, 'ownership organization'):
                    self._transfer()
                self.assertEqual(self._sent(), [
                    ('GET', ADVANCED), ('GET', SUGGESTIONS), ('POST', TRANSFER),
                    ('GET', ADVANCED)])

    def test_transfer_redirected_to_sign_in_raises_outcome_unknown_without_reading(self):
        self._organization_owned()
        self._suggestions()
        self.github.post(TRANSFER, status=302, headers={'Location': BASE + '/login?return_to=x'})
        with self.assertRaisesRegex(forms.OutcomeUnknownError,
                                    'sign-in page.*whether the POST took effect is unknown') as ctx:
            self._transfer()
        self.assertIs(type(ctx.exception.__cause__), api.LoginChallengeError)
        self.assertEqual(self._sent(), [('GET', ADVANCED), ('GET', SUGGESTIONS), ('POST', TRANSFER)])

    def test_transfer_answered_200_with_refusal_in_place_raises_form_rejected(self):
        # The advanced page shows no errors, so every visible error on the
        # answer is new.
        self._organization_owned()
        self._suggestions()
        self.github.post(TRANSFER, body=self.refused)
        with self.assertRaises(forms.FormRejectedError) as ctx:
            self._transfer()
        self.assertEqual(ctx.exception.errors,
                         ['This GitHub App cannot be transferred.', 'There was a problem...'])
        self.assertEqual(self._sent(), [
            ('GET', ADVANCED), ('GET', SUGGESTIONS), ('POST', TRANSFER), ('GET', ADVANCED)])

    def test_transfer_answered_200_without_errors_and_unchanged_raises_verification_error(self):
        self._organization_owned()
        self._suggestions()
        self.github.post(TRANSFER, body='<title>Test App</title>')
        with self.assertRaisesRegex(forms.VerificationError, 'ownership organization'):
            self._transfer()
        self.assertEqual(self._posts(), [TRANSFER])

    def test_transfer_answered_200_counts_only_errors_new_since_the_advanced_page(self):
        notice = '<div class="flash flash-error">There was a problem...</div>'
        self._organization_owned(self.advanced.replace('</main>', notice + '</main>'))
        self._suggestions()
        self.github.post(TRANSFER, body=notice)
        with self.assertRaisesRegex(forms.VerificationError, 'ownership organization'):
            self._transfer()
        self.github.reset()
        self._organization_owned(self.advanced.replace('</main>', notice + '</main>'))
        self._suggestions()
        self.github.post(TRANSFER, body=notice + '<div class="flash flash-error">New</div>')
        with self.assertRaises(forms.FormRejectedError) as ctx:
            self._transfer()
        self.assertEqual(ctx.exception.errors, ['New'])
        self.assertEqual(self._posts(), [TRANSFER])

    def test_transfer_answered_200_then_pending_accepts_via_link(self):
        self.github.get(ADVANCED, body=self.advanced)
        self.github.get(ADVANCED, body=self.pending)
        self.github.get(ADVANCED, **NOT_FOUND)
        self._suggestions()
        self.github.post(TRANSFER, body='<title>Test App</title>')
        self._transfer_page()
        self._accept_redirects_to_enterprise_app()
        self._enterprise_app_page()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._sent(), [
            ('GET', ADVANCED), ('GET', SUGGESTIONS), ('POST', TRANSFER), ('GET', ADVANCED),
            ('GET', TRANSFER_PAGE), ('POST', ACCEPT), ('GET', ADVANCED), ('GET', ENTERPRISE_APP)])

    def test_redirect_target_get_failure_raises_outcome_unknown(self):
        for answer in (dict(status=500), dict(body=requests.ConnectionError('reset')),
                       dict(status=410)):
            with self.subTest(answer):
                self.github.reset()
                self._organization_owned()
                self._suggestions()
                self.github.post(TRANSFER, status=302, headers={'Location': APP})
                self.github.get(APP, **answer)
                with mock.patch('time.sleep', return_value=None):
                    with self.assertRaisesRegex(forms.OutcomeUnknownError, 'unknown'):
                        self._transfer()
                self.assertEqual(self._posts(), [TRANSFER])

    def test_redirect_target_sign_in_raises_outcome_unknown(self):
        self._organization_owned()
        self._suggestions()
        self.github.post(TRANSFER, status=302, headers={'Location': APP})
        self.github.get(APP, status=302, headers={'Location': BASE + '/login'})
        self.github.get(BASE + '/login', body='<title>Sign in</title>')
        with self.assertRaisesRegex(forms.OutcomeUnknownError,
                                    're-reading the state failed, so whether it took effect is '
                                    'unknown: GET .* sign-in page') as ctx:
            self._transfer()
        self.assertIs(type(ctx.exception.__cause__), api.LoginChallengeError)
        self.assertEqual(self._posts(), [TRANSFER])

    def test_transfer_page_404_raises_page_shape_without_accept_post(self):
        self.github.get(ADVANCED, body=self.pending)
        self._transfer_page(**NOT_FOUND)
        with self.assertRaisesRegex(forms.PageShapeError,
                                    'transfers/1 .*answered 404.*it stays pending') as ctx:
            self._transfer()
        self.assertEqual(ctx.exception.summary, 'HTTP 404 for GET ' + TRANSFER_PAGE)
        self._assert_no_post()

    def test_transfer_page_404_after_transfer_post_raises_page_shape(self):
        # The page GitHub's Location named answered 404: the transfer may be
        # pending, and a later call completes it once the page answers.
        self._organization_owned()
        self._suggestions()
        self._transfer_redirects_to_transfer_page()
        self._transfer_page(**NOT_FOUND)
        with self.assertRaisesRegex(forms.PageShapeError,
                                    'transfers/1 .*answered 404.*may be pending; call again'):
            self._transfer()
        self.assertEqual(self._posts(), [TRANSFER])

    def test_transfer_page_redirected_elsewhere_sends_no_accept_post(self):
        # The accept form comes only from the transfer page itself, so a
        # redirect can't send the accept POST to another host or transfer.
        for target in ('https://other.example.com/enterprises/test-enterprise/settings/apps/'
                       'transfers/1',
                       BASE + '/enterprises/test-enterprise/settings/apps/transfers/2'):
            with self.subTest(target):
                self.github.reset()
                self.github.get(ADVANCED, body=self.pending)
                self._transfer_page(status=302, headers={'Location': target})
                self.github.get(target, body=self.transfer_page.replace('/transfers/1', '/transfers/2'))
                with self.assertRaisesRegex(forms.PageShapeError, 'redirected to another page'):
                    self._transfer()
                self.assertEqual(self._sent(), [('GET', ADVANCED), ('GET', TRANSFER_PAGE),
                                                ('GET', target)])

    def test_transfer_page_redirected_elsewhere_after_transfer_post_raises_outcome_unknown(self):
        other = 'https://other.example.com/enterprises/test-enterprise/settings/apps/transfers/1'
        self._organization_owned()
        self._suggestions()
        self._transfer_redirects_to_transfer_page()
        self._transfer_page(status=302, headers={'Location': other})
        self.github.get(other, body=self.transfer_page)
        with self.assertRaisesRegex(forms.OutcomeUnknownError, 'redirected to another page') as ctx:
            self._transfer()
        self.assertIn('other.example.com', ctx.exception.summary)
        self.assertEqual(self._posts(), [TRANSFER])

    def test_transfer_page_without_accept_form_raises_page_shape_without_accept_post(self):
        self.github.get(ADVANCED, body=self.pending)
        self._transfer_page(body=self.transfer_page.replace('/transfers/1/accept', '/transfers/1/x'))
        with self.assertRaisesRegex(forms.PageShapeError, 'transfers/1.*found 0.*pending'):
            self._transfer()
        self._assert_no_post()

    def test_transfer_page_get_failure_after_transfer_post_raises_outcome_unknown(self):
        for answer in (dict(status=500), dict(body=requests.ConnectionError('reset')),
                       dict(status=403), dict(status=429)):
            with self.subTest(answer):
                self.github.reset()
                self._organization_owned()
                self._suggestions()
                self._transfer_redirects_to_transfer_page()
                self._transfer_page(**answer)
                with mock.patch('time.sleep', return_value=None):
                    with self.assertRaises(forms.OutcomeUnknownError):
                        self._transfer()
                self.assertEqual(self._posts(), [TRANSFER])

    def test_transfer_page_get_failure_without_post_is_not_outcome_unknown(self):
        self.github.get(ADVANCED, body=self.pending)
        self._transfer_page(status=403)
        with self.assertRaisesRegex(forms.PageShapeError, 'unexpected status'):
            self._transfer()
        self._assert_no_post()

    def test_cancel_form_never_submitted(self):
        # Neither from the transfer page nor from the pending banner: with the
        # accept form the call completes the transfer...
        self.github.get(ADVANCED, body=self.pending)
        self.github.get(ADVANCED, **NOT_FOUND)
        self._transfer_page()
        self._accept_redirects_to_enterprise_app()
        self._enterprise_app_page()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._posts(), [ACCEPT])
        self.assertNotIn(('_method', 'delete'), parse_qsl(self.github.requests[2].body))
        # ...and without it, it submits nothing.
        self.github.reset()
        self.github.get(ADVANCED, body=self.pending)
        self._transfer_page(body=self.transfer_page.replace('/transfers/1/accept', '/transfers/1/x'))
        with self.assertRaisesRegex(forms.PageShapeError, 'one Complete transfer form .*found 0'):
            self._transfer()
        self._assert_no_post()

    def test_accept_answered_5xx_raises_outcome_unknown(self):
        self.github.get(ADVANCED, body=self.pending)
        self._transfer_page()
        self.github.post(ACCEPT, status=500)
        with self.assertRaises(forms.OutcomeUnknownError) as ctx:
            self._transfer()
        self.assertIn('HTTP 500', ctx.exception.summary)
        self.assertEqual(self._sent(), [('GET', ADVANCED), ('GET', TRANSFER_PAGE), ('POST', ACCEPT)])

    def test_accept_answered_422_and_still_pending(self):
        # Without new visible errors, PageShapeError; with them,
        # FormRejectedError. The accept is never resent.
        for body, error in (('<p>BODY</p>', forms.PageShapeError),
                            ('<div class="flash flash-error">Nope</div>', forms.FormRejectedError)):
            with self.subTest(error.__name__):
                self.github.reset()
                self.github.get(ADVANCED, body=self.pending)
                self._transfer_page()
                self.github.post(ACCEPT, status=422, body=body)
                with self.assertRaises(error):
                    self._transfer()
                self.assertEqual(self._sent(), [('GET', ADVANCED), ('GET', TRANSFER_PAGE),
                                                ('POST', ACCEPT), ('GET', ADVANCED)])

    def test_accept_answered_422_and_no_longer_pending_never_says_unchanged(self):
        # The transfer was pending before the accept POST and isn't after
        # it, so the state did change; only the target state doesn't hold.
        self.github.get(ADVANCED, body=self.pending)
        self._organization_owned()
        self._transfer_page()
        self.github.post(ACCEPT, status=422, body='<p>BODY</p>')
        with self.assertRaisesRegex(forms.PageShapeError,
                                    'did not take effect \\(ownership organization\\)') as ctx:
            self._transfer()
        self.assertNotIn('unchanged', str(ctx.exception))
        self.assertEqual(self._posts(), [ACCEPT])

    def test_both_app_pages_404_after_accept_raises_outcome_unknown(self):
        # Whatever the accept POST was answered with, an app that is gone
        # afterwards is never reported as an unchanged state.
        for name, answer in (('redirect', dict(status=302, headers={'Location': ENTERPRISE_APP})),
                             ('client error', dict(status=422, body='<title>Error</title>'))):
            with self.subTest(name):
                self.github.reset()
                self.github.get(ADVANCED, body=self.pending)
                self.github.get(ADVANCED, **NOT_FOUND)
                self._transfer_page()
                self.github.post(ACCEPT, **answer)
                self.github.get(ENTERPRISE_APP, **NOT_FOUND)
                with self.assertRaisesRegex(forms.OutcomeUnknownError, 'found no app') as ctx:
                    self._transfer()
                self.assertNotIn('unchanged', str(ctx.exception))
                self.assertIsInstance(ctx.exception.__cause__, api.AppNotFoundError)
                self.assertEqual(self._posts(), [ACCEPT])

    def test_both_app_pages_404_on_the_restart_read_raises_outcome_unknown(self):
        self._organization_owned()
        self._suggestions()
        self.github.post(TRANSFER, status=302, headers={'Location': SUDO})
        self.github.get(SUDO, body=self.sudo_page)
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        self.github.get(ADVANCED, **NOT_FOUND)
        self.github.get(ENTERPRISE_APP, **NOT_FOUND)
        with self.assertRaisesRegex(forms.OutcomeUnknownError, 'found no app') as ctx:
            self._transfer()
        self.assertNotIn('Nothing was submitted', str(ctx.exception))
        self.assertEqual(self._posts(), [TRANSFER, SUDO])

    def test_confirm_access_on_accept_post_then_enterprise_owned_returns_true(self):
        # The accept POST took effect before GitHub asked to confirm access.
        self.github.get(ADVANCED, body=self.pending)
        self.github.get(ADVANCED, **NOT_FOUND)
        self._transfer_page()
        self.github.post(ACCEPT, status=302, headers={'Location': SUDO})
        self.github.get(SUDO, body=self.sudo_page)
        self.github.post(SUDO, status=302, headers={'Location': TRANSFER_PAGE})
        self._enterprise_app_page()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._posts(), [ACCEPT, SUDO])

    def test_two_accept_forms_raise_page_shape_without_accept_post(self):
        start = self.transfer_page.index('<form')
        doubled = self.transfer_page + self.transfer_page[start:]
        self.github.get(ADVANCED, body=self.pending)
        self._transfer_page(body=doubled)
        with self.assertRaisesRegex(forms.PageShapeError, 'found 2; it stays pending'):
            self._transfer()
        self._assert_no_post()

    @mock.patch('time.sleep', return_value=None)
    def test_rate_limited_verification_read_raises_outcome_unknown(self, sleep):
        # After a POST, a rate limit on a read is an unknown outcome, not
        # requests.HTTPError.
        gh = api.Api(username='u', password='p', session=self.session, base_url=BASE,
                     max_retries=0)
        self.github.get(ADVANCED, body=self.pending)
        self.github.get(ADVANCED, status=429)
        self._transfer_page()
        self._accept_redirects_to_enterprise_app()
        with self.assertRaisesRegex(forms.OutcomeUnknownError, 'unknown') as ctx:
            self._transfer(gh=gh)
        self.assertIsInstance(ctx.exception.__cause__, requests.HTTPError)
        self.assertEqual(ctx.exception.__cause__.response.status_code, 429)
        self.assertEqual(self._posts(), [ACCEPT])
        sleep.assert_not_called()

    def test_still_pending_after_accept_raises_verification_error(self):
        self.github.get(ADVANCED, body=self.pending)
        self._transfer_page()
        self._accept_redirects_to_enterprise_app()
        with self.assertRaisesRegex(forms.VerificationError, 'ownership pending'):
            self._transfer()
        self.assertEqual(self._posts(), [ACCEPT])

    def test_transfer_form_taken_from_organization_page_only(self):
        self._add_full_flow()
        self._transfer()
        self.assertEqual(self._posts(), [TRANSFER, ACCEPT])
        self.assertNotIn(('GET', ENTERPRISE_APP + '/advanced'), self._sent())

    def test_sign_in_redirect_on_accept_then_rerun_accepts(self):
        self._organization_owned()
        self._suggestions()
        self._transfer_redirects_to_transfer_page()
        self._transfer_page()
        self.github.post(ACCEPT, status=302, headers={'Location': BASE + '/login'})
        with self.assertRaisesRegex(forms.OutcomeUnknownError, 'sign-in page'):
            self._transfer()
        # Calling again reads the state first and completes the transfer.
        self.github.reset()
        self.github.get(ADVANCED, body=self.pending)
        self._transfer_page()
        self._accept_redirects_to_enterprise_app()
        self.github.get(ADVANCED, **NOT_FOUND)
        self._enterprise_app_page()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._posts(), [ACCEPT])

    def test_session_ended_raises_login_challenge_before_post(self):
        self.github.get(ADVANCED, status=302, headers={'Location': BASE + '/login'})
        self.github.get(BASE + '/login', body='<title>Sign in</title>')
        with self.assertRaisesRegex(api.LoginChallengeError, 'sign-in page'):
            self._transfer()
        self._assert_no_post()

    def test_never_signs_in_with_given_session(self):
        self._add_full_flow()
        self._transfer()
        for _, url in self._sent():
            self.assertFalse(url.endswith(('/login', '/session', '/sessions/two-factor')), url)

    def test_confirm_access_on_transfer_post_restarts_from_ownership_read(self):
        # After the confirmation, the ownership read sees the app still
        # organization-owned and submits once more...
        self.github.get(ADVANCED, body=self.advanced)
        self.github.get(ADVANCED, body=self.advanced)
        self.github.get(ADVANCED, **NOT_FOUND)
        self._suggestions()
        self.github.post(TRANSFER, status=302, headers={'Location': SUDO + '?return_to=x'})
        self._transfer_redirects_to_transfer_page()
        self.github.get(SUDO, body=self.sudo_page)
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        self._transfer_page()
        self._accept_redirects_to_enterprise_app()
        self._enterprise_app_page()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._sent(), [
            ('GET', ADVANCED), ('GET', SUGGESTIONS), ('POST', TRANSFER),
            ('GET', SUDO), ('POST', SUDO),
            ('GET', ADVANCED), ('GET', SUGGESTIONS), ('POST', TRANSFER),
            ('GET', TRANSFER_PAGE), ('POST', ACCEPT), ('GET', ADVANCED), ('GET', ENTERPRISE_APP)])
        # ...or sees the transfer pending and only accepts.
        self.github.reset()
        self.github.get(ADVANCED, body=self.advanced)
        self.github.get(ADVANCED, body=self.pending)
        self.github.get(ADVANCED, **NOT_FOUND)
        self._suggestions()
        self.github.post(TRANSFER, status=302, headers={'Location': SUDO})
        self.github.get(SUDO, body=self.sudo_page)
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        self._transfer_page()
        self._accept_redirects_to_enterprise_app()
        self._enterprise_app_page()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._posts(), [TRANSFER, SUDO, ACCEPT])

    def test_confirm_access_on_accept_post_restarts_and_reads_a_fresh_accept_form(self):
        self.github.get(ADVANCED, body=self.pending)
        self.github.get(ADVANCED, body=self.pending)
        self.github.get(ADVANCED, **NOT_FOUND)
        self._transfer_page()
        self._transfer_page(body=self.transfer_page.replace(
            '"FIXTURE_TOKEN" /></form>\n  <!-- \'"` --><!-- </textarea></xmp> --></option></form>'
            '<form data-turbo="false" class="" method="post" '
            'action="/enterprises/test-enterprise/settings/apps/transfers/1">',
            '"FRESH_TOKEN" /></form>\n  <!-- \'"` --><!-- </textarea></xmp> --></option></form>'
            '<form data-turbo="false" class="" method="post" '
            'action="/enterprises/test-enterprise/settings/apps/transfers/1">'))
        self.github.post(ACCEPT, status=302, headers={'Location': SUDO})
        self._accept_redirects_to_enterprise_app()
        self.github.get(SUDO, body=self.sudo_page)
        self.github.post(SUDO, status=302, headers={'Location': TRANSFER_PAGE})
        self._enterprise_app_page()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._sent(), [
            ('GET', ADVANCED), ('GET', TRANSFER_PAGE), ('POST', ACCEPT), ('GET', SUDO),
            ('POST', SUDO), ('GET', ADVANCED), ('GET', TRANSFER_PAGE), ('POST', ACCEPT),
            ('GET', ADVANCED), ('GET', ENTERPRISE_APP)])
        accepts = [r for r in self.github.requests if r.url == ACCEPT]
        self.assertIn(('authenticity_token', 'FIXTURE_TOKEN'), parse_qsl(accepts[0].body))
        self.assertIn(('authenticity_token', 'FRESH_TOKEN'), parse_qsl(accepts[1].body))

    def test_confirm_access_restart_preserves_sent_post_return_value_and_error_handling(self):
        # The transfer POST took effect before GitHub asked to confirm access:
        # after the restart the app is enterprise-owned, and the call still
        # returns True because it changed the owner.
        self.github.get(ADVANCED, body=self.advanced)
        self.github.get(ADVANCED, **NOT_FOUND)
        self._suggestions()
        self.github.post(TRANSFER, status=302, headers={'Location': SUDO})
        self.github.get(SUDO, body=self.sudo_page)
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        self._enterprise_app_page()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._posts(), [TRANSFER, SUDO])
        # And a failure opening the transfer page after the restart is an
        # unknown outcome, since this call already sent a POST.
        self.github.reset()
        self.github.get(ADVANCED, body=self.advanced)
        self.github.get(ADVANCED, body=self.pending)
        self._suggestions()
        self.github.post(TRANSFER, status=302, headers={'Location': SUDO})
        self.github.get(SUDO, body=self.sudo_page)
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        self._transfer_page(status=403)
        with self.assertRaises(forms.OutcomeUnknownError):
            self._transfer()
        self.assertEqual(self._posts(), [TRANSFER, SUDO])

    @mock.patch('time.sleep', return_value=None)
    def test_failed_ownership_read_after_confirm_access_restart_raises_outcome_unknown(self, sleep):
        # GitHub may have acted on the POST it answered with the confirm
        # access page, so the ownership read that starts again decides its
        # outcome: a failure there is an unknown outcome, not
        # requests.HTTPError or PageShapeError.
        gh = api.Api(username='test-user', password=PASSWORD, session=self.session,
                     base_url=BASE, max_retries=0)
        elsewhere = BASE + '/elsewhere'
        for answer, cause in ((dict(status=429), requests.HTTPError),
                              (dict(body=requests.ConnectionError('reset')),
                               requests.ConnectionError),
                              (dict(status=302, headers={'Location': elsewhere}),
                               forms.PageShapeError)):
            with self.subTest(cause.__name__):
                self.github.reset()
                self.github.get(ADVANCED, body=self.advanced)
                self.github.get(ADVANCED, **answer)
                self.github.get(elsewhere, body='<title>Elsewhere</title>')
                self._suggestions()
                self.github.post(TRANSFER, status=302, headers={'Location': SUDO})
                self.github.get(SUDO, body=self.sudo_page)
                self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
                with self.assertRaisesRegex(forms.OutcomeUnknownError, 'unknown') as ctx:
                    self._transfer(gh=gh)
                self.assertIsInstance(ctx.exception.__cause__, cause)
                self.assertIn('HTTP 302', ctx.exception.summary)
                self.assertEqual(self._posts(), [TRANSFER, SUDO])
        sleep.assert_not_called()

    def test_failed_confirmation_on_a_read_before_any_post_raises_requests_error(self):
        # Nothing was submitted, so the confirmer's requests error propagates
        # as for any failed GET; it is not an unknown outcome.
        for answer, expected in ((dict(body=requests.ReadTimeout('read timed out')),
                                  requests.ReadTimeout),
                                 (dict(body=requests.ConnectionError('reset')),
                                  requests.ConnectionError),
                                 (dict(status=503), requests.HTTPError)):
            with self.subTest(expected.__name__):
                self.github.reset()
                self.github.get(ADVANCED, status=302, headers={'Location': SUDO})
                self.github.get(SUDO, body=self.sudo_page)
                self.github.post(SUDO, **answer)
                with self.assertRaises(expected) as ctx:
                    self._transfer()
                self.assertNotIsInstance(ctx.exception, forms.OutcomeUnknownError)
                self.assertNotIn(PASSWORD, str(ctx.exception))
                self.assertEqual(self._sent(), [('GET', ADVANCED), ('GET', SUDO), ('POST', SUDO)])

    def test_failed_confirmation_after_a_post_raises_outcome_unknown(self):
        # GitHub answered the transfer or accept POST with its confirm access
        # page, or showed it to the read that decides a POST's outcome. If
        # confirming access then gets no answer or a 5xx, whether the POST
        # took effect is unknown; nothing is resent.
        def on_transfer_post():
            self._organization_owned()
            self._suggestions()
            self.github.post(TRANSFER, status=302, headers={'Location': SUDO})
            return [TRANSFER, SUDO]

        def on_accept_post():
            self.github.get(ADVANCED, body=self.pending)
            self._transfer_page()
            self.github.post(ACCEPT, status=302, headers={'Location': SUDO})
            return [ACCEPT, SUDO]

        def on_verification_read():
            self.github.get(ADVANCED, body=self.pending)
            self.github.get(ADVANCED, status=302, headers={'Location': SUDO})
            self._transfer_page()
            self._accept_redirects_to_enterprise_app()
            return [ACCEPT, SUDO]

        for flow in (on_transfer_post, on_accept_post, on_verification_read):
            for answer, cause in ((dict(body=requests.ReadTimeout('read timed out')),
                                   requests.ReadTimeout),
                                  (dict(body=requests.ConnectionError('reset')),
                                   requests.ConnectionError),
                                  (dict(status=502), requests.HTTPError)):
                with self.subTest(flow=flow.__name__, cause=cause.__name__):
                    self.github.reset()
                    posts = flow()
                    self.github.get(SUDO, body=self.sudo_page)
                    self.github.post(SUDO, **answer)
                    with self.assertRaisesRegex(forms.OutcomeUnknownError, 'unknown') as ctx:
                        self._transfer()
                    self.assertIs(type(ctx.exception.__cause__), cause)
                    self.assertNotIn(PASSWORD, str(ctx.exception))
                    self.assertEqual(self._posts(), posts)
                    self.assertEqual(self._sent()[-2:], [('GET', SUDO), ('POST', SUDO)])

    def test_restart_is_bounded_even_if_the_confirmer_allowed_more(self):
        # The Api's confirmer raises on a second confirm access page; a
        # confirmer that doesn't still restarts the operation only once.
        self._organization_owned()
        self._suggestions()
        self.github.post(TRANSFER, status=302, headers={'Location': SUDO})
        confirmations = []
        transfer = app_transfer.AppTransfer(
            self.session, BASE, 'test-org', 'test-app', 'test-enterprise', timeout=5,
            confirm_access=confirmations.append)
        with self.assertRaisesRegex(forms.OutcomeUnknownError,
                                    'unknown; call again.*confirm access again') as ctx:
            transfer.run()
        self.assertIs(type(ctx.exception.__cause__), api.LoginChallengeError)
        self.assertIn('HTTP 302', ctx.exception.summary)
        self.assertEqual(len(confirmations), 2)
        self.assertEqual(self._posts(), [TRANSFER, TRANSFER])

    def test_malformed_arguments_raise_value_error_before_any_request(self):
        for argument in ('org_name', 'app_slug', 'enterprise_slug'):
            for value in ('', '.', '..', 'a/b', 'a\\b', 'a?b', 'a#b', 'a%2Fb', 'a b', ' a',
                          'a\tb', 'a\nb', 'a\x00b'):
                with self.subTest(argument=argument, value=value):
                    with self.assertRaisesRegex(ValueError, argument) as ctx:
                        self._transfer(**{argument: value})
                    self.assertIs(type(ctx.exception), ValueError)
        self.assertEqual(self.github.requests, [])

    def test_confirm_access_at_most_once_per_call(self):
        self._organization_owned()
        self._suggestions()
        self.github.post(TRANSFER, status=302, headers={'Location': SUDO})
        self.github.get(SUDO, body=self.sudo_page)
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        with self.assertRaises(forms.OutcomeUnknownError) as ctx:
            self._transfer()
        self.assertIn('again in the same call', str(ctx.exception.__cause__))
        self.assertEqual(self._posts(), [TRANSFER, SUDO, TRANSFER])
        # A new call confirms again.
        self.github.reset()
        self._add_full_flow()
        self.assertIs(self._transfer(), True)

    def test_confirm_access_on_get_is_answered_and_get_sent_once_more(self):
        self.github.get(ADVANCED, status=302, headers={'Location': SUDO})
        self.github.get(ADVANCED, **NOT_FOUND)
        self.github.get(SUDO, body=self.sudo_page)
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        self._enterprise_app_page()
        self.assertIs(self._transfer(), False)
        self.assertEqual(self._sent(), [('GET', ADVANCED), ('GET', SUDO), ('POST', SUDO),
                                        ('GET', ADVANCED), ('GET', ENTERPRISE_APP)])

    def test_confirm_access_page_in_place_of_advanced_page_is_answered_then_transfer_completes(self):
        # GitHub answers the ownership read's GET of the advanced page with a
        # 200 at that URL carrying its confirm access page. The password form
        # is answered, the GET is sent once more, and the transfer goes on.
        self.github.get(ADVANCED, body=self.sudo_page)
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        self._add_full_flow()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._sent(), [
            ('GET', ADVANCED),
            ('POST', SUDO),
            ('GET', ADVANCED),
            ('GET', SUGGESTIONS),
            ('POST', TRANSFER),
            ('GET', TRANSFER_PAGE),
            ('POST', ACCEPT),
            ('GET', ADVANCED),
            ('GET', ENTERPRISE_APP),
        ])
        confirmation = dict(parse_qsl(self.github.requests[1].body))
        self.assertEqual(confirmation['sudo_password'], PASSWORD)
        self.assertEqual(confirmation['sudo_return_to'], ADVANCED)
        self.assertNotIn('sudo_app_otp', confirmation)

    def _enterprise_app_page_asks_to_confirm_access_once(self):
        """GitHub answers the next GET of the enterprise app page with a 200
        at that URL carrying its confirm access page, whose forms carry the
        enterprise's slug, and the GET after the confirmation with the app's
        page."""
        self._enterprise_app_page(body=self.enterprise_sudo_page)
        self._enterprise_app_page()
        self.github.post(SUDO, status=302, headers={'Location': ENTERPRISE_APP})

    def _assert_enterprise_confirmation(self, request):
        # The password form, with the enterprise's slug and nothing else.
        self.assertEqual(parse_qsl(request.body), [
            ('authenticity_token', 'FIXTURE_TOKEN'),
            ('id', 'test-app'),
            ('slug', 'test-enterprise'),
            ('sudo_return_to', ENTERPRISE_APP),
            ('credential_type', 'password'),
            ('sudo_password', PASSWORD),
        ])

    def test_confirm_access_page_in_place_of_enterprise_app_page_then_already_owned(self):
        # A re-run for an app the enterprise already owns, after the session
        # idled: the ownership read confirms access on the enterprise app
        # page, reads it again and returns False without a transfer POST.
        self.github.get(ADVANCED, **NOT_FOUND)
        self._enterprise_app_page_asks_to_confirm_access_once()
        self.assertIs(self._transfer(), False)
        self.assertEqual(self._sent(), [
            ('GET', ADVANCED),
            ('GET', ENTERPRISE_APP),
            ('POST', SUDO),
            ('GET', ENTERPRISE_APP),
        ])
        self._assert_enterprise_confirmation(self.github.requests[2])

    def test_confirm_access_page_in_place_of_enterprise_app_page_after_accept_returns_true(self):
        # The ownership read after the accept POST confirms access on the
        # enterprise app page, reads it again and finds the app transferred.
        self._organization_owned()
        self._suggestions()
        self._transfer_redirects_to_transfer_page()
        self._transfer_page()
        self._accept_redirects_to_enterprise_app()
        self.github.get(ADVANCED, **NOT_FOUND)
        self._enterprise_app_page_asks_to_confirm_access_once()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._sent(), [
            ('GET', ADVANCED),
            ('GET', SUGGESTIONS),
            ('POST', TRANSFER),
            ('GET', TRANSFER_PAGE),
            ('POST', ACCEPT),
            ('GET', ADVANCED),
            ('GET', ENTERPRISE_APP),
            ('POST', SUDO),
            ('GET', ENTERPRISE_APP),
        ])
        self._assert_enterprise_confirmation(self.github.requests[7])

    @mock.patch('time.sleep', return_value=None)
    def test_retry_limits_come_from_api(self, sleep):
        gh = api.Api(username='u', password='p', session=self.session, base_url=BASE,
                     max_retries=0)
        self.github.get(ADVANCED, status=429)
        with self.assertRaises(requests.HTTPError) as ctx:
            self._transfer(gh=gh)
        self.assertEqual(ctx.exception.response.status_code, 429)
        self.assertEqual(len(self.github.requests), 1)
        sleep.assert_not_called()
        gh = api.Api(username='u', password='p', session=self.session, base_url=BASE,
                     max_retries=2, max_delay=1.5)
        self.github.reset()
        self.github.get(ADVANCED, status=503, headers={'Retry-After': '300'})
        with self.assertRaises(requests.HTTPError):
            self._transfer(gh=gh)
        self.assertEqual(len(self.github.requests), 3)
        self.assertTrue(all(c[0][0] <= 1.5 + forms.JITTER_MAX_SECONDS for c in sleep.call_args_list))

    def test_rate_limited_transfer_post_raises_http_error(self):
        self._organization_owned()
        self._suggestions()
        self.github.post(TRANSFER, status=429)
        with self.assertRaises(requests.HTTPError) as ctx:
            self._transfer()
        self.assertEqual(ctx.exception.response.status_code, 429)
        self.assertEqual(self._sent(), [('GET', ADVANCED), ('GET', SUGGESTIONS), ('POST', TRANSFER)])

    def test_owners_come_from_arguments(self):
        base = 'http://ghe.example.net:8080'
        gh = api.Api(username='u', password='p', session=self.session, base_url=base + '/')
        app = base + '/organizations/other-org/settings/apps/other-app'
        replace = (('/organizations/test-org/settings/apps/test-app',
                    '/organizations/other-org/settings/apps/other-app'),
                   ('/enterprises/test-enterprise/settings/apps/test-app',
                    '/enterprises/other-enterprise/settings/apps/other-app'),
                   ('test-enterprise', 'other-enterprise'))

        def page(text):
            for old, new in replace:
                text = text.replace(old, new)
            return text

        transfer_page = base + '/enterprises/other-enterprise/settings/apps/transfers/1'
        self.github.get(app + '/advanced', body=page(self.advanced))
        self.github.get(app + '/advanced', **NOT_FOUND)
        self.github.get(app + '/transfer_suggestions', body=page(self.suggestions))
        self.github.post(app + '/transfer', status=302, headers={'Location': transfer_page})
        self.github.get(transfer_page, body=page(self.transfer_page))
        self.github.post(transfer_page + '/accept', status=302, headers={'Location': '/'})
        self.github.get(base + '/enterprises/other-enterprise/settings/apps/other-app',
                        body=page(self.enterprise_general))
        self.assertIs(self._transfer(gh=gh, org_name='other-org', app_slug='other-app',
                                     enterprise_slug='other-enterprise'), True)
        self.assertTrue(all(r.url.startswith(base + '/') for r in self.github.requests))
        self.assertIn(('q', 'other-enterprise'),
                      parse_qsl(self.github.requests[1].url.split('?')[1]))

    def test_mixed_case_owners_matched_case_insensitively(self):
        # GitHub renders the canonical names; the caller passed other cases.
        self.github.get(BASE + '/organizations/Test-Org/settings/apps/Test-App/advanced',
                        body=self.advanced)
        self.github.get(BASE + '/organizations/Test-Org/settings/apps/Test-App/advanced',
                        **NOT_FOUND)
        self._suggestions()
        self.github.post(TRANSFER, status=302, headers={
            'Location': BASE + '/enterprises/Test-Enterprise/settings/apps/transfers/1'})
        self.github.get(BASE + '/enterprises/Test-Enterprise/settings/apps/transfers/1',
                        body=self.transfer_page)
        self._accept_redirects_to_enterprise_app()
        self.github.get(BASE + '/enterprises/TEST-ENTERPRISE/settings/apps/Test-App',
                        body=self.enterprise_general)
        self.assertIs(self._transfer(org_name='Test-Org', app_slug='Test-App',
                                     enterprise_slug='TEST-ENTERPRISE'), True)
        self.assertIn(ACCEPT, self._posts())

    def test_mixed_case_pending_link_is_for_the_enterprise(self):
        self.github.get(ADVANCED, body=self.pending)
        self.github.get(ADVANCED, **NOT_FOUND)
        self._transfer_page()
        self._accept_redirects_to_enterprise_app()
        self.github.get(BASE + '/enterprises/Test-Enterprise/settings/apps/test-app',
                        body=self.enterprise_general)
        self.assertIs(self._transfer(enterprise_slug='Test-Enterprise'), True)

    def test_canonical_case_redirect_is_the_app_page(self):
        self.github.get(BASE + '/organizations/test-org/settings/apps/Test-App/advanced',
                        status=301, headers={'Location': ADVANCED})
        self.github.get(ADVANCED, **NOT_FOUND)
        self.github.get(BASE + '/enterprises/test-enterprise/settings/apps/Test-App',
                        status=301, headers={'Location': ENTERPRISE_APP})
        self._enterprise_app_page()
        self.assertIs(self._transfer(app_slug='Test-App'), False)

    def test_enterprise_page_redirected_elsewhere_raises_page_shape(self):
        # Only the enterprise's app page itself shows that the enterprise
        # owns the app, not whatever page a redirect leads to.
        apps = BASE + '/enterprises/test-enterprise/settings/apps'
        self.github.get(ADVANCED, **NOT_FOUND)
        self.github.get(ENTERPRISE_APP, status=302, headers={'Location': apps})
        self.github.get(apps, body='<title>GitHub Apps</title>')
        with self.assertRaisesRegex(forms.PageShapeError,
                                    'redirected to another page \\(/enterprises/test-enterprise/'
                                    'settings/apps\\)'):
            self._transfer()
        self._assert_no_post()

    def test_enterprise_page_redirected_to_other_host_raises_page_shape(self):
        other = 'https://other.example.com/enterprises/test-enterprise/settings/apps/test-app'
        self.github.get(ADVANCED, **NOT_FOUND)
        self.github.get(ENTERPRISE_APP, status=302, headers={'Location': other})
        self.github.get(other, body=self.enterprise_general)
        with self.assertRaisesRegex(forms.PageShapeError, 'redirected to another page '
                                    '\\(https://other.example.com/enterprises/'):
            self._transfer()
        self._assert_no_post()

    def test_advanced_page_redirected_elsewhere_raises_page_shape_before_post(self):
        self.github.get(ADVANCED, status=302, headers={'Location': BASE + '/test-org'})
        self.github.get(BASE + '/test-org', body=self.pending)
        with self.assertRaisesRegex(forms.PageShapeError, 'redirected to another page'):
            self._transfer()
        self._assert_no_post()

    def test_verification_read_redirected_elsewhere_raises_outcome_unknown(self):
        self._organization_owned()
        self._suggestions()
        self._transfer_redirects_to_transfer_page()
        self._transfer_page()
        self._accept_redirects_to_enterprise_app()
        self.github.get(ADVANCED, **NOT_FOUND)
        self.github.get(ENTERPRISE_APP, status=302, headers={'Location': BASE + '/'})
        self.github.get(BASE + '/', body='<title>Dashboard</title>')
        with self.assertRaisesRegex(forms.OutcomeUnknownError, 'redirected to another page'):
            self._transfer()
        self.assertEqual(self._posts(), [TRANSFER, ACCEPT])

    def test_two_transfer_forms_on_post_verification_read_raises_outcome_unknown(self):
        two_forms = self.advanced + (
            '<form method="post" action="/organizations/test-org/settings/apps/test-app/transfer">'
            '<input type="hidden" name="_method" value="put"></form>')
        self._organization_owned()
        self._suggestions()
        self.github.post(TRANSFER, body='<title>Advanced</title>')
        self.github.get(ADVANCED, body=two_forms)
        with self.assertRaises(forms.OutcomeUnknownError) as ctx:
            self._transfer()
        self.assertNotIsInstance(ctx.exception, forms.VerificationError)
        self.assertIsInstance(ctx.exception.__cause__, forms.PageShapeError)
        self.assertEqual(self._posts(), [TRANSFER])

    def test_exception_messages_carry_no_body_or_tokens(self):
        errors = []

        def run(setup):
            self.github.reset()
            setup()
            try:
                self._transfer()
            except forms.FormError as e:
                errors.append(e)

        def public():
            self._organization_owned(self.advanced.replace('/test-app/public"', '/test-app/x"'))

        def refused():
            self._organization_owned()
            self._suggestions()
            self.github.post(TRANSFER, status=302, headers={'Location': APP})
            self.github.get(APP, body=self.refused)

        def no_accept_form():
            self.github.get(ADVANCED, body=self.pending)
            self._transfer_page(body=self.transfer_page.replace('/1/accept', '/1/x'))

        def not_suggested():
            self._organization_owned()
            self._suggestions(body='')

        def client_error():
            self._organization_owned()
            self._suggestions()
            self.github.post(TRANSFER, status=422, body='<p>BODY</p>')

        for setup in (public, refused, no_accept_form, not_suggested, client_error):
            run(setup)
        self.assertEqual(len(errors), 5)
        for error in errors:
            message = str(error) + error.summary + ' '.join(error.errors)
            for secret in ('FIXTURE_TOKEN', PASSWORD, '<form', '<p>BODY'):
                self.assertNotIn(secret, message)
            self.assertNotIn('FIXTURE_TOKEN', error.body_excerpt)

    # GitHub's confirm access page in place of a POST, with forms that post
    # back to the POST's own action: never answered; the call starts again
    # from the ownership read, whose GET gets the page that is answered.

    def _credentials_only_in_confirmations(self, *secrets):
        """Asserts that no request but a confirmation to SUDO carries a
        credential or a confirm access field."""
        for request in self.github.requests:
            if request.url.split('?')[0] == SUDO:
                continue
            body = request.body or ''
            for secret in (PASSWORD, 'sudo_password', 'sudo_app_otp', 'credential_type') + secrets:
                self.assertNotIn(secret, body, request.url)

    def test_transfer_post_answered_with_page_posting_back_restarts_and_confirms_on_the_read(self):
        self.github.get(ADVANCED, body=self.advanced)
        # The restart's GET gets the confirm access page in place...
        self.github.get(ADVANCED, body=self.sudo_page)
        # ...and, once access is confirmed, the advanced page.
        self.github.get(ADVANCED, body=self.advanced)
        self.github.get(ADVANCED, **NOT_FOUND)
        self._suggestions()
        self.github.post(TRANSFER, body=self.transfer_post_sudo_page)
        self._transfer_redirects_to_transfer_page()
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        self._transfer_page()
        self._accept_redirects_to_enterprise_app()
        self._enterprise_app_page()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._sent(), [
            ('GET', ADVANCED), ('GET', SUGGESTIONS), ('POST', TRANSFER),
            ('GET', ADVANCED), ('POST', SUDO),
            ('GET', ADVANCED), ('GET', SUGGESTIONS), ('POST', TRANSFER),
            ('GET', TRANSFER_PAGE), ('POST', ACCEPT), ('GET', ADVANCED), ('GET', ENTERPRISE_APP)])
        self.assertEqual(self._posts(), [TRANSFER, SUDO, TRANSFER, ACCEPT])
        transfers = [r for r in self.github.requests if r.url == TRANSFER]
        for request in transfers:
            self.assertEqual(parse_qsl(request.body), [
                ('_method', 'put'), ('authenticity_token', 'FIXTURE_TOKEN'),
                ('transfer_to', 'Business/0')])
        confirmation = dict(parse_qsl(self.github.requests[4].body))
        self.assertEqual(confirmation['sudo_password'], PASSWORD)
        self.assertEqual(confirmation['sudo_return_to'], ADVANCED)
        self._credentials_only_in_confirmations()

    def test_accept_post_answered_with_page_posting_back_restarts_and_confirms_on_the_read(self):
        self.github.get(ADVANCED, body=self.advanced)
        self.github.get(ADVANCED, body=self.sudo_page)
        self.github.get(ADVANCED, body=self.pending)
        self.github.get(ADVANCED, **NOT_FOUND)
        self._suggestions()
        self._transfer_redirects_to_transfer_page()
        self._transfer_page()
        self.github.post(ACCEPT, body=self.accept_post_sudo_page)
        self._accept_redirects_to_enterprise_app()
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        self._enterprise_app_page()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._sent(), [
            ('GET', ADVANCED), ('GET', SUGGESTIONS), ('POST', TRANSFER), ('GET', TRANSFER_PAGE),
            ('POST', ACCEPT),
            ('GET', ADVANCED), ('POST', SUDO),
            ('GET', ADVANCED), ('GET', TRANSFER_PAGE), ('POST', ACCEPT),
            ('GET', ADVANCED), ('GET', ENTERPRISE_APP)])
        self.assertEqual(self._posts(), [TRANSFER, ACCEPT, SUDO, ACCEPT])
        for request in self.github.requests:
            if request.url == ACCEPT:
                self.assertEqual(parse_qsl(request.body),
                                 [('_method', 'put'), ('authenticity_token', 'FIXTURE_TOKEN')])
        self._credentials_only_in_confirmations()
        # The same when the transfer was already pending on entry.
        self.github.reset()
        self.github.get(ADVANCED, body=self.pending)
        self.github.get(ADVANCED, body=self.sudo_page)
        self.github.get(ADVANCED, body=self.pending)
        self.github.get(ADVANCED, **NOT_FOUND)
        self._transfer_page()
        self.github.post(ACCEPT, body=self.accept_post_sudo_page)
        self._accept_redirects_to_enterprise_app()
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        self._enterprise_app_page()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._posts(), [ACCEPT, SUDO, ACCEPT])
        self._credentials_only_in_confirmations()

    def test_restart_after_page_posting_back_finds_pending_and_only_accepts(self):
        self.github.get(ADVANCED, body=self.advanced)
        self.github.get(ADVANCED, body=self.sudo_page)
        self.github.get(ADVANCED, body=self.pending)
        self.github.get(ADVANCED, **NOT_FOUND)
        self._suggestions()
        self.github.post(TRANSFER, body=self.transfer_post_sudo_page)
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        self._transfer_page()
        self._accept_redirects_to_enterprise_app()
        self._enterprise_app_page()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._posts(), [TRANSFER, SUDO, ACCEPT])
        self._credentials_only_in_confirmations()

    def test_restart_after_page_posting_back_finds_enterprise_and_returns_true(self):
        # The call sent a POST, so it returns True as after any restart.
        self.github.get(ADVANCED, body=self.advanced)
        self.github.get(ADVANCED, body=self.sudo_page)
        self.github.get(ADVANCED, **NOT_FOUND)
        self._suggestions()
        self.github.post(TRANSFER, body=self.transfer_post_sudo_page)
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        self._enterprise_app_page()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._sent(), [
            ('GET', ADVANCED), ('GET', SUGGESTIONS), ('POST', TRANSFER), ('GET', ADVANCED),
            ('POST', SUDO), ('GET', ADVANCED), ('GET', ENTERPRISE_APP)])

    def test_restart_after_page_posting_back_without_confirm_access_on_the_read_goes_on(self):
        # The restart's read isn't asked to confirm access: it decides alone.
        self.github.get(ADVANCED, body=self.advanced)
        self.github.get(ADVANCED, body=self.pending)
        self.github.get(ADVANCED, **NOT_FOUND)
        self._suggestions()
        self.github.post(TRANSFER, body=self.transfer_post_sudo_page)
        self._transfer_page()
        self._accept_redirects_to_enterprise_app()
        self._enterprise_app_page()
        self.assertIs(self._transfer(), True)
        self.assertEqual(self._posts(), [TRANSFER, ACCEPT])

    def test_restart_read_that_cannot_confirm_access_after_page_posting_back(self):
        # The restart's GET is answered with a confirm access page that
        # can't be answered: an unknown outcome chained to the
        # LoginChallengeError, never a resent POST.
        sudo_posting_back = self.transfer_post_sudo_page.replace(
            'action="/organizations/test-org/settings/apps/test-app/transfer"',
            'action="/organizations/test-org/settings/apps/test-app/advanced"')
        no_credentials = api.Api(username='test-user', password='', session=self.session,
                                 base_url=BASE)
        cases = {
            'page posting back': (
                self.gh, dict(body=sudo_posting_back), None,
                'post back to the page asked for', [TRANSFER]),
            'page without a form': (
                self.gh, dict(status=302, headers={'Location': SUDO}),
                dict(body='<title>Confirm access</title><p>Use your passkey.</p>'),
                'no confirm access form', [TRANSFER]),
            'no password or tfa_callback': (
                no_credentials, dict(body=self.sudo_page), None,
                'neither a password nor a tfa_callback', [TRANSFER]),
            'rejected': (
                self.gh, dict(body=self.sudo_page), 'rejected',
                'did not accept the access confirmation', [TRANSFER, SUDO]),
        }
        for name, (gh, read_answer, sudo_page, message, posts) in cases.items():
            with self.subTest(name):
                self.github.reset()
                self.github.get(ADVANCED, body=self.advanced)
                self.github.get(ADVANCED, **read_answer)
                self._suggestions()
                self.github.post(TRANSFER, body=self.transfer_post_sudo_page)
                if sudo_page == 'rejected':
                    self.github.post(SUDO, body=_read(CONFIRM_ACCESS_WRONG_PASSWORD_HTML))
                elif sudo_page is not None:
                    self.github.get(SUDO, **sudo_page)
                with self.assertRaisesRegex(
                        forms.OutcomeUnknownError,
                        'a POST of the transfer of app \\[test-app\\] to enterprise '
                        '\\[test-enterprise\\] \\(with GitHub\'s confirm access page, whose forms '
                        'post back to the POST and were not answered\\) was answered \\(HTTP 200 at '
                        + TRANSFER + '.*but re-reading the state failed, so whether it took effect '
                        'is unknown: .*' + message) as ctx:
                    self._transfer(gh=gh)
                self.assertIs(type(ctx.exception.__cause__), api.LoginChallengeError)
                self.assertNotIn('No POST of this call was sent', str(ctx.exception))
                self.assertNotIn(PASSWORD, str(ctx.exception))
                self.assertEqual(self._posts(), posts)
                self._credentials_only_in_confirmations()
                if name == 'rejected':
                    self.assertEqual(ctx.exception.errors, ['Incorrect password.'])

    @mock.patch('time.sleep', return_value=None)
    def test_restart_read_failure_after_page_posting_back_is_outcome_unknown(self, sleep):
        # sent_post holds across the restart: a failed read decides nothing.
        gh = api.Api(username='test-user', password=PASSWORD, session=self.session,
                     base_url=BASE, max_retries=0)
        for answer in (dict(status=500), dict(body=requests.ConnectionError('reset'))):
            with self.subTest(answer):
                self.github.reset()
                self.github.get(ADVANCED, body=self.advanced)
                self.github.get(ADVANCED, **answer)
                self._suggestions()
                self.github.post(TRANSFER, body=self.transfer_post_sudo_page)
                with self.assertRaisesRegex(forms.OutcomeUnknownError, 'unknown') as ctx:
                    self._transfer(gh=gh)
                self.assertIn('HTTP 200 at ' + TRANSFER, ctx.exception.summary)
                self.assertEqual(self._posts(), [TRANSFER])

    def test_no_post_sent_login_challenge_says_calling_again_is_safe(self):
        # Before any POST, a confirm access page that can't be answered (here
        # one whose forms post back to the advanced page) changes nothing.
        sudo_posting_back = self.transfer_post_sudo_page.replace(
            'action="/organizations/test-org/settings/apps/test-app/transfer"',
            'action="/organizations/test-org/settings/apps/test-app/advanced"')
        for name, answer in {
                'page posting back': dict(body=sudo_posting_back),
                'sign-in page': dict(status=302, headers={'Location': BASE + '/login'}),
        }.items():
            with self.subTest(name):
                self.github.reset()
                self.github.get(ADVANCED, **answer)
                self.github.get(BASE + '/login', body='<title>Sign in</title>')
                with self.assertRaisesRegex(
                        api.LoginChallengeError,
                        '\\(No POST of this call was sent, so it changed nothing; calling again '
                        'is safe.\\)$') as ctx:
                    self._transfer()
                self.assertNotIn('may have taken effect', str(ctx.exception))
                self.assertIsInstance(ctx.exception.__cause__, api.LoginChallengeError)
                self._assert_no_post()

    def test_page_posting_back_again_after_the_restart_is_a_bounded_failure(self):
        cases = {
            # Access was confirmed on the restart's read, and GitHub answers
            # the fresh transfer POST with the page posting back again.
            'again after confirming on the read': (
                [self.advanced, self.sudo_page, self.advanced],
                dict(body=self.transfer_post_sudo_page),
                'After the restart of the transfer of app \\[test-app\\], GitHub answered a '
                'POST with its confirm access page, with forms that post back to the POST '
                '\\(they were not answered\\): HTTP 200', [TRANSFER, SUDO, TRANSFER]),
            # The restart's read wasn't asked to confirm access.
            'again without confirming': (
                [self.advanced, self.advanced], dict(body=self.transfer_post_sudo_page),
                'After the restart .* answered a POST .*post back',
                [TRANSFER, TRANSFER]),
            # A second confirm access page after the one confirmation.
            'redirect to the confirm access page': (
                [self.advanced, self.sudo_page, self.advanced],
                dict(status=302, headers={'Location': SUDO}),
                'again in the same call', [TRANSFER, SUDO, TRANSFER]),
            'confirm access page in place of the POST': (
                [self.advanced, self.sudo_page, self.advanced], dict(body=self.sudo_page),
                'again in the same call', [TRANSFER, SUDO, TRANSFER]),
            'confirm access page again on the read': (
                [self.advanced, self.sudo_page, self.sudo_page], None,
                'GitHub asked to confirm access again right after a confirmation',
                [TRANSFER, SUDO]),
        }
        for name, (advanced_pages, second_answer, message, posts) in cases.items():
            with self.subTest(name):
                self.github.reset()
                for page in advanced_pages:
                    self.github.get(ADVANCED, body=page)
                self._suggestions()
                self.github.post(TRANSFER, body=self.transfer_post_sudo_page)
                if second_answer is not None:
                    self.github.post(TRANSFER, **second_answer)
                self.github.get(SUDO, body=self.sudo_page)
                self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
                with self.assertRaisesRegex(forms.OutcomeUnknownError, 'unknown') as ctx:
                    self._transfer()
                self.assertIs(type(ctx.exception.__cause__), api.LoginChallengeError)
                self.assertRegex(str(ctx.exception.__cause__), message)
                self.assertEqual(self._posts(), posts)
                self.assertLessEqual(self._posts().count(SUDO), 1)
                self._credentials_only_in_confirmations()

    def test_mixed_confirm_access_pages_across_the_restart_are_a_bounded_failure(self):
        # One restart per call, whichever kind of confirm access page each
        # POST was answered with, and at most one confirmation.
        cases = {
            # The first POST is redirected to the confirm access page, which
            # is answered; the fresh POST gets the page posting back.
            'confirmed, then posting back': (
                dict(status=302, headers={'Location': SUDO}),
                dict(body=self.transfer_post_sudo_page),
                'After the restart of the transfer of app \\[test-app\\], GitHub answered a '
                'POST with its confirm access page, with forms that post back to the POST '
                '\\(they were not answered\\): HTTP 200',
                [TRANSFER, SUDO, TRANSFER]),
            # The first POST gets the page posting back, the restart's read
            # isn't asked to confirm access, and the fresh POST is redirected
            # to the confirm access page, which is answered: no second restart.
            'posting back, then confirmed': (
                dict(body=self.transfer_post_sudo_page),
                dict(status=302, headers={'Location': SUDO}),
                'GitHub asked to confirm access again after the restart of the transfer of app '
                '\\[test-app\\]: HTTP 302',
                [TRANSFER, TRANSFER, SUDO]),
        }
        for name, (first_answer, second_answer, message, posts) in cases.items():
            with self.subTest(name):
                self.github.reset()
                self.github.get(ADVANCED, body=self.advanced)
                self.github.get(ADVANCED, body=self.advanced)
                self._suggestions()
                self.github.post(TRANSFER, **first_answer)
                self.github.post(TRANSFER, **second_answer)
                self.github.get(SUDO, body=self.sudo_page)
                self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
                with self.assertRaisesRegex(
                        forms.OutcomeUnknownError,
                        'A POST of this call may have taken effect, so whether the transfer of '
                        'app \\[test-app\\] happened is unknown; call again, after signing in if '
                        'needed: ' + message) as ctx:
                    self._transfer()
                self.assertIs(type(ctx.exception.__cause__), api.LoginChallengeError)
                self.assertRegex(str(ctx.exception.__cause__), '^' + message)
                self.assertNotIn('again answered', str(ctx.exception))
                self.assertEqual(self._posts(), posts)
                self._credentials_only_in_confirmations()

    def test_page_posting_back_is_never_answered_whatever_the_credentials(self):
        tfa = mock.Mock(return_value='424242')
        for name, gh in {
                'password': self.gh,
                'tfa_callback only': api.Api(username='test-user', password='',
                                             tfa_callback=tfa, session=self.session,
                                             base_url=BASE),
        }.items():
            for post, page in ((TRANSFER, self.transfer_post_sudo_page),
                               (ACCEPT, self.accept_post_sudo_page)):
                with self.subTest(credentials=name, post=post):
                    self.github.reset()
                    tfa.reset_mock()
                    self.github.get(ADVANCED, body=self.advanced if post == TRANSFER
                                    else self.pending)
                    self.github.get(ADVANCED, body=self.sudo_page)
                    self.github.get(ADVANCED, **NOT_FOUND)
                    self._suggestions()
                    self._transfer_page()
                    self.github.post(post, body=page)
                    self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
                    self._enterprise_app_page()
                    self.assertIs(self._transfer(gh=gh), True)
                    self.assertEqual(self._posts(), [post, SUDO])
                    self._credentials_only_in_confirmations('424242')
                    # The code, if any, went only to the one confirmation.
                    self.assertEqual(tfa.call_count, 0 if gh is self.gh else 1)

    def test_page_posting_back_variants_never_send_credentials_or_resend_post(self):
        # Defense in depth via HTML variants of the captured POST challenge:
        # 1) markers stripped -> not recognized as resubmitting or /sessions/sudo,
        #    so the ownership read decides without answering or sending credentials;
        # 2) markers stripped and action rewritten to /sessions/sudo -> recognized
        #    as CONFIRM_ACCESS, then refused by AccessConfirmer's field allowlist
        #    because _method and transfer_to are on the form, raising
        #    OutcomeUnknownError chained to LoginChallengeError with nothing sent.
        for post, action, page in (
            (TRANSFER, 'action="/organizations/test-org/settings/apps/test-app/transfer"',
             self.transfer_post_sudo_page),
            (ACCEPT, 'action="/enterprises/test-enterprise/settings/apps/transfers/1/accept"',
             self.accept_post_sudo_page),
        ):
            no_markers = _without_confirm_access_markers(page)
            rewritten = no_markers.replace(action, 'action="/sessions/sudo"')
            with self.subTest(post=post, variant='markers stripped'):
                self.github.reset()
                self.github.get(ADVANCED, body=self.advanced if post == TRANSFER else self.pending)
                self._suggestions()
                self._transfer_page()
                self.github.post(post, body=no_markers)
                with self.assertRaises(forms.VerificationError):
                    self._transfer()
                self.assertEqual(self._posts(), [post])
                self._credentials_only_in_confirmations()
            with self.subTest(post=post, variant='action rewritten to sudo'):
                self.github.reset()
                self.github.get(ADVANCED, body=self.advanced if post == TRANSFER else self.pending)
                self._suggestions()
                self._transfer_page()
                self.github.post(post, body=rewritten)
                with self.assertRaisesRegex(
                        forms.OutcomeUnknownError,
                        "fields that the captured page doesn't have") as ctx:
                    self._transfer()
                self.assertIs(type(ctx.exception.__cause__), api.LoginChallengeError)
                self.assertEqual(self._posts(), [post])
                self._credentials_only_in_confirmations()

    def test_post_answered_with_a_page_of_the_operation_is_not_the_page_posting_back(self):
        # GitHub's own pages whose forms post to the POST's action carry no
        # sudo_* input: the advanced page's transfer form answering the
        # transfer POST, and the transfer page's accept form answering the
        # accept POST, are classified by the ownership read, not restarted.
        self.github.post(TRANSFER, body=self.advanced)
        response = self.session.post(TRANSFER, data={}, allow_redirects=False, timeout=5)
        self.assertIs(
            confirm_access.classify_auth_page(response), confirm_access.AuthPage.NONE)
        self.github.post(ACCEPT, body=self.transfer_page)
        response = self.session.post(ACCEPT, data={}, allow_redirects=False, timeout=5)
        self.assertIs(
            confirm_access.classify_auth_page(response), confirm_access.AuthPage.NONE)
        self.github.reset()
        self._organization_owned()
        self._suggestions()
        self.github.post(TRANSFER, body=self.advanced)
        with self.assertRaisesRegex(forms.VerificationError, 'ownership organization'):
            self._transfer()
        self.assertEqual(self._sent(), [
            ('GET', ADVANCED), ('GET', SUGGESTIONS), ('POST', TRANSFER), ('GET', ADVANCED)])

    # Once a POST of the call may have taken effect, every failure to sign in
    # or confirm access raises OutcomeUnknownError chained to the
    # LoginChallengeError, and nothing more is submitted. LoginChallengeError
    # itself is raised only before any POST.

    def _assert_outcome_unknown_from_login_challenge(self, posts, cause_pattern='', gh=None):
        with self.assertRaises(forms.OutcomeUnknownError) as ctx:
            self._transfer(gh=gh)
        error = ctx.exception
        self.assertNotIsInstance(error, api.LoginChallengeError)
        self.assertIs(type(error.__cause__), api.LoginChallengeError)
        if cause_pattern:
            self.assertRegex(str(error.__cause__), cause_pattern)
        self.assertNotIn('No POST of this call was sent', str(error))
        self.assertNotIn(PASSWORD, str(error))
        self.assertEqual(self._posts(), posts)
        self._credentials_only_in_confirmations()
        return error

    def test_second_restart_raises_outcome_unknown_chained_to_login_challenge(self):
        # GitHub answers both the POST and the fresh POST after the restart
        # with its confirm access page, whose forms post back to the POST.
        # The restart's read isn't asked to confirm access.
        cause = ('^After the restart of the transfer of app \\[test-app\\], GitHub answered a '
                 'POST with its confirm access page, with forms that post back to the POST '
                 '\\(they were not answered\\): HTTP 200')
        for post, page in ((TRANSFER, self.transfer_post_sudo_page),
                           (ACCEPT, self.accept_post_sudo_page)):
            with self.subTest(post=post):
                self.github.reset()
                self.github.get(ADVANCED, body=self.advanced if post == TRANSFER else self.pending)
                self._suggestions()
                self._transfer_page()
                self.github.post(post, body=page)
                error = self._assert_outcome_unknown_from_login_challenge([post, post], cause)
                self.assertRegex(
                    str(error), '^A POST of this call may have taken effect, so whether the '
                    'transfer of app \\[test-app\\] happened is unknown; call again, after signing '
                    'in if needed: After the restart')
                self.assertTrue(error.summary.startswith('HTTP 200 at ' + post), error.summary)

    def test_second_confirmation_after_a_post_raises_outcome_unknown(self):
        # The confirmer answers one confirm access page per call, and
        # get_app_page one per GET; a second one needed after a POST is an
        # unknown outcome.
        def post_answered_again_after_the_restart():
            self.github.get(ADVANCED, body=self.advanced)
            self._suggestions()
            self.github.post(TRANSFER, status=302, headers={'Location': SUDO})
            self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
            return [TRANSFER, SUDO, TRANSFER], 'again in the same call'

        def restart_read():
            self.github.get(ADVANCED, body=self.advanced)
            self.github.get(ADVANCED, status=302, headers={'Location': SUDO})
            self._suggestions()
            self.github.post(TRANSFER, status=302, headers={'Location': SUDO})
            self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
            return [TRANSFER, SUDO], 'again in the same call'

        def verification_read_after_confirming_before_the_post():
            self.github.get(ADVANCED, status=302, headers={'Location': SUDO})
            self.github.get(ADVANCED, body=self.pending)
            self.github.get(ADVANCED, status=302, headers={'Location': SUDO})
            self._transfer_page()
            self._accept_redirects_to_enterprise_app()
            self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
            return [SUDO, ACCEPT], 'again in the same call'

        def same_read_again_right_after_its_confirmation():
            self.github.get(ADVANCED, body=self.pending)
            self.github.get(ADVANCED, body=self.sudo_page)
            self._transfer_page()
            self._accept_redirects_to_enterprise_app()
            self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
            return [ACCEPT, SUDO], 'right after a confirmation'

        for flow in (post_answered_again_after_the_restart, restart_read,
                     verification_read_after_confirming_before_the_post,
                     same_read_again_right_after_its_confirmation):
            with self.subTest(flow.__name__):
                self.github.reset()
                self.github.get(SUDO, body=self.sudo_page)
                posts, cause = flow()
                self._assert_outcome_unknown_from_login_challenge(posts, cause)
                self.assertLessEqual(self._posts().count(SUDO), 1)

    def test_rejected_confirmation_after_a_post_raises_outcome_unknown(self):
        # GitHub answered the transfer or accept POST with its confirm access
        # page, or showed it to the read that decides a POST's outcome, and
        # rejected the confirmation (or it couldn't be sent).
        token = '<input type="hidden" name="authenticity_token" value="FIXTURE_TOKEN" />'
        self.assertIn(token, self.sudo_page)
        extra_field = self.sudo_page.replace(
            token, token + '<input type="hidden" name="_method" value="put">')

        def on_transfer_post():
            self._organization_owned()
            self._suggestions()
            self.github.post(TRANSFER, status=302, headers={'Location': SUDO})
            return [TRANSFER]

        def on_accept_post():
            self.github.get(ADVANCED, body=self.pending)
            self._transfer_page()
            self.github.post(ACCEPT, status=302, headers={'Location': SUDO})
            return [ACCEPT]

        def on_verification_read():
            self.github.get(ADVANCED, body=self.pending)
            self.github.get(ADVANCED, status=302, headers={'Location': SUDO})
            self._transfer_page()
            self._accept_redirects_to_enterprise_app()
            return [ACCEPT]

        rejections = {
            'wrong password': (self.sudo_page, dict(body=_read(CONFIRM_ACCESS_WRONG_PASSWORD_HTML)),
                               'did not accept'),
            'the page again': (self.sudo_page,
                               dict(status=302, headers={'Location': '/sessions/sudo'}),
                               'redirected back to its confirm access page'),
            'sign-in page': (self.sudo_page,
                             dict(status=302, headers={'Location': BASE + '/login'}),
                             'sign-in page'),
            'a 2xx page': (self.sudo_page, dict(status=201, body='<title>Done</title>'),
                           'did not accept'),
            'another 4xx': (self.sudo_page, dict(status=422, body='<title>Error</title>'),
                            'client error'),
            'unknown form fields': (extra_field, None,
                                    "fields that the captured page doesn't have"),
            'off the origin': (
                self.sudo_page,
                dict(status=302, headers={'Location': 'https://other.example.com/organizations'}),
                'off the GitHub origin'),
        }
        for flow in (on_transfer_post, on_accept_post, on_verification_read):
            for name, (page, answer, cause) in rejections.items():
                with self.subTest(flow=flow.__name__, rejection=name):
                    self.github.reset()
                    posts = flow()
                    self.github.get(SUDO, body=page)
                    if answer is not None:
                        self.github.post(SUDO, **answer)
                        posts = posts + [SUDO]
                    error = self._assert_outcome_unknown_from_login_challenge(
                        posts, cause)
                    self.assertEqual(error.summary, error.__cause__.summary)
                    if name == 'wrong password':
                        self.assertEqual(error.errors, ['Incorrect password.'])

    def test_other_login_challenges_after_a_post_raise_outcome_unknown(self):
        login = dict(status=302, headers={'Location': BASE + '/login'})
        sudo_posting_back = self.transfer_post_sudo_page.replace(
            'action="/organizations/test-org/settings/apps/test-app/transfer"',
            'action="/organizations/test-org/settings/apps/test-app/advanced"')

        def transfer_post_redirected_to_sign_in():
            self._organization_owned()
            self._suggestions()
            self.github.post(TRANSFER, **login)
            return [TRANSFER], "redirected to GitHub's sign-in page"

        def accept_post_redirected_to_sign_in():
            self.github.get(ADVANCED, body=self.pending)
            self._transfer_page()
            self.github.post(ACCEPT, **login)
            return [ACCEPT], "redirected to GitHub's sign-in page"

        def verification_read_on_sign_in():
            self.github.get(ADVANCED, body=self.pending)
            self.github.get(ADVANCED, **login)
            self._transfer_page()
            self._accept_redirects_to_enterprise_app()
            return [ACCEPT], "^GET .*/advanced was answered with GitHub's sign-in page"

        def verification_read_answered_with_a_page_posting_back():
            self.github.get(ADVANCED, body=self.pending)
            self.github.get(ADVANCED, body=sudo_posting_back)
            self._transfer_page()
            self._accept_redirects_to_enterprise_app()
            return [ACCEPT], 'post back to the page asked for'

        def restart_read_on_sign_in():
            self.github.get(ADVANCED, body=self.advanced)
            self.github.get(ADVANCED, **login)
            self._suggestions()
            self.github.post(TRANSFER, status=302, headers={'Location': SUDO})
            self.github.get(SUDO, body=self.sudo_page)
            self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
            return [TRANSFER, SUDO], "^GET .*/advanced was answered with GitHub's sign-in page"

        def redirect_target_on_sign_in():
            self._organization_owned()
            self._suggestions()
            self.github.post(TRANSFER, status=302, headers={'Location': APP})
            self.github.get(APP, **login)
            return [TRANSFER], "^GET .*/test-app was answered with GitHub's sign-in page"

        def transfer_page_on_sign_in():
            self._organization_owned()
            self._suggestions()
            self._transfer_redirects_to_transfer_page()
            self._transfer_page(**login)
            return [TRANSFER], "^GET .*/transfers/1 was answered with GitHub's sign-in page"

        def suggestions_on_sign_in_after_a_restart():
            self._organization_owned()
            self.github.get(SUGGESTIONS, body=self.suggestions)
            self.github.get(SUGGESTIONS, **login)
            self.github.post(TRANSFER, status=302, headers={'Location': SUDO})
            self.github.get(SUDO, body=self.sudo_page)
            self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
            return [TRANSFER, SUDO], "^GET .*/transfer_suggestions was answered with GitHub's"

        for flow in (transfer_post_redirected_to_sign_in, accept_post_redirected_to_sign_in,
                     verification_read_on_sign_in,
                     verification_read_answered_with_a_page_posting_back,
                     restart_read_on_sign_in, redirect_target_on_sign_in, transfer_page_on_sign_in,
                     suggestions_on_sign_in_after_a_restart):
            with self.subTest(flow.__name__):
                self.github.reset()
                self.github.get(BASE + '/login', body='<title>Sign in</title>')
                posts, cause = flow()
                self._assert_outcome_unknown_from_login_challenge(posts, cause)

    def test_calling_again_after_sign_in_outcome_unknown_raises_login_challenge_before_any_post(
            self):
        # The accept POST was redirected to the sign-in page: unknown outcome.
        self.github.get(ADVANCED, body=self.pending)
        self._transfer_page()
        self.github.post(ACCEPT, status=302, headers={'Location': BASE + '/login'})
        self._assert_outcome_unknown_from_login_challenge([ACCEPT])
        # Calling again reads the state first; the session is still signed
        # out, so it raises LoginChallengeError and submits nothing.
        self.github.reset()
        self.github.get(ADVANCED, status=302, headers={'Location': BASE + '/login'})
        self.github.get(BASE + '/login', body='<title>Sign in</title>')
        with self.assertRaisesRegex(api.LoginChallengeError, 'calling again is safe') as ctx:
            self._transfer()
        self.assertNotIsInstance(ctx.exception, forms.OutcomeUnknownError)
        self._assert_no_post()

    def test_outcome_unknown_after_a_post_is_chained_to_the_original_login_challenge(self):
        # The cause is the confirmer's own exception, not a copy or a wrapper,
        # with its summary and errors; nothing is sent after it.
        def on_transfer_post():
            self._organization_owned()
            self._suggestions()
            self.github.post(TRANSFER, status=302, headers={'Location': SUDO})
            return [('GET', ADVANCED), ('GET', SUGGESTIONS), ('POST', TRANSFER)]

        def on_accept_post():
            self.github.get(ADVANCED, body=self.pending)
            self._transfer_page()
            self.github.post(ACCEPT, status=302, headers={'Location': SUDO})
            return [('GET', ADVANCED), ('GET', TRANSFER_PAGE), ('POST', ACCEPT)]

        def on_the_transfer_page_after_the_transfer_post():
            self._organization_owned()
            self._suggestions()
            self._transfer_redirects_to_transfer_page()
            self._transfer_page(body=self.sudo_page)
            return [('GET', ADVANCED), ('GET', SUGGESTIONS), ('POST', TRANSFER),
                    ('GET', TRANSFER_PAGE)]

        def on_the_verification_read():
            self.github.get(ADVANCED, body=self.pending)
            self.github.get(ADVANCED, body=self.sudo_page)
            self._transfer_page()
            self._accept_redirects_to_enterprise_app()
            return [('GET', ADVANCED), ('GET', TRANSFER_PAGE), ('POST', ACCEPT), ('GET', ADVANCED)]

        for flow in (on_transfer_post, on_accept_post,
                     on_the_transfer_page_after_the_transfer_post, on_the_verification_read):
            with self.subTest(flow.__name__):
                self.github.reset()
                original = api.LoginChallengeError(
                    'Could not confirm access: test', summary='SUMMARY', errors=['ERROR'])

                def refuse(response):
                    raise original

                sent = flow()
                transfer = app_transfer.AppTransfer(
                    self.session, BASE, 'test-org', 'test-app', 'test-enterprise', timeout=5,
                    confirm_access=refuse)
                with self.assertRaises(forms.OutcomeUnknownError) as ctx:
                    transfer.run()
                self.assertIs(ctx.exception.__cause__, original)
                self.assertEqual((ctx.exception.summary, ctx.exception.errors),
                                 ('SUMMARY', ['ERROR']))
                self.assertIn('Could not confirm access: test', str(ctx.exception))
                self.assertEqual(self._sent(), sent)

    def test_rate_limited_confirmation_is_outcome_unknown_after_a_post_only(self):
        # Before any POST: requests.HTTPError, as for any rate-limited read.
        self.github.get(ADVANCED, status=302, headers={'Location': SUDO})
        self.github.get(SUDO, body=self.sudo_page)
        self.github.post(SUDO, status=429)
        with self.assertRaises(requests.HTTPError) as ctx:
            self._transfer()
        self.assertNotIsInstance(ctx.exception, forms.OutcomeUnknownError)
        self.assertEqual(ctx.exception.response.status_code, 429)
        self.assertEqual(self._posts(), [SUDO])  # The confirmation only.
        # On the answer to the transfer or accept POST: the state read that
        # would decide doesn't happen, so the outcome is unknown, as for a
        # rate-limited read after a POST; the rate limit is the cause.
        for post in (TRANSFER, ACCEPT):
            with self.subTest(post=post):
                self.github.reset()
                if post == TRANSFER:
                    self._organization_owned()
                    self._suggestions()
                else:
                    self.github.get(ADVANCED, body=self.pending)
                    self._transfer_page()
                self.github.post(post, status=302, headers={'Location': SUDO})
                self.github.get(SUDO, body=self.sudo_page)
                self.github.post(SUDO, status=429)
                with self.assertRaisesRegex(forms.OutcomeUnknownError, 'unknown') as ctx:
                    self._transfer()
                self.assertIs(type(ctx.exception.__cause__), requests.HTTPError)
                self.assertEqual(ctx.exception.__cause__.response.status_code, 429)
                self.assertEqual(self._posts(), [post, SUDO])
        # The POST itself rate limited: GitHub didn't act on it, so
        # requests.HTTPError, as before.
        self.github.reset()
        self.github.get(ADVANCED, body=self.pending)
        self._transfer_page()
        self.github.post(ACCEPT, status=429)
        with self.assertRaises(requests.HTTPError) as ctx:
            self._transfer()
        self.assertNotIsInstance(ctx.exception, forms.OutcomeUnknownError)
        self.assertEqual(self._posts(), [ACCEPT])
