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

"""Unit tests for detecting GitHub's confirm access (sudo) page."""

import glob
import os
from unittest import TestCase, mock

import requests

from github_nonpublic_api import api
from github_nonpublic_api import confirm_access
from github_nonpublic_api import forms
from tests.fakes import FakeGitHub

CONFIRM_ACCESS_HTML = os.path.join(os.path.dirname(__file__), 'confirm_access.html')
# The confirm access page GitHub renders in place of a guarded POST.
CONFIRM_ACCESS_POST_HTML = os.path.join(os.path.dirname(__file__), 'confirm_access_post.html')
# GitHub's answer to a confirmation with a wrong password.
CONFIRM_ACCESS_WRONG_PASSWORD_HTML = os.path.join(
    os.path.dirname(__file__), 'confirm_access_wrong_password.html')
# The confirm access page GitHub renders in place of an enterprise app page.
CONFIRM_ACCESS_ENTERPRISE_HTML = os.path.join(
    os.path.dirname(__file__), 'confirm_access_enterprise.html')

BASE = 'https://github.example.com'
SUDO = BASE + '/sessions/sudo'
ADVANCED = BASE + '/organizations/test-org/settings/apps/test-app/advanced'
TRANSFER = BASE + '/organizations/test-org/settings/apps/test-app/transfer'
ENTERPRISE_APP = BASE + '/enterprises/test-enterprise/settings/apps/test-app'
PASSWORD = 'PASSWORD-NOT-IN-MESSAGES'
# What the captured page's password form sends.
PASSWORD_FORM_DATA = [
    ('authenticity_token', 'FIXTURE_TOKEN'),
    ('id', 'test-app'),
    ('organization_id', 'test-org'),
    ('sudo_return_to', ADVANCED),
    ('credential_type', 'password'),
    ('sudo_password', PASSWORD),
]


def _fixture(path=CONFIRM_ACCESS_HTML):
    with open(path, encoding='utf-8') as fp:
        return fp.read()


def _cut(page, start_marker, end_marker):
    start = page.index(start_marker)
    end = page.index(end_marker, start) + len(end_marker)
    return page[:start] + page[end:]


def _without_code_form(page):
    """The page without its authenticator app form."""
    return _cut(page, '<div data-target="sudo-credential-options.totpAppContainer"', '</form></div>')


def _without_noscript_password_form(page):
    """The page as a browser running its script shows it at first: the
    password form is hidden until the user asks for it."""
    return _cut(page, '\n    <noscript>', '</noscript>')


def _without_password_forms(page):
    """The page without its hidden password form and its <noscript> one."""
    page = _without_noscript_password_form(page)
    return _cut(page, '<div data-target="sudo-credential-options.passwordContainer" hidden>',
                '</form></div>')


def _with_code_input(page, name, autocomplete):
    """The page with its authenticator app input renamed, and its
    autocomplete attribute replaced."""
    attributes = ('name="sudo_app_otp" id="app_totp" value="" '
                  'aria-labelledby="session-otp-input-label" '
                  'aria-describedby="session-otp-input-description" autocomplete="off"')
    assert page.count(attributes) == 1
    return page.replace(attributes, f'name="{name}" id="app_totp" autocomplete="{autocomplete}"')


def _post_page():
    return _fixture(CONFIRM_ACCESS_POST_HTML)


def _without_confirm_access_markers(page):
    """`page` without the confirm access page's title, <div id="sudo"> and
    <sudo-credential-options> element."""
    for marker in ('<title>Confirm access</title>', 'id="sudo"', '<sudo-credential-options',
                   '</sudo-credential-options>'):
        assert marker in page, marker
    return (page.replace('<title>Confirm access</title>', '<title>Settings</title>')
            .replace('id="sudo"', 'id="settings"')
            .replace('<sudo-credential-options', '<div')
            .replace('</sudo-credential-options>', '</div>'))


