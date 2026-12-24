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

"""Unit tests for detecting and answering GitHub's confirm access (sudo) page."""

import glob
import os
from unittest import TestCase, mock
from urllib.parse import parse_qsl

import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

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
CODE = '424242'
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


def _with_password_form_shown(page):
    """The page with its password form shown outside <noscript> too, as
    page script shows it."""
    container = '<div data-target="sudo-credential-options.passwordContainer" hidden>'
    assert page.count(container) == 1
    return page.replace(container, '<div data-target="sudo-credential-options.passwordContainer">')


class _AdapterTimeout(requests.ReadTimeout):
    """A transport adapter's own timeout, which takes more than a message."""

    def __init__(self, url, *, elapsed):
        super().__init__(f'{url} timed out after {elapsed}s')


def _with_flash_error(page, message):
    container = '<div id="js-flash-container" class="flash-container" data-turbo-replace>'
    assert page.count(container) == 1
    return page.replace(
        container, f'{container}<div class="flash flash-full flash-error">{message}</div>')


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


class ConfirmAccessConfirmerTest(TestCase):

    def setUp(self):
        self.github = FakeGitHub(self)
        self.session = requests.Session()
        self.tfa = mock.Mock(return_value=CODE)
        self.gh = api.Api(username='test-user', password=PASSWORD, tfa_callback=self.tfa,
                          session=self.session, base_url=BASE)
        self.page = _fixture()

    def _get(self, url, **kwargs):
        return self.session.get(url, timeout=5, **kwargs)

    def _redirect_to_sudo(self):
        """A POST to the transfer form answered with a redirect to the
        confirm access page, unfollowed as operations send POSTs."""
        self.github.post(TRANSFER, status=302,
                         headers={'Location': '/sessions/sudo?return_to=%2Fsettings'})
        return self.session.post(TRANSFER, data={}, allow_redirects=False, timeout=5)

    def _methods_and_urls(self):
        return [(r.method, r.url.split('?')[0]) for r in self.github.requests]

    def _record_session_answers(self):
        answers = []
        send = self.session.request

        def request(*args, **kwargs):
            answers.append(send(*args, **kwargs))
            return answers[-1]

        self.session.request = request
        return answers

    def test_api_keeps_credentials_without_signing_in_when_session_given(self):
        self.assertEqual(self.github.requests, [])
        # The confirm access page never asks for the username.
        self.assertFalse(hasattr(self.gh, '_username'))
        self.assertEqual(self.gh._password, PASSWORD)
        self.assertIs(self.gh._tfa_callback, self.tfa)
        self.assertIs(self.gh._session, self.session)

    def test_confirm_access_submits_password_once(self):
        self.github.get(SUDO, body=self.page)
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        confirm = self.gh._access_confirmer(timeout=7)
        confirm(self._redirect_to_sudo())
        self.assertEqual(self._methods_and_urls(), [
            ('POST', TRANSFER), ('GET', SUDO), ('POST', SUDO)])
        self.assertEqual(parse_qsl(self.github.requests[2].body), PASSWORD_FORM_DATA)
        self.assertEqual(self.github.timeouts[1:], [7, 7])
        # The redirect after the confirmation isn't followed.
        self.assertEqual(len(self.github.requests), 3)
        self.tfa.assert_not_called()

    def test_select_form_walks_enabled_controls_once_per_candidate_form(self):
        # The captured page has 2 visible /sessions/sudo forms (code +
        # <noscript> password); _select_form inspects each form's controls once.
        doc = forms.parse_page(self.page)
        confirm = self.gh._access_confirmer(timeout=7)
        with mock.patch.object(
            forms, 'enabled_controls', wraps=forms.enabled_controls
        ) as enabled_controls:
            _, field, uses_code = confirm._select_form(
                doc, ADVANCED, lambda p: api.LoginChallengeError(p))
        self.assertEqual((field, uses_code), ('sudo_password', False))
        self.assertEqual(enabled_controls.call_count, 2)

    def test_confirm_access_page_rendered_in_place_on_a_get_is_answered_without_a_get(self):
        # GitHub answers the GET of a guarded page with a 200 at that URL,
        # carrying the confirm access page instead of the page asked for.
        self.github.get(ADVANCED, body=self.page)
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        page = self._get(ADVANCED)
        self.assertEqual((page.status_code, page.url, page.history), (200, ADVANCED, []))
        self.assertIs(
            confirm_access.classify_auth_page(page), confirm_access.AuthPage.CONFIRM_ACCESS)
        self.gh._access_confirmer(timeout=7)(page)
        self.assertEqual(self._methods_and_urls(), [('GET', ADVANCED), ('POST', SUDO)])
        # The password form, not the authenticator app form, is submitted.
        self.assertEqual(parse_qsl(self.github.requests[1].body), PASSWORD_FORM_DATA)
        self.tfa.assert_not_called()

    def test_confirm_access_uses_tfa_callback_when_only_code_form_is_shown(self):
        # Without the <noscript> password form, the only password form is
        # hidden until page script shows it, so the code form is answered.
        for name, page in {
                'password form hidden': _without_noscript_password_form(self.page),
                'no password form': _without_password_forms(self.page),
        }.items():
            with self.subTest(name):
                self.github.reset()
                self.tfa.reset_mock()
                self.github.get(SUDO, body=page)
                self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
                self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
                self.tfa.assert_called_once_with()
                self.assertEqual(parse_qsl(self.github.requests[2].body), [
                    ('authenticity_token', 'FIXTURE_TOKEN'),
                    ('id', 'test-app'),
                    ('organization_id', 'test-org'),
                    ('sudo_return_to', ADVANCED),
                    ('sudo_app_otp', CODE),
                ])
                self.assertNotIn(PASSWORD, self.github.requests[2].body)

    def test_password_input_named_sudo_app_otp_uses_password_not_tfa_callback(self):
        # Form selection determines password vs code from the input type, not
        # the field name, so a password input named sudo_app_otp submits the
        # password and never calls tfa_callback.
        page = _without_code_form(self.page).replace('name="sudo_password"', 'name="sudo_app_otp"')
        self.github.get(SUDO, body=page)
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
        self.tfa.assert_not_called()
        self.assertEqual(parse_qsl(self.github.requests[2].body), [
            ('authenticity_token', 'FIXTURE_TOKEN'),
            ('id', 'test-app'),
            ('organization_id', 'test-org'),
            ('sudo_return_to', ADVANCED),
            ('credential_type', 'password'),
            ('sudo_app_otp', PASSWORD),
        ])

    def test_code_input_with_another_name_is_not_answered(self):
        # Only the captured name, sudo_app_otp, takes a code. Without a
        # password form, a page whose code input has any other name (or
        # only an autocomplete="one-time-code" hint) is not answered: no code
        # is asked for and nothing is sent.
        page = _without_password_forms(self.page)
        for name, autocomplete in (('otp', 'off'), ('app_otp', 'off'), ('sms_otp', 'off'),
                                   ('SUDO_APP_OTP', 'off'),
                                   ('verification_code', 'one-time-code')):
            with self.subTest(name=name, autocomplete=autocomplete):
                self.github.reset()
                self.tfa.reset_mock()
                body = _with_code_input(page, name, autocomplete)
                # Rendered in place: refused without sending anything.
                self.github.get(ADVANCED, body=body)
                response = self._get(ADVANCED)
                with self.assertRaisesRegex(api.LoginChallengeError, 'no confirm access form'):
                    self.gh._access_confirmer(timeout=7)(response)
                self.assertEqual(self._methods_and_urls(), [('GET', ADVANCED)])
                # Reached by a redirect: the page is opened, but not answered.
                self.github.get(SUDO, body=body)
                with self.assertRaisesRegex(api.LoginChallengeError, 'no confirm access form'):
                    self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
                self.assertEqual(self._methods_and_urls(), [
                    ('GET', ADVANCED), ('POST', TRANSFER), ('GET', SUDO)])
                self.tfa.assert_not_called()

    def test_same_password_form_shown_twice_is_answered_once(self):
        # Page script shows the password form that is also in <noscript>.
        # The copies' tokens may differ; the first copy is submitted.
        shown = _with_password_form_shown(self.page)
        start = shown.index('sudo-credential-options.passwordContainer')
        other_token = shown[:start] + shown[start:].replace('FIXTURE_TOKEN', 'OTHER_TOKEN', 1)
        for name, page, token in (('same token', shown, 'FIXTURE_TOKEN'),
                                  ('other token', other_token, 'OTHER_TOKEN')):
            with self.subTest(name):
                self.github.reset()
                self.github.get(ADVANCED, body=page)
                self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
                response = self._get(ADVANCED)
                self.assertEqual(
                    len(confirm_access._confirm_access_forms(forms.parse_page(page), ADVANCED)), 3)
                self.gh._access_confirmer(timeout=7)(response)
                self.assertEqual(self._methods_and_urls(), [('GET', ADVANCED), ('POST', SUDO)])
                self.assertEqual(parse_qsl(self.github.requests[1].body),
                                 [('authenticity_token', token)] + PASSWORD_FORM_DATA[1:])
                self.tfa.assert_not_called()

    def test_different_password_forms_raise_login_challenge_without_request(self):
        credential_type = '<input type="hidden" name="credential_type" value="password">'
        page = _with_password_form_shown(self.page).replace(
            credential_type, credential_type + '<input type="hidden" name="other" value="1">', 1)
        self.github.get(ADVANCED, body=page)
        response = self._get(ADVANCED)
        with self.assertRaisesRegex(api.LoginChallengeError, 'expected one confirm access form'):
            self.gh._access_confirmer(timeout=7)(response)
        self.assertEqual(self._methods_and_urls(), [('GET', ADVANCED)])
        self.tfa.assert_not_called()

    def test_confirm_access_needing_code_without_tfa_callback_raises_login_challenge_without_request(self):
        gh = api.Api(username='test-user', password=PASSWORD, session=self.session, base_url=BASE)
        self.github.get(SUDO, body=_without_password_forms(self.page))
        with self.assertRaisesRegex(api.LoginChallengeError, 'no tfa_callback'):
            gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
        self.assertEqual(self._methods_and_urls(), [('POST', TRANSFER), ('GET', SUDO)])

    def test_confirm_access_without_password_falls_back_to_the_code_form(self):
        # The page offers its authenticator app form next to the password
        # form, so a tfa_callback confirms access without a password.
        for password in ('', None):
            with self.subTest(password=password):
                self.github.reset()
                self.tfa.reset_mock()
                gh = api.Api(username='test-user', password=password, tfa_callback=self.tfa,
                             session=self.session, base_url=BASE)
                self.github.get(SUDO, body=self.page)
                self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
                gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
                self.tfa.assert_called_once_with()
                self.assertEqual([n for n, _ in parse_qsl(self.github.requests[2].body)], [
                    'authenticity_token', 'id', 'organization_id', 'sudo_return_to',
                    'sudo_app_otp'])

    def test_confirm_access_with_empty_password_raises_login_challenge_without_request(self):
        # Without a tfa_callback, or without a code form to fall back to.
        tfa = mock.Mock(return_value=CODE)
        for name, (tfa_callback, page, problem) in {
                'no tfa_callback': (None, self.page, 'neither a password nor a tfa_callback'),
                'no code form': (tfa, _without_code_form(self.page), 'asks for a password, but'),
        }.items():
            with self.subTest(name):
                self.github.reset()
                gh = api.Api(username='test-user', password='', tfa_callback=tfa_callback,
                             session=self.session, base_url=BASE)
                self.github.get(SUDO, body=page)
                with self.assertRaisesRegex(api.LoginChallengeError, problem):
                    gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
                self.assertEqual(self._methods_and_urls(), [('POST', TRANSFER), ('GET', SUDO)])
        tfa.assert_not_called()

    def test_tfa_callback_without_a_code_raises_login_challenge_without_request(self):
        for code in (None, '', '  '):
            with self.subTest(code=code):
                self.github.reset()
                self.tfa.reset_mock()
                self.tfa.return_value = code
                self.github.get(SUDO, body=_without_password_forms(self.page))
                with self.assertRaisesRegex(api.LoginChallengeError, 'returned no two-factor code'):
                    self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
                self.tfa.assert_called_once_with()
                self.assertEqual(self._methods_and_urls(), [('POST', TRANSFER), ('GET', SUDO)])

    def test_tfa_callback_error_propagates_without_request(self):
        self.tfa.side_effect = KeyError('no authenticator')
        self.github.get(SUDO, body=_without_password_forms(self.page))
        with self.assertRaises(KeyError):
            self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
        self.assertEqual(self._methods_and_urls(), [('POST', TRANSFER), ('GET', SUDO)])

    def test_form_with_fields_the_captured_page_lacks_is_not_answered(self):
        # A field that could echo the body of the request GitHub guarded,
        # in the form that would be answered, means nothing is sent.
        token = '<input type="hidden" name="authenticity_token" value="FIXTURE_TOKEN" />'
        for name, page, extra in (
                ('password form', self.page, '<input type="hidden" name="_method" value="put">'),
                ('code form', _without_password_forms(self.page),
                 '<input type="hidden" name="transfer_to" value="Business/0">'),
                ('named submit button', _without_password_forms(self.page),
                 '<button type="submit" name="commit" value="1">Go</button>'),
        ):
            with self.subTest(name):
                self.github.reset()
                self.tfa.reset_mock()
                self.github.get(SUDO, body=page.replace(token, token + extra))
                with self.assertRaisesRegex(api.LoginChallengeError,
                                            "fields that the captured page doesn't have"):
                    self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
                self.assertEqual(self._methods_and_urls(), [('POST', TRANSFER), ('GET', SUDO)])
                self.tfa.assert_not_called()

    def test_confirm_access_page_again_raises_login_challenge(self):
        # GitHub didn't accept the password: it redirects back to the page,
        # or renders it again. Any page rendered at the confirm access URL is
        # a rejection: GitHub sends an accepted session on with a redirect.
        for name, (answer, problem) in {
                'redirect': (dict(status=302, headers={'Location': '/sessions/sudo'}),
                             'redirected back to its confirm access page'),
                'rendered again': (dict(body=_with_flash_error(self.page, 'Incorrect password.')),
                                   'answered with a page at the confirm access URL instead of a '
                                   'redirect'),
                'other page': (dict(body='<title>Done</title>'),
                               'answered with a page at the confirm access URL instead of a '
                               'redirect'),
        }.items():
            with self.subTest(name):
                self.github.reset()
                self.github.get(SUDO, body=self.page)
                self.github.post(SUDO, **answer)
                with self.assertRaisesRegex(api.LoginChallengeError,
                                            f'did not accept the access confirmation: it {problem}'):
                    self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
                self.assertEqual(len(self.github.requests), 3)

    def test_confirm_access_redirect_without_or_blank_location_raises_login_challenge(self):
        for name, headers in (('missing', {}), ('empty', {'Location': ''}),
                              ('whitespace', {'Location': '   '})):
            with self.subTest(name):
                self.github.reset()
                self.github.get(SUDO, body=self.page)
                self.github.post(SUDO, status=302, headers=headers)
                with self.assertRaisesRegex(api.LoginChallengeError, 'redirect without a Location'):
                    self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
                self.assertEqual(len(self.github.requests), 3)

    def test_redirect_that_repeats_the_post_raises_login_challenge(self):
        # A 307 or 308 asks for the confirmation's POST to be sent again; it
        # isn't followed and always raises LoginChallengeError from the
        # confirmer (callers after a state-changing POST wrap it as
        # OutcomeUnknownError).
        for status in (307, 308):
            with self.subTest(status=status, guarded='POST'):
                self.github.reset()
                self.github.get(SUDO, body=self.page)
                self.github.post(SUDO, status=status, headers={'Location': ADVANCED})
                with self.assertRaisesRegex(api.LoginChallengeError, 'sent again') as ctx:
                    self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
                self.assertNotIsInstance(ctx.exception, forms.OutcomeUnknownError)
                self.assertIn(f'HTTP {status}', ctx.exception.summary)
                self.assertEqual(self._methods_and_urls(), [
                    ('POST', TRANSFER), ('GET', SUDO), ('POST', SUDO)])
            with self.subTest(status=status, guarded='GET'):
                self.github.reset()
                self.github.get(ADVANCED, body=self.page)
                self.github.post(SUDO, status=status, headers={'Location': ADVANCED})
                with self.assertRaisesRegex(api.LoginChallengeError, 'sent again') as ctx:
                    self.gh._access_confirmer(timeout=7)(self._get(ADVANCED))
                self.assertNotIsInstance(ctx.exception, forms.OutcomeUnknownError)
                self.assertEqual(self._methods_and_urls(), [('GET', ADVANCED), ('POST', SUDO)])

    def test_confirm_access_redirected_off_the_origin_is_not_accepted(self):
        for location in ('http://github.example.com/organizations/test-org',
                         'https://other.example.com/organizations/test-org'):
            with self.subTest(location):
                self.github.reset()
                self.github.get(SUDO, body=self.page)
                self.github.post(SUDO, status=302, headers={'Location': location})
                with self.assertRaisesRegex(api.LoginChallengeError, 'off the GitHub origin'):
                    self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
                self.assertEqual(len(self.github.requests), 3)

    def test_confirm_access_answered_with_sign_in_raises_login_challenge(self):
        self.github.get(SUDO, body=self.page)
        self.github.post(SUDO, status=302, headers={'Location': BASE + '/login'})
        with self.assertRaisesRegex(api.LoginChallengeError, 'redirected to its sign-in page'):
            self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
        self.assertEqual(len(self.github.requests), 3)

    def test_redirect_to_sign_in_instead_of_confirm_access_page_raises_login_challenge(self):
        self.github.get(SUDO, status=302, headers={'Location': BASE + '/login'})
        self.github.get(BASE + '/login', body='<title>Sign in</title>')
        with self.assertRaisesRegex(api.LoginChallengeError, 'sign-in page'):
            self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
        self.assertNotIn('POST', [m for m, _ in self._methods_and_urls()[1:]])

    def test_redirect_without_location_raises_login_challenge_without_get(self):
        for name, headers in (('missing', {}), ('empty', {'Location': ''}),
                              ('whitespace', {'Location': '   '})):
            with self.subTest(name):
                self.github.reset()
                self.github.post(TRANSFER, status=302, headers=headers)
                response = self.session.post(TRANSFER, data={}, allow_redirects=False, timeout=5)
                with self.assertRaisesRegex(api.LoginChallengeError, 'has no Location'):
                    self.gh._access_confirmer(timeout=7)(response)
                self.assertEqual(self._methods_and_urls(), [('POST', TRANSFER)])

    def test_confirm_access_4xx_raises_login_challenge(self):
        for status in (403, 404, 422):
            with self.subTest(status):
                self.github.reset()
                self.github.get(SUDO, body=self.page)
                self.github.post(SUDO, status=status, body='<title>Error</title>')
                with self.assertRaisesRegex(api.LoginChallengeError, 'client error'):
                    self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())

    def test_confirm_access_rate_limited_raises_http_error(self):
        for status, headers in ((429, {}), (403, {'Retry-After': '60'})):
            with self.subTest(status):
                self.github.reset()
                self.github.get(SUDO, body=self.page)
                self.github.post(SUDO, status=status, headers=headers)
                with self.assertRaises(requests.HTTPError) as ctx:
                    self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
                self.assertEqual(ctx.exception.response.status_code, status)
                self.assertEqual(len(self.github.requests), 3)

    def test_confirm_access_server_error_raises_http_error_and_is_not_resent(self):
        # A confirmation changes no app state, so a 5xx is a failed request,
        # not an unknown outcome.
        for status in (500, 501, 502, 503, 504):
            with self.subTest(status):
                self.github.reset()
                self.github.get(SUDO, body=self.page)
                self.github.post(SUDO, status=status, body='<title>Server Error</title>')
                with self.assertRaisesRegex(requests.HTTPError, 'server error') as ctx:
                    self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
                self.assertNotIsInstance(ctx.exception, forms.OutcomeUnknownError)
                self.assertEqual(ctx.exception.response.status_code, status)
                self.assertEqual(self._methods_and_urls(), [
                    ('POST', TRANSFER), ('GET', SUDO), ('POST', SUDO)])
                for text in (str(ctx.exception), repr(ctx.exception)):
                    self.assertNotIn(PASSWORD, text)

    def test_confirm_access_without_answer_raises_connection_error_and_is_not_resent(self):
        refused = requests.ConnectionError(MaxRetryError(
            None, SUDO, reason=NewConnectionError(None, 'refused')))
        for error, expected in (
                (requests.ReadTimeout('read timed out'), requests.ReadTimeout),
                (requests.ConnectTimeout('connect timed out'), requests.ConnectTimeout),
                (requests.ConnectionError('connection reset'), requests.ConnectionError),
                (refused, requests.ConnectionError),
                (requests.exceptions.SSLError('bad record'), requests.exceptions.SSLError),
                (requests.exceptions.ChunkedEncodingError('broke off'), requests.ConnectionError),
                # The nearest type requests defines, not a TypeError.
                (_AdapterTimeout(SUDO, elapsed=7), requests.ReadTimeout),
        ):
            with self.subTest(type(error).__name__):
                self.github.reset()
                self.github.get(SUDO, body=self.page)
                self.github.post(SUDO, body=error)
                with self.assertRaisesRegex(requests.RequestException,
                                            'Could not confirm access: POST .* got no answer') as ctx:
                    self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
                self.assertIs(type(ctx.exception), expected)
                self.assertNotIsInstance(ctx.exception, forms.OutcomeUnknownError)
                self.assertIs(ctx.exception.__cause__, error)
                self.assertEqual(self._methods_and_urls(), [
                    ('POST', TRANSFER), ('GET', SUDO), ('POST', SUDO)])
                for text in (str(ctx.exception), repr(ctx.exception)):
                    self.assertNotIn(PASSWORD, text)
                    self.assertNotIn('FIXTURE_TOKEN', text)
        # A confirmation of the code form doesn't show the code either.
        self.github.reset()
        self.github.get(SUDO, body=_without_password_forms(self.page))
        self.github.post(SUDO, body=requests.ReadTimeout('read timed out'))
        with self.assertRaises(requests.ReadTimeout) as ctx:
            self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
        self.assertNotIn(CODE, str(ctx.exception))
        self.tfa.assert_called_once_with()

    def test_confirm_access_pre_send_error_propagates_with_body_cleared(self):
        err = requests.exceptions.InvalidURL('bad url')
        self.github.get(SUDO, body=self.page)
        self.github.post(SUDO, body=err)
        with self.assertRaises(requests.exceptions.InvalidURL) as ctx:
            self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
        self.assertIs(ctx.exception, err)
        self.assertIn(PASSWORD, self.github.requests[2].body)
        self._assert_no_credentials(ctx.exception)

    def test_confirm_access_page_that_cannot_be_opened_raises_login_challenge(self):
        self.github.get(SUDO, status=404, body='Not Found')
        with self.assertRaisesRegex(api.LoginChallengeError, 'Could not open'):
            self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())

    def test_confirm_access_404_non_redirect_raises_login_challenge(self):
        self.github.get(SUDO, status=404, body='Not Found')
        response = self._get(SUDO)
        with self.assertRaisesRegex(api.LoginChallengeError, 'Could not open'):
            self.gh._access_confirmer(timeout=7)(response)
        self.assertEqual(self._methods_and_urls(), [('GET', SUDO)])

    def test_open_page_accepts_non_rate_limit_403_in_place_and_raises_on_retryable_non_3xx(self):
        # Non-rate-limit 403 in-place confirm access page is answered.
        self.github.get(ADVANCED, status=403, body=self.page)
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        response = self._get(ADVANCED)
        self.gh._access_confirmer(timeout=7)(response)
        self.assertEqual(self._methods_and_urls(), [('GET', ADVANCED), ('POST', SUDO)])

        # Retryable / 5xx non-3xx responses passed to _open_page raise HTTPError.
        for status, headers in ((429, {}), (503, {}), (403, {'Retry-After': '60'})):
            with self.subTest(status=status):
                self.github.reset()
                self.github.get(SUDO, status=status, headers=headers, body='try again')
                response = self._get(SUDO)
                with self.assertRaises(requests.HTTPError) as ctx:
                    self.gh._access_confirmer(timeout=7)(response)
                self.assertEqual(ctx.exception.response.status_code, status)

    @mock.patch('time.sleep', return_value=None)
    def test_open_page_retries_429_and_503_then_succeeds(self, mock_sleep):
        for status in (429, 503):
            with self.subTest(status=status):
                self.github.reset()
                mock_sleep.reset_mock()
                self.github.get(SUDO, status=status, body='try again')
                self.github.get(SUDO, body=self.page)
                self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
                self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
                self.assertEqual(self._methods_and_urls(), [
                    ('POST', TRANSFER), ('GET', SUDO), ('GET', SUDO), ('POST', SUDO)])
                mock_sleep.assert_called_once()

    def test_open_page_exhausted_retryable_raises_http_error(self):
        gh = api.Api(username='test-user', password=PASSWORD, session=self.session, base_url=BASE,
                     max_retries=0)
        self.github.get(SUDO, status=503, body='unavailable')
        with self.assertRaises(requests.HTTPError) as ctx:
            gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
        self.assertEqual(ctx.exception.response.status_code, 503)
        self.assertEqual(self._methods_and_urls(), [('POST', TRANSFER), ('GET', SUDO)])

    def test_open_page_501_raises_http_error_on_redirect_and_non_redirect(self):
        self.github.get(SUDO, status=501, body='Not Implemented')
        with self.assertRaises(requests.HTTPError) as ctx:
            self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
        self.assertEqual(ctx.exception.response.status_code, 501)

        self.github.reset()
        self.github.get(SUDO, status=501, body='Not Implemented')
        response = self._get(SUDO)
        with self.assertRaises(requests.HTTPError) as ctx:
            self.gh._access_confirmer(timeout=7)(response)
        self.assertEqual(ctx.exception.response.status_code, 501)

    def test_happy_path_does_not_compute_response_summary_or_page_errors(self):
        self.github.get(SUDO, body=self.page)
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        with mock.patch.object(forms, 'response_summary', wraps=forms.response_summary) as summary, \
                mock.patch.object(forms, 'page_errors', wraps=forms.page_errors) as page_errors:
            self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
        summary.assert_not_called()
        page_errors.assert_not_called()

    def test_confirm_access_page_without_a_form_raises_login_challenge_without_request(self):
        self.github.get(SUDO, body='<title>Confirm access</title><p>Use your passkey.</p>')
        with self.assertRaisesRegex(api.LoginChallengeError, 'no confirm access form'):
            self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
        self.assertEqual(self._methods_and_urls(), [('POST', TRANSFER), ('GET', SUDO)])

    def test_credentials_are_never_sent_to_another_host(self):
        self.github.post(TRANSFER, status=302,
                         headers={'Location': 'https://other.example.com/sessions/sudo'})
        response = self.session.post(TRANSFER, data={}, allow_redirects=False, timeout=5)
        with self.assertRaisesRegex(api.LoginChallengeError, 'leaves the GitHub origin'):
            self.gh._access_confirmer(timeout=7)(response)
        self.assertEqual(len(self.github.requests), 1)

    def test_credentials_are_never_sent_over_http_to_the_https_host(self):
        http_sudo = 'http://github.example.com/sessions/sudo'
        # A redirect to the page over http.
        self.github.post(TRANSFER, status=302, headers={'Location': http_sudo})
        response = self.session.post(TRANSFER, data={}, allow_redirects=False, timeout=5)
        with self.assertRaisesRegex(api.LoginChallengeError, 'leaves the GitHub origin'):
            self.gh._access_confirmer(timeout=7)(response)
        self.assertEqual(self._methods_and_urls(), [('POST', TRANSFER)])
        # A form whose action is the page's path over http.
        self.github.reset()
        self.github.get(SUDO, body=self.page.replace(
            'action="https://github.example.com/sessions/sudo"', f'action="{http_sudo}"'))
        with self.assertRaisesRegex(api.LoginChallengeError, 'no confirm access form'):
            self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
        self.assertEqual(self._methods_and_urls(), [('POST', TRANSFER), ('GET', SUDO)])

    def test_page_off_the_github_origin_is_not_answered(self):
        # A guarded GET that a redirect took to another origin, where the
        # page's own forms (posting to its relative path) are on its origin.
        page = self.page.replace('action="https://github.example.com/sessions/sudo"',
                                 'action="/sessions/sudo"')
        for elsewhere in ('http://github.example.com/advanced', 'https://other.example.com/x'):
            with self.subTest(elsewhere):
                self.github.reset()
                self.github.get(ADVANCED, status=302, headers={'Location': elsewhere})
                self.github.get(elsewhere, body=page)
                response = self._get(ADVANCED)
                self.assertIs(
                    confirm_access.classify_auth_page(response),
                    confirm_access.AuthPage.CONFIRM_ACCESS,
                )
                with self.assertRaisesRegex(api.LoginChallengeError, 'not on the GitHub origin'):
                    self.gh._access_confirmer(timeout=7)(response)
                self.assertEqual(self._methods_and_urls(), [('GET', ADVANCED), ('GET', elsewhere)])
                self.tfa.assert_not_called()
        with self.subTest('https://other.example.com/login'):
            self.github.reset()
            off_origin_login = 'https://other.example.com/login'
            self.github.get(SUDO, status=302, headers={'Location': off_origin_login})
            self.github.get(off_origin_login, body=page)
            with self.assertRaisesRegex(api.LoginChallengeError, 'not on the GitHub origin'):
                self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
            self.assertEqual(
                self._methods_and_urls(),
                [('POST', TRANSFER), ('GET', SUDO), ('GET', off_origin_login)],
            )
            self.tfa.assert_not_called()

    def test_http_base_url_confirms_access_over_http(self):
        base = 'http://github.example.com'
        gh = api.Api(username='test-user', password=PASSWORD, session=self.session, base_url=base)
        self.github.get(base + '/advanced', body=self.page.replace(
            'action="https://github.example.com/sessions/sudo"', 'action="/sessions/sudo"'))
        self.github.post(base + '/sessions/sudo', status=302, headers={'Location': base + '/advanced'})
        gh._access_confirmer(timeout=7)(self._get(base + '/advanced'))
        self.assertEqual(self._methods_and_urls(), [
            ('GET', base + '/advanced'), ('POST', base + '/sessions/sudo')])

    def _assert_no_credentials(self, error):
        """Neither `error` nor any error it chains to carries the password or
        code: not in its message, nor in the body of its request or of its
        response's request."""
        seen = []
        while error is not None and not any(error is e for e in seen):
            seen.append(error)
            requests_ = [getattr(error, 'request', None),
                         getattr(getattr(error, 'response', None), 'request', None)]
            texts = [str(error), repr(error)] + [
                str(getattr(r, 'body', '')) for r in requests_ if r is not None]
            for text in texts:
                self.assertNotIn(PASSWORD, text)
                self.assertNotIn(CODE, text)
            error = error.__cause__ or error.__context__
        return seen

    def test_credentials_are_not_readable_from_http_error_attributes(self):
        for name, page, status, expected_secret in (
                ('password, 429', self.page, 429, PASSWORD),
                ('password, 500', self.page, 500, PASSWORD),
                ('code, 503', _without_password_forms(self.page), 503, CODE),
        ):
            with self.subTest(name):
                self.github.reset()
                self.github.get(SUDO, body=page)
                self.github.post(SUDO, status=status)
                with self.assertRaises(requests.HTTPError) as ctx:
                    self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
                # The credential was sent: the recorded copy of the request
                # has it.
                self.assertIn(expected_secret, self.github.requests[2].body)
                self._assert_no_credentials(ctx.exception)
                self.assertIsNotNone(ctx.exception.request)
                self.assertIsNotNone(ctx.exception.response.request)

    def test_credentials_are_not_readable_from_transport_error_attributes(self):
        for name, page, error, expected_secret in (
                ('password, read timeout', self.page,
                 requests.ReadTimeout('read timed out'), PASSWORD),
                ('password, broke off', self.page,
                 requests.exceptions.ChunkedEncodingError('broke off'), PASSWORD),
                ('code, reset', _without_password_forms(self.page),
                 requests.ConnectionError('reset'), CODE),
        ):
            with self.subTest(name):
                self.github.reset()
                self.github.get(SUDO, body=page)
                self.github.post(SUDO, body=error)
                with self.assertRaises(requests.RequestException) as ctx:
                    self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
                self.assertIn(expected_secret, self.github.requests[2].body)
                chain = self._assert_no_credentials(ctx.exception)
                # The transport error, whose request is the one sent.
                self.assertEqual(len(chain), 2)
                self.assertIsNotNone(chain[1].request)

    def test_credentials_are_removed_from_chained_request_exception_and_history_bodies(self):
        def chained_error(req):
            inner = requests.ConnectionError('inner', request=req.copy())
            outer = requests.ReadTimeout('outer', request=req)
            outer.__cause__ = inner
            return outer

        self.github.get(SUDO, body=self.page)
        self.github.post(SUDO, body=chained_error)
        with self.assertRaises(requests.ReadTimeout) as ctx:
            self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
        self.assertIn(PASSWORD, self.github.requests[2].body)
        chain = self._assert_no_credentials(ctx.exception)
        self.assertEqual(len(chain), 3)
        self.assertIsNotNone(chain[1].request)
        self.assertIsNotNone(chain[2].request)
        self.assertIsNone(chain[1].request.body)
        self.assertIsNone(chain[2].request.body)

        # Implicit __context__ chaining and response.history entries are also cleared.
        req_hist = requests.Request('POST', SUDO, data={'sudo_password': PASSWORD}).prepare()
        req_next = requests.Request('POST', SUDO, data={'sudo_password': PASSWORD}).prepare()
        hist_resp = requests.Response()
        hist_resp.request = req_hist
        hist_resp._next = req_next
        final_resp = requests.Response()
        final_resp.request = requests.Request('POST', SUDO, data={'sudo_password': PASSWORD}).prepare()
        final_resp.history = [hist_resp]
        ctx_err = requests.ConnectionError('ctx', request=requests.Request(
            'POST', SUDO, data={'sudo_password': PASSWORD}).prepare())
        top_err = requests.HTTPError('top', response=final_resp)
        top_err.__context__ = ctx_err
        confirm_access._forget_request_bodies(top_err)
        self.assertIsNone(final_resp.request.body)
        self.assertIsNone(hist_resp.request.body)
        self.assertIsNone(hist_resp.next.body)
        self.assertIsNone(ctx_err.request.body)

    def test_credentials_are_removed_from_accepted_302_answer_and_next_request(self):
        answers = self._record_session_answers()
        self.github.get(SUDO, body=self.page)
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
        self.assertIn(PASSWORD, self.github.requests[-1].body)
        answer = answers[-1]
        self.assertEqual(answer.request.method, 'POST')
        self.assertIsNone(answer.request.body)
        self.assertIsNotNone(answer.next)
        self.assertIsNone(answer.next.body)

    def test_credentials_are_removed_from_rejected_422_answer(self):
        answers = self._record_session_answers()
        self.github.get(SUDO, body=self.page)
        self.github.post(SUDO, status=422)
        with self.assertRaises(api.LoginChallengeError):
            self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
        self.assertIn(PASSWORD, self.github.requests[-1].body)
        answer = answers[-1]
        self.assertEqual(answer.request.method, 'POST')
        self.assertIsNone(answer.request.body)
        self.assertIsNone(answer.next)

    def test_credentials_are_removed_from_307_and_308_answer_and_next_request(self):
        # requests prepares the request that would follow an unfollowed
        # redirect (Response.next); for a 307 or 308 it keeps the body.
        answers = self._record_session_answers()
        for status in (307, 308):
            with self.subTest(status=status):
                self.github.reset()
                answers.clear()
                self.github.get(SUDO, body=self.page)
                self.github.post(SUDO, status=status, headers={'Location': ADVANCED})
                with self.assertRaises(api.LoginChallengeError):
                    self.gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
                self.assertIn(PASSWORD, self.github.requests[-1].body)
                answer = answers[-1]
                self.assertEqual(answer.request.method, 'POST')
                self.assertIsNone(answer.request.body)
                self.assertIsNotNone(answer.next)
                self.assertIsNone(answer.next.body)

    def test_confirmer_second_use_raises_login_challenge_without_request(self):
        self.github.get(SUDO, body=self.page)
        self.github.post(SUDO, status=302, headers={'Location': ADVANCED})
        confirm = self.gh._access_confirmer(timeout=7)
        confirm(self._redirect_to_sudo())
        response = self._redirect_to_sudo()
        sent = len(self.github.requests)
        with self.assertRaisesRegex(api.LoginChallengeError, 'again in the same call'):
            confirm(response)
        self.assertEqual(len(self.github.requests), sent)
        # A new operation gets a new confirmer.
        self.gh._access_confirmer(timeout=7)(response)
        self.assertEqual(len(self.github.requests), sent + 2)

    def test_confirm_access_messages_and_repr_carry_no_credentials(self):
        confirm = self.gh._access_confirmer(timeout=7)
        self.assertNotIn(PASSWORD, repr(confirm))
        self.assertNotIn(PASSWORD, repr(self.gh))
        errors = []
        self.github.get(SUDO, body=self.page)
        self.github.post(SUDO, status=200, body=self.page)
        for _ in range(2):  # Rejected, then used again.
            try:
                confirm(self._redirect_to_sudo())
            except api.LoginChallengeError as e:
                errors.append(e)
        gh = api.Api(username='test-user', password=PASSWORD, session=self.session, base_url=BASE)
        self.github.reset()
        self.github.get(SUDO, body=_without_password_forms(self.page))
        try:
            gh._access_confirmer(timeout=7)(self._redirect_to_sudo())
        except api.LoginChallengeError as e:
            errors.append(e)
        self.assertEqual(len(errors), 3)
        for error in errors:
            for text in (str(error), error.summary, error.body_excerpt, *error.errors):
                self.assertNotIn(PASSWORD, text)
                self.assertNotIn(CODE, text)
                self.assertNotIn('FIXTURE_TOKEN', text)


