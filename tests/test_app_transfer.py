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

from unittest import TestCase

import requests

from github_nonpublic_api import api
from github_nonpublic_api import app_pages
from github_nonpublic_api import app_transfer
from github_nonpublic_api import forms
from tests.fakes import FakeGitHub
from tests.test_app_settings_pages import (
    APP_ENTERPRISE_SETTINGS_GENERAL_HTML, APP_SETTINGS_ADVANCED_HTML,
    APP_TRANSFER_PENDING_ADVANCED_HTML, APP_TRANSFER_SUGGESTIONS_HTML)
from tests.test_confirm_access import CONFIRM_ACCESS_ENTERPRISE_HTML

BASE = 'https://github.example.com'
APP = BASE + '/organizations/test-org/settings/apps/test-app'
ADVANCED = APP + '/advanced'
SUGGESTIONS = APP + '/transfer_suggestions'
ENTERPRISE_APP = BASE + '/enterprises/test-enterprise/settings/apps/test-app'
TRANSFER_PATH = '/enterprises/test-enterprise/settings/apps/transfers/1'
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