class ConfirmAccessDetectionTest(TestCase):

    def setUp(self):
        self.github = FakeGitHub(self)
        self.session = requests.Session()
        self.page = _fixture()

    def _get(self, url, **kwargs):
        return self.session.get(url, timeout=5, **kwargs)

    def test_api_reexports_login_challenge_error(self):
        self.assertIs(api.LoginChallengeError, confirm_access.LoginChallengeError)
        self.assertIs(api._is_login_page, confirm_access.is_login_url)

    def test_confirm_access_page_recognized_by_final_url(self):
        self.github.get(ADVANCED, status=302, headers={'Location': SUDO + '?return_to=x'})
        self.github.get(SUDO, body='<title>Confirm access</title>')
        self.assertIs(
            confirm_access.classify_auth_page(self._get(ADVANCED)),
            confirm_access.AuthPage.CONFIRM_ACCESS,
        )

    def test_confirm_access_page_recognized_by_unfollowed_redirect(self):
        cases = (
            ('relative 302', 'POST', TRANSFER, 302, '/sessions/sudo?return_to=%2Fsettings'),
            ('absolute 303', 'GET', ADVANCED, 303, SUDO),
        )
        for name, method, url, status, location in cases:
            with self.subTest(name):
                self.github.reset()
                self.github.add(method, url, status=status, headers={'Location': location})
                response = self.session.request(
                    method, url, allow_redirects=False, timeout=5)
                self.assertIs(
                    confirm_access.classify_auth_page(response),
                    confirm_access.AuthPage.CONFIRM_ACCESS,
                )

    def test_confirm_access_page_recognized_by_in_place_form(self):
        for name, body in (
            ('captured page', self.page),
            ('code form only', _without_password_forms(self.page)),
        ):
            with self.subTest(name):
                self.github.reset()
                self.github.get(ADVANCED, body=body)
                self.assertIs(
                    confirm_access.classify_auth_page(self._get(ADVANCED)),
                    confirm_access.AuthPage.CONFIRM_ACCESS,
                )

    def test_pages_that_are_not_the_confirm_access_page(self):
        cases = {
            # Another host's /sessions/sudo.
            'off-host redirect': (302, {'Location': 'https://other.example.com/sessions/sudo'}, ''),
            'other redirect': (302, {'Location': ADVANCED}, ''),
            'redirect without location': (302, {}, ''),
            'redirect with blank location': (302, {'Location': '   '}, ''),
            # A confirm access form hidden on the page, or posting elsewhere.
            'only hidden password form': (
                200, {}, _without_code_form(_without_noscript_password_form(self.page))),
            'hidden form': (200, {}, f'<div hidden>{self.page}</div>'),
            'closed dialog': (200, {}, f'<dialog>{self.page}</dialog>'),
            'closed details': (200, {}, f'<details><summary>More</summary>{self.page}</details>'),
            'display none': (200, {}, f'<div style="color: red; display:none">{self.page}</div>'),
            'display none important': (200, {}, f'<div style="DISPLAY: none !important">{self.page}'
                                                '</div>'),
            # An http form on an https host is not on the GitHub origin.
            'http action': (200, {}, self.page.replace(
                'action="https://github.example.com/sessions/sudo"',
                'action="http://github.example.com/sessions/sudo"')),
            'http redirect': (302, {'Location': 'http://github.example.com/sessions/sudo'}, ''),
            'other action': (200, {}, self.page.replace('/sessions/sudo', '/sessions/other')),
            'off-host action': (200, {}, self.page.replace(
                'action="https://github.example.com/sessions/sudo"',
                'action="https://other.example.com/sessions/sudo"')),
            'get form': (200, {}, self.page.replace('method="post"', 'method="get"')),
            'modal link only': (200, {}, '<link rel="sudo-modal" href="/sessions/sudo_modal">'),
        }
        for name, (status, headers, body) in cases.items():
            with self.subTest(name):
                self.github.reset()
                self.github.get(ADVANCED, status=status, headers=headers, body=body)
                response = self._get(ADVANCED, allow_redirects=False)
                self.assertIs(
                    confirm_access.classify_auth_page(response),
                    confirm_access.AuthPage.NONE,
                )

    def test_confirm_access_page_in_open_details_or_summary_is_recognized(self):
        for name, body in {
                'open details': f'<details open><summary>More</summary>{self.page}</details>',
                'displayed': f'<div style="display: block">{self.page}</div>',
        }.items():
            with self.subTest(name):
                self.github.reset()
                self.github.get(ADVANCED, body=body)
                self.assertIs(
                    confirm_access.classify_auth_page(self._get(ADVANCED)),
                    confirm_access.AuthPage.CONFIRM_ACCESS,
                )

    def test_captured_pages_are_not_confirm_access_pages(self):
        # Every captured page links the confirm access modal; none is the page.
        fixtures = glob.glob(os.path.join(os.path.dirname(__file__), '*.html'))
        fixtures.remove(CONFIRM_ACCESS_HTML)
        fixtures.remove(CONFIRM_ACCESS_ENTERPRISE_HTML)
        # GitHub's answer to a wrong password is the page again.
        fixtures.remove(CONFIRM_ACCESS_WRONG_PASSWORD_HTML)
        self.assertTrue(fixtures)
        for path in fixtures:
            with self.subTest(os.path.basename(path)):
                with open(path, encoding='utf-8') as fp:
                    self.github.reset()
                    self.github.get(ADVANCED, body=fp.read())
                self.assertIs(
                    confirm_access.classify_auth_page(self._get(ADVANCED)),
                    confirm_access.AuthPage.NONE,
                )

    def test_sign_in_page_and_redirects_classify_as_login(self):
        sign_in = ('<title>Sign in</title><form action="/session" method="post">'
                   '<input name="login"><input type="password" name="password">'
                   '<button>Sign in</button></form>')
        self.github.get(ADVANCED, status=302, headers={'Location': BASE + '/login?return_to=x'})
        self.github.get(BASE + '/login', body=sign_in)
        response = self._get(ADVANCED)
        self.assertIs(confirm_access.classify_auth_page(response), confirm_access.AuthPage.LOGIN)
        self.assertTrue(confirm_access.is_login_url(response.url))
        for path in ('/login', '/sessions/two-factor', '/session', '/sessions/sudo_modal'):
            with self.subTest(path):
                self.github.reset()
                self.github.get(ADVANCED, status=302, headers={'Location': BASE + path})
                self.assertIs(
                    confirm_access.classify_auth_page(self._get(ADVANCED, allow_redirects=False)),
                    confirm_access.AuthPage.LOGIN,
                )
        # Off-origin redirect to /login is not a GitHub sign-in redirect.
        for target in ('https://other.example.com/login', 'http://github.example.com/login'):
            with self.subTest(target):
                self.github.reset()
                self.github.get(ADVANCED, status=302, headers={'Location': target})
                self.assertIs(
                    confirm_access.classify_auth_page(self._get(ADVANCED, allow_redirects=False)),
                    confirm_access.AuthPage.NONE,
                )

    def test_3xx_redirect_checks_location_only_without_falling_through_or_parsing_body(self):
        # A 302 away from /sessions/sudo must not fall through to response.url,
        # and a 302 whose body contains a resubmitting form must not parse it.
        cases = (
            ('sudo to advanced', SUDO, {'Location': ADVANCED}, self.page),
            ('transfer to advanced', TRANSFER, {'Location': ADVANCED}, _post_page()),
            ('sudo missing location', SUDO, {}, self.page),
            ('sudo blank location', SUDO, {'Location': '   '}, self.page),
            ('sudo off-origin location', SUDO,
             {'Location': 'https://other.example.com/sessions/sudo'}, self.page),
        )
        for name, url, headers, body in cases:
            with self.subTest(name):
                self.github.reset()
                self.github.post(url, status=302, headers=headers, body=body)
                response = self.session.post(url, data={}, allow_redirects=False, timeout=5)
                with mock.patch.object(forms, 'parse_page', wraps=forms.parse_page) as parse_page:
                    self.assertIs(
                        confirm_access.classify_auth_page(response), confirm_access.AuthPage.NONE)
                    parse_page.assert_not_called()

    def test_non_3xx_parses_body_at_most_once(self):
        for name, url, body, expected, expected_parses in (
            ('sudo url', SUDO, self.page, confirm_access.AuthPage.CONFIRM_ACCESS, 0),
            ('login url', BASE + '/login', '<title>Sign in</title>',
             confirm_access.AuthPage.LOGIN, 0),
            ('ordinary page', ADVANCED, '<title>Settings</title>',
             confirm_access.AuthPage.NONE, 1),
            ('in-place sudo', ADVANCED, self.page, confirm_access.AuthPage.CONFIRM_ACCESS, 1),
            ('resubmitting', TRANSFER, _post_page(),
             confirm_access.AuthPage.RESUBMITTING_CONFIRM_ACCESS, 1),
        ):
            with self.subTest(name):
                self.github.reset()
                self.github.get(url, body=body)
                response = self._get(url)
                with mock.patch.object(forms, 'parse_page', wraps=forms.parse_page) as parse_page:
                    self.assertIs(confirm_access.classify_auth_page(response), expected)
                    self.assertEqual(parse_page.call_count, expected_parses)

    def test_page_with_both_kinds_of_forms_classifies_as_resubmitting(self):
        resubmitting = ('<form method="post" action="/organizations/test-org/settings/apps/'
                        'test-app/advanced"><input type="hidden" name="_method" value="put">'
                        '<input type="password" name="sudo_password"></form>')
        page = self.page.replace('</main>', resubmitting + '</main>')
        self.github.get(ADVANCED, body=page)
        response = self._get(ADVANCED)
        self.assertIs(
            confirm_access.classify_auth_page(response),
            confirm_access.AuthPage.RESUBMITTING_CONFIRM_ACCESS,
        )

    def test_non_3xx_error_and_retryable_statuses_classify_as_none(self):
        statuses = (
            ('404', 404, {}),
            ('500', 500, {}),
            ('501', 501, {}),
            ('429', 429, {}),
            ('retryable 403', 403, {'Retry-After': '60'}),
        )
        targets = (
            ('sudo url', SUDO, self.page),
            ('login url', BASE + '/login', '<title>Sign in</title>'),
            ('in-place sudo body', ADVANCED, self.page),
            ('in-place resubmitting body', TRANSFER, _post_page()),
        )
        for status_name, status, headers in statuses:
            for target_name, url, body in targets:
                with self.subTest(status=status_name, target=target_name):
                    self.github.reset()
                    self.github.get(url, status=status, headers=headers, body=body)
                    response = self._get(url)
                    with mock.patch.object(forms, 'parse_page', wraps=forms.parse_page) as parse_page:
                        self.assertIs(
                            confirm_access.classify_auth_page(response),
                            confirm_access.AuthPage.NONE,
                        )
                        parse_page.assert_not_called()

    def test_non_rate_limit_403_still_classifies_auth_pages(self):
        cases = (
            ('sudo url', SUDO, self.page, confirm_access.AuthPage.CONFIRM_ACCESS),
            ('in-place sudo', ADVANCED, self.page, confirm_access.AuthPage.CONFIRM_ACCESS),
            ('in-place resubmitting', TRANSFER, _post_page(),
             confirm_access.AuthPage.RESUBMITTING_CONFIRM_ACCESS),
            ('login url', BASE + '/login', '<title>Sign in</title>', confirm_access.AuthPage.LOGIN),
        )
        for name, url, body, expected in cases:
            with self.subTest(name):
                self.github.reset()
                self.github.get(url, status=403, body=body)
                self.assertIs(confirm_access.classify_auth_page(self._get(url)), expected)

    def test_non_text_input_types_named_sudo_app_otp_are_not_code_fields(self):
        for input_type in ('submit', 'button', 'file', 'reset', 'image', 'hidden', 'password',
                           'checkbox', 'radio'):
            with self.subTest(input_type=input_type):
                doc = forms.parse_page(
                    f'<form method="post" action="/sessions/sudo">'
                    f'<input type="{input_type}" name="sudo_app_otp"></form>')
                form = doc.find('.//form')
                self.assertEqual(confirm_access._form_credential_fields(doc, form)[1], [])

    def test_code_input_with_another_name_is_not_recognized_in_place(self):
        page = _without_password_forms(self.page)
        for name, autocomplete in (('otp', 'off'), ('app_otp', 'off'), ('sms_otp', 'off'),
                                   ('SUDO_APP_OTP', 'off'),
                                   ('verification_code', 'one-time-code')):
            with self.subTest(name=name, autocomplete=autocomplete):
                self.github.reset()
                self.github.get(ADVANCED, body=_with_code_input(page, name, autocomplete))
                self.assertIs(
                    confirm_access.classify_auth_page(self._get(ADVANCED)),
                    confirm_access.AuthPage.NONE,
                )

    def test_confirm_access_form_shape(self):
        # Pins the captured page's forms and fields. Of its three forms, the
        # authenticator app form and the <noscript> password form are
        # visible to a client without script; the other password form is
        # hidden until page script shows it.
        doc = forms.parse_page(self.page)
        self.assertEqual(len(doc.findall('.//form')), 3)
        found = confirm_access._confirm_access_forms(doc, ADVANCED)
        self.assertEqual(len(found), 2)
        code_form, password_form = found
        self.assertEqual(
            confirm_access._form_credential_fields(doc, code_form), ([], ['sudo_app_otp']))
        self.assertEqual(
            confirm_access._form_credential_fields(doc, password_form), (['sudo_password'], []))
        self.assertEqual([n for n, _ in forms.browser_form_data(doc, code_form)],
                         ['authenticity_token', 'id', 'organization_id', 'sudo_return_to',
                          'sudo_app_otp'])
        self.assertEqual(forms.browser_form_data(doc, password_form, values={
            'sudo_password': PASSWORD}), PASSWORD_FORM_DATA)