class EnterpriseConfirmAccessConfirmerTest(TestCase):

    def setUp(self):
        self.github = FakeGitHub(self)
        self.session = requests.Session()
        self.tfa = mock.Mock(return_value=CODE)
        self.gh = api.Api(username='test-user', password=PASSWORD, tfa_callback=self.tfa,
                          session=self.session, base_url=BASE)
        self.page = _fixture(CONFIRM_ACCESS_ENTERPRISE_HTML)

    def _methods_and_urls(self):
        return [(r.method, r.url.split('?')[0]) for r in self.github.requests]

    def test_password_form_is_answered_with_slug_and_nothing_unexpected(self):
        self.github.get(ENTERPRISE_APP, body=self.page)
        self.github.post(SUDO, status=302, headers={'Location': ENTERPRISE_APP})
        response = self.session.get(ENTERPRISE_APP, timeout=5)
        self.gh._access_confirmer(timeout=7)(response)
        self.assertEqual(self._methods_and_urls(), [('GET', ENTERPRISE_APP), ('POST', SUDO)])
        self.assertEqual(parse_qsl(self.github.requests[1].body), [
            ('authenticity_token', 'FIXTURE_TOKEN'),
            ('id', 'test-app'),
            ('slug', 'test-enterprise'),
            ('sudo_return_to', ENTERPRISE_APP),
            ('credential_type', 'password'),
            ('sudo_password', PASSWORD),
        ])
        self.tfa.assert_not_called()

    def test_code_form_is_answered_with_slug_and_nothing_unexpected(self):
        self.github.get(ENTERPRISE_APP, body=_without_password_forms(self.page))
        self.github.post(SUDO, status=302, headers={'Location': ENTERPRISE_APP})
        response = self.session.get(ENTERPRISE_APP, timeout=5)
        self.gh._access_confirmer(timeout=7)(response)
        self.assertEqual(self._methods_and_urls(), [('GET', ENTERPRISE_APP), ('POST', SUDO)])
        self.assertEqual(parse_qsl(self.github.requests[1].body), [
            ('authenticity_token', 'FIXTURE_TOKEN'),
            ('id', 'test-app'),
            ('slug', 'test-enterprise'),
            ('sudo_return_to', ENTERPRISE_APP),
            ('sudo_app_otp', CODE),
        ])
        self.assertNotIn(PASSWORD, self.github.requests[1].body)
        self.tfa.assert_called_once_with()

    def test_enterprise_form_with_fields_the_captured_pages_lack_is_not_answered(self):
        # slug is allowed; the allow-list is not loosened otherwise.
        token = '<input type="hidden" name="authenticity_token" value="FIXTURE_TOKEN" />'
        for extra in ('<input type="hidden" name="transfer_to" value="Business/0">',
                      '<input type="hidden" name="enterprise_id" value="test-enterprise">',
                      '<input type="hidden" name="business_id" value="0">'):
            with self.subTest(extra):
                self.github.reset()
                self.tfa.reset_mock()
                self.github.get(ENTERPRISE_APP, body=self.page.replace(token, token + extra))
                response = self.session.get(ENTERPRISE_APP, timeout=5)
                with self.assertRaisesRegex(api.LoginChallengeError,
                                            "fields that the captured page doesn't have"):
                    self.gh._access_confirmer(timeout=7)(response)
                self.assertEqual(self._methods_and_urls(), [('GET', ENTERPRISE_APP)])
                self.tfa.assert_not_called()