class EnterpriseConfirmAccessDetectionTest(TestCase):
    """The confirm access page that GitHub renders in place of an
    enterprise-owned app's page, whose forms carry the enterprise's slug
    instead of an organization_id."""

    def setUp(self):
        self.github = FakeGitHub(self)
        self.session = requests.Session()
        self.page = _fixture(CONFIRM_ACCESS_ENTERPRISE_HTML)

    def test_enterprise_fixture_shape(self):
        # Pins the captured page's forms and fields: the same three forms as
        # the page in place of an organization app's page, with slug in
        # place of organization_id.
        doc = forms.parse_page(self.page)
        self.assertEqual(len(doc.findall('.//form')), 3)
        found = confirm_access._confirm_access_forms(doc, ENTERPRISE_APP)
        self.assertEqual(len(found), 2)
        code_form, password_form = found
        self.assertEqual(
            confirm_access._form_credential_fields(doc, code_form), ([], ['sudo_app_otp']))
        self.assertEqual(
            confirm_access._form_credential_fields(doc, password_form), (['sudo_password'], []))
        self.assertEqual(forms.browser_form_data(doc, code_form), [
            ('authenticity_token', 'FIXTURE_TOKEN'), ('id', 'test-app'),
            ('slug', 'test-enterprise'), ('sudo_return_to', ENTERPRISE_APP),
            ('sudo_app_otp', '')])
        self.assertEqual(forms.browser_form_data(doc, password_form), [
            ('authenticity_token', 'FIXTURE_TOKEN'), ('id', 'test-app'),
            ('slug', 'test-enterprise'), ('sudo_return_to', ENTERPRISE_APP),
            ('credential_type', 'password'), ('sudo_password', '')])
        for form in doc.findall('.//form'):
            self.assertEqual(forms.action_url(form, ENTERPRISE_APP), SUDO)

    def test_recognized_in_place_of_the_enterprise_app_page(self):
        self.github.get(ENTERPRISE_APP, body=self.page)
        response = self.session.get(ENTERPRISE_APP, timeout=5)
        self.assertEqual((response.status_code, response.url, response.history),
                         (200, ENTERPRISE_APP, []))
        self.assertIs(
            confirm_access.classify_auth_page(response),
            confirm_access.AuthPage.CONFIRM_ACCESS,
        )