class ResubmittingConfirmAccessConfirmerTest(TestCase):

    def setUp(self):
        self.github = FakeGitHub(self)
        self.session = requests.Session()
        self.tfa = mock.Mock(return_value=CODE)
        self.gh = api.Api(username='test-user', password=PASSWORD, tfa_callback=self.tfa,
                          session=self.session, base_url=BASE)
        self.page = _post_page()

    def _post(self, url=TRANSFER, **answer):
        self.github.post(url, **answer)
        return self.session.post(url, data={'_method': 'put', 'transfer_to': 'Business/0'},
                                 allow_redirects=False, timeout=5)

    def _methods_and_urls(self):
        return [(r.method, r.url.split('?')[0]) for r in self.github.requests]

    def test_resubmitting_page_is_never_answered(self):
        for name, gh in {
                'password and tfa_callback': self.gh,
                'tfa_callback only': api.Api(username='test-user', password='',
                                             tfa_callback=self.tfa, session=self.session,
                                             base_url=BASE),
                'no credentials': api.Api(username='test-user', password='',
                                          session=self.session, base_url=BASE),
        }.items():
            for page_name, page in (('captured', self.page),
                                    ('code form only', _without_password_forms(self.page))):
                with self.subTest(credentials=name, page=page_name):
                    self.github.reset()
                    self.tfa.reset_mock()
                    response = self._post(body=page)
                    with self.assertRaisesRegex(
                            api.LoginChallengeError,
                            'Could not confirm access: .*post back to the request GitHub '
                            'guarded.*not answered') as ctx:
                        gh._access_confirmer(timeout=7)(response)
                    self.assertEqual(self._methods_and_urls(), [('POST', TRANSFER)])
                    self.tfa.assert_not_called()
                    self.assertNotIn(PASSWORD, str(ctx.exception))

    def test_resubmitting_page_variants_blocked_by_action_and_field_allowlist(self):
        # Defense in depth via HTML variants of the captured POST challenge:
        # stripping confirm-access markers bypasses resubmitting detection,
        # leaving the /sessions/sudo action check to refuse it; also rewriting
        # the action to /sessions/sudo leaves the field allowlist to refuse it
        # because _method and transfer_to are carried on the form.
        transfer_action = 'action="/organizations/test-org/settings/apps/test-app/transfer"'
        for page_name, base_page in (('captured', self.page),
                                     ('code form only', _without_password_forms(self.page))):
            no_markers = _without_confirm_access_markers(base_page)
            rewritten_action = no_markers.replace(transfer_action, 'action="/sessions/sudo"')
            for variant, page, pattern in (
                ('markers stripped -> action check', no_markers, 'no confirm access form'),
                ('action rewritten -> field allowlist', rewritten_action,
                 "fields that the captured page doesn't have.*_method.*transfer_to"),
            ):
                with self.subTest(page=page_name, variant=variant):
                    self.github.reset()
                    self.tfa.reset_mock()
                    response = self._post(body=page)
                    with self.assertRaisesRegex(api.LoginChallengeError, pattern):
                        self.gh._access_confirmer(timeout=7)(response)
                    self.assertEqual(self._methods_and_urls(), [('POST', TRANSFER)])
                    self.tfa.assert_not_called()

    def test_page_with_both_kinds_of_forms_is_not_answered(self):
        # A confirm access page in place of a GET that also carries a form
        # posting back to the guarded URL with a credential input.
        resubmitting = ('<form method="post" action="/organizations/test-org/settings/apps/'
                        'test-app/advanced"><input type="hidden" name="_method" value="put">'
                        '<input type="password" name="sudo_password"></form>')
        page = _fixture().replace('</main>', resubmitting + '</main>')
        self.github.get(ADVANCED, body=page)
        response = self.session.get(ADVANCED, timeout=5)
        self.assertIs(
            confirm_access.classify_auth_page(response),
            confirm_access.AuthPage.RESUBMITTING_CONFIRM_ACCESS,
        )
        with self.assertRaisesRegex(api.LoginChallengeError, 'post back'):
            self.gh._access_confirmer(timeout=7)(response)
        self.assertEqual(self._methods_and_urls(), [('GET', ADVANCED)])