class ResubmittingConfirmAccessDetectionTest(TestCase):
    """The confirm access page that GitHub renders in place of a guarded
    POST, whose forms post back to that POST's action."""

    def setUp(self):
        self.github = FakeGitHub(self)
        self.session = requests.Session()
        self.page = _post_page()

    def _post(self, url=TRANSFER, **answer):
        self.github.post(url, **answer)
        return self.session.post(url, data={'_method': 'put', 'transfer_to': 'Business/0'},
                                 allow_redirects=False, timeout=5)

    def test_post_fixture_shape(self):
        # Pins the captured page's forms: all three post back to the
        # transfer action with the POST's fields, and none to /sessions/sudo.
        doc = forms.parse_page(self.page)
        all_forms = doc.findall('.//form')
        self.assertEqual(len(all_forms), 3)
        self.assertEqual({forms.action_url(f, TRANSFER) for f in all_forms}, {TRANSFER})
        self.assertEqual(confirm_access._confirm_access_forms(doc, TRANSFER), [])
        self.assertEqual(confirm_access._resubmitting_confirm_access_forms(doc, TRANSFER), all_forms)
        code_form, password_form, noscript_password_form = all_forms
        self.assertEqual(forms.browser_form_data(doc, code_form), [
            ('_method', 'put'), ('authenticity_token', 'FIXTURE_TOKEN'), ('id', 'test-app'),
            ('organization_id', 'test-org'), ('transfer_to', 'Business/0'), ('sudo_app_otp', '')])
        for form in (password_form, noscript_password_form):
            self.assertEqual(forms.browser_form_data(doc, form), [
                ('_method', 'put'), ('authenticity_token', 'FIXTURE_TOKEN'), ('id', 'test-app'),
                ('organization_id', 'test-org'), ('transfer_to', 'Business/0'),
                ('credential_type', 'password'), ('sudo_password', '')])
        for form in all_forms:
            names = {n for n, _ in forms.browser_form_data(doc, form)}
            self.assertNotIn('sudo_return_to', names)
            # The POST's own fields, which the confirmer never submits.
            self.assertEqual(
                names
                - confirm_access._CONFIRM_ACCESS_FORM_FIELDS
                - confirm_access._CONFIRM_ACCESS_CREDENTIAL_FIELDS,
                {'_method', 'transfer_to'})

    def test_recognized_in_place_of_the_post(self):
        response = self._post(body=self.page)
        self.assertEqual((response.status_code, response.url), (200, TRANSFER))
        self.assertIs(
            confirm_access.classify_auth_page(response),
            confirm_access.AuthPage.RESUBMITTING_CONFIRM_ACCESS,
        )

    def test_recognized_with_any_one_form_or_marker(self):
        doc_pages = {
            'code form only': _without_password_forms(self.page),
            'password forms only': _without_code_form(self.page),
            'title only': self.page.replace('id="sudo"', 'id="settings"').replace(
                '<sudo-credential-options', '<div').replace('</sudo-credential-options>', '</div>'),
            'div#sudo only': self.page.replace('<title>Confirm access</title>', '<title>x</title>')
            .replace('<sudo-credential-options', '<div')
            .replace('</sudo-credential-options>', '</div>'),
            'credential options only': self.page.replace(
                '<title>Confirm access</title>', '<title>x</title>').replace('id="sudo"', 'id="x"'),
            # Forms hidden from a browser still post back.
            'hidden forms': self.page.replace(
                '<div data-target="sudo-credential-options.totpAppContainer" >',
                '<div data-target="sudo-credential-options.totpAppContainer" hidden>'),
            'mixed case action': self.page.replace(
                'action="/organizations/test-org/settings/apps/test-app/transfer"',
                'action="/Organizations/Test-Org/settings/apps/test-app/transfer/"'),
            'absolute action': self.page.replace(
                'action="/organizations/test-org/settings/apps/test-app/transfer"',
                f'action="{TRANSFER}?x=1"'),
            'no action': self.page.replace(
                'action="/organizations/test-org/settings/apps/test-app/transfer"', ''),
        }
        for name, page in doc_pages.items():
            with self.subTest(name):
                self.github.reset()
                self.assertIs(
                    confirm_access.classify_auth_page(self._post(body=page)),
                    confirm_access.AuthPage.RESUBMITTING_CONFIRM_ACCESS,
                )

    def test_pages_that_are_not_the_resubmitting_page(self):
        confirm_page = _fixture()
        wrong_password = _fixture(CONFIRM_ACCESS_WRONG_PASSWORD_HTML)
        cases = {
            # Its forms post to the transfer action, not back to this URL.
            'at another URL': (ADVANCED, dict(body=self.page)),
            # A redirect's body isn't rendered.
            'redirect': (TRANSFER, dict(status=302, headers={'Location': ADVANCED}, body=self.page)),
            'no confirm access markers': (TRANSFER, dict(
                body=_without_confirm_access_markers(self.page))),
            'no sudo fields': (TRANSFER, dict(body=self.page.replace(
                'name="sudo_password"', 'name="password"').replace(
                'name="sudo_app_otp"', 'name="otp"'))),
            'get forms': (TRANSFER, dict(body=self.page.replace('method="post"', 'method="get"'))),
            'off-host action': (TRANSFER, dict(body=self.page.replace(
                'action="/organizations/', 'action="https://other.example.com/organizations/'))),
            'http action': (TRANSFER, dict(body=self.page.replace(
                'action="/organizations/', 'action="http://github.example.com/organizations/'))),
            'other action': (TRANSFER, dict(body=self.page.replace('/test-app/transfer"',
                                                                   '/test-app/other"'))),
            # The page that posts to /sessions/sudo, at its own path, at the
            # guarded URL, or as GitHub's answer to a wrong password.
            'confirm access page at its path': (SUDO, dict(body=confirm_page)),
            'confirm access page in place': (ADVANCED, dict(body=confirm_page)),
            'confirm access page in place of a POST': (TRANSFER, dict(body=confirm_page)),
            'wrong password answer': (SUDO, dict(body=wrong_password)),
            'wrong password answer with absolute actions': (SUDO, dict(body=wrong_password.replace(
                'action="/sessions/sudo"', f'action="{SUDO}"'))),
        }
        for name, (url, answer) in cases.items():
            with self.subTest(name):
                self.github.reset()
                self.assertIsNot(
                    confirm_access.classify_auth_page(self._post(url, **answer)),
                    confirm_access.AuthPage.RESUBMITTING_CONFIRM_ACCESS,
                )

    def test_captured_pages_are_not_resubmitting_pages(self):
        # No other captured page has a form that posts back to its own URL
        # with a sudo_* input, at any URL its own forms post to (such as an
        # app's advanced page at its transfer form's action).
        fixtures = glob.glob(os.path.join(os.path.dirname(__file__), '*.html'))
        fixtures.remove(CONFIRM_ACCESS_POST_HTML)
        self.assertTrue(fixtures)
        for path in fixtures:
            page = _fixture(path)
            doc = forms.parse_page(page)
            urls = {ADVANCED, TRANSFER, SUDO} | {
                forms.action_url(f, ADVANCED) for f in doc.findall('.//form')}
            for url in sorted(urls):
                with self.subTest(fixture=os.path.basename(path), url=url):
                    self.assertEqual(confirm_access._resubmitting_confirm_access_forms(doc, url), [])


class WrongPasswordAnswerDetectionTest(TestCase):
    """GitHub's captured answer to a confirmation with a wrong password."""

    def setUp(self):
        self.github = FakeGitHub(self)
        self.session = requests.Session()
        self.page = _fixture(CONFIRM_ACCESS_WRONG_PASSWORD_HTML)

    def test_wrong_password_answer_is_the_confirm_access_page(self):
        self.github.post(SUDO, body=self.page)
        response = self.session.post(SUDO, data={}, allow_redirects=False, timeout=5)
        self.assertIs(
            confirm_access.classify_auth_page(response),
            confirm_access.AuthPage.CONFIRM_ACCESS,
        )
        doc = forms.parse_page(self.page)
        self.assertEqual(len(doc.findall('.//form')), 3)
        self.assertEqual({forms.action_url(f, SUDO) for f in doc.findall('.//form')}, {SUDO})
        self.assertEqual(forms.page_errors(self.page), ['Incorrect password.'])