class WrongPasswordAnswerConfirmerTest(TestCase):
    """GitHub's captured answer to a confirmation with a wrong password."""

    def setUp(self):
        self.github = FakeGitHub(self)
        self.session = requests.Session()
        self.gh = api.Api(username='test-user', password=PASSWORD, session=self.session,
                          base_url=BASE)
        self.page = _fixture(CONFIRM_ACCESS_WRONG_PASSWORD_HTML)

    def test_wrong_password_answer_is_a_rejection(self):
        self.github.get(ADVANCED, body=_fixture())
        self.github.post(SUDO, body=self.page)
        response = self.session.get(ADVANCED, timeout=5)
        with self.assertRaisesRegex(
                api.LoginChallengeError,
                'did not accept the access confirmation: it answered with a page at the confirm '
                'access URL instead of a redirect.*Visible errors: Incorrect password') as ctx:
            self.gh._access_confirmer(timeout=7)(response)
        self.assertEqual(ctx.exception.errors, ['Incorrect password.'])
        self.assertNotIn(PASSWORD, str(ctx.exception))
        self.assertEqual([(r.method, r.url) for r in self.github.requests],
                         [('GET', ADVANCED), ('POST', SUDO)])


class ApiRetryLimitsTest(TestCase):

    def test_negative_or_non_finite_retry_limits_raise_value_error_before_signing_in(self):
        for kwargs in (dict(max_retries=-1), dict(max_delay=-0.5),
                       dict(max_delay=float('nan')), dict(max_delay=float('inf')),
                       dict(max_delay=float('-inf'))):
            with self.subTest(kwargs), mock.patch.object(api, 'create_login_session') as login:
                with self.assertRaisesRegex(ValueError, 'must not be negative'):
                    api.Api(username='u', password='p', base_url=BASE, **kwargs)
                login.assert_not_called()

    def test_zero_retry_limits_are_accepted(self):
        gh = api.Api(username='u', password='p', session=requests.Session(), base_url=BASE,
                     max_retries=0, max_delay=0)
        self.assertEqual((gh._max_retries, gh._max_delay), (0, 0))
        confirm = gh._access_confirmer(timeout=5)
        self.assertEqual((confirm._max_retries, confirm._max_delay), (0, 0))

    def test_none_password_without_session_raises_value_error_before_signing_in(self):
        with mock.patch.object(api, 'create_login_session') as login:
            with self.assertRaisesRegex(ValueError, 'password is required'):
                api.Api(username='test-user', password=None, base_url=BASE)
            login.assert_not_called()
