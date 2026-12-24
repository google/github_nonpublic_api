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

"""Unit tests for the shared GitHub App page helpers in app_pages.py."""

from unittest import TestCase, mock

import requests

from github_nonpublic_api import api
from github_nonpublic_api import app_pages
from github_nonpublic_api import forms
from tests.fakes import FakeGitHub
from tests.test_confirm_access import CONFIRM_ACCESS_HTML, CONFIRM_ACCESS_POST_HTML

BASE = 'https://github.example.com'
PAGE = BASE + '/organizations/test-org/settings/apps/test-app/advanced'
FORM = BASE + '/organizations/test-org/settings/apps/test-app/transfer'
SUDO = BASE + '/sessions/sudo'
BODY_MARKER = 'BODY-MARKER-NOT-IN-MESSAGES'


class _Base(TestCase):

    def setUp(self):
        self.github = FakeGitHub(self)
        self.session = requests.Session()
        self.gh = api.Api(username='test-user', password='pw', session=self.session,
                          base_url=BASE)
        self.confirm = self.gh._access_confirmer(timeout=5)
        with open(CONFIRM_ACCESS_HTML, encoding='utf-8') as fp:
            self.sudo_page = fp.read()
        # The confirm access page GitHub renders in place of a POST to transfer,
        # whose forms post back to that URL.
        with open(CONFIRM_ACCESS_POST_HTML, encoding='utf-8') as fp:
            self.resubmitting_page = fp.read()

    def _sent(self):
        return [(r.method, r.url.split('?')[0]) for r in self.github.requests]

    def _add_sudo(self, accept_to=PAGE):
        self.github.get(SUDO, body=self.sudo_page)
        self.github.post(SUDO, status=302, headers={'Location': accept_to})


class GetAppPageTest(_Base):

    def _get(self, **kwargs):
        return app_pages.get_app_page(self.session, PAGE, 5, self.confirm, **kwargs)

    def _page(self, **kwargs):
        page = self._get(**kwargs)
        assert page is not None
        return page

    def test_get_app_page_returns_page_on_200(self):
        self.github.get(PAGE, body='<title>Advanced</title>')
        self.assertEqual(self._page().text, '<title>Advanced</title>')

    def test_get_app_page_returns_none_on_404(self):
        self.github.get(PAGE, status=404, body='Not Found')
        self.assertIsNone(self._get())
        self.assertEqual(len(self.github.requests), 1)

    def test_get_app_page_returns_none_on_404_at_the_requested_path_only(self):
        # GitHub's canonical-case redirect to the same path, then 404.
        self.github.get(PAGE.replace('test-app', 'Test-App'), status=301, headers={'Location': PAGE})
        self.github.get(PAGE, status=404, body='Not Found')
        self.assertIsNone(app_pages.get_app_page(
            self.session, PAGE.replace('test-app', 'Test-App'), 5, self.confirm))
        # A 404 at the sign-in or confirm access page is not "no such app".
        for path in ('/login', '/sessions/sudo'):
            with self.subTest(path):
                self.github.reset()
                self.github.get(PAGE, status=302, headers={'Location': BASE + path + '?return_to=x'})
                self.github.get(BASE + path, status=404, body='Not Found')
                with self.assertRaisesRegex(api.LoginChallengeError, '404 at GitHub'):
                    self._get()
        # Nor is a 404 at any other page a redirect led to, including the
        # sign-in or confirm access path on another origin.
        for elsewhere in (BASE + '/organizations/test-org', 'https://other.example.com' + PAGE[len(BASE):],
                          PAGE.replace('https:', 'http:'), 'https://other.example.com/login',
                          'http://github.example.com/login',
                          'http://github.example.com/sessions/sudo'):
            with self.subTest(elsewhere):
                self.github.reset()
                self.github.get(PAGE, status=302, headers={'Location': elsewhere})
                self.github.get(elsewhere, status=404, body='Not Found')
                with self.assertRaisesRegex(forms.PageShapeError, 'another page that answered 404'):
                    self._get()

    def test_get_app_page_raises_login_challenge_on_sign_in_page(self):
        self.github.get(PAGE, status=302, headers={'Location': BASE + '/login?return_to=x'})
        self.github.get(BASE + '/login', body='<title>Sign in</title>')
        with self.assertRaisesRegex(api.LoginChallengeError, "sign-in page.*'Sign in'") as ctx:
            self._get()
        self.assertIsNone(ctx.exception.__cause__)
        self.assertFalse(self.confirm.used)

    def test_get_app_page_401_and_403_at_login_raise_chained_login_challenge(self):
        for status in (401, 403):
            with self.subTest(status=status):
                self.github.reset()
                self.github.get(PAGE, status=302, headers={'Location': BASE + '/login?return_to=x'})
                self.github.get(BASE + '/login', status=status, body='<title>Sign in</title>')
                with self.assertRaisesRegex(api.LoginChallengeError, 'sign-in page') as ctx:
                    self._get()
                self.assertIsInstance(ctx.exception.__cause__, requests.HTTPError)
                self.assertEqual(ctx.exception.__cause__.response.status_code, status)
                self.assertFalse(self.confirm.used)

    def test_get_app_page_confirms_access_then_gets_once_more(self):
        self.github.get(PAGE, status=302, headers={'Location': SUDO})
        self.github.get(PAGE, body='<title>Advanced</title>')
        self._add_sudo()
        self.assertEqual(self._page().text, '<title>Advanced</title>')
        self.assertEqual(self._sent(), [('GET', PAGE), ('GET', SUDO), ('POST', SUDO), ('GET', PAGE)])

    def test_get_app_page_confirms_access_rendered_in_place(self):
        self.github.get(PAGE, body=self.sudo_page)
        self.github.get(PAGE, body='<title>Advanced</title>')
        self.github.post(SUDO, status=302, headers={'Location': PAGE})
        self.assertEqual(self._page().text, '<title>Advanced</title>')
        self.assertEqual(self._sent(), [('GET', PAGE), ('POST', SUDO), ('GET', PAGE)])

    def test_get_app_page_confirm_access_twice_raises_login_challenge(self):
        self.github.get(PAGE, status=302, headers={'Location': SUDO})
        self._add_sudo()
        with self.assertRaisesRegex(api.LoginChallengeError, 'confirm access again'):
            self._get()
        self.assertEqual(self._sent(), [('GET', PAGE), ('GET', SUDO), ('POST', SUDO),
                                        ('GET', PAGE), ('GET', SUDO)])

    def test_get_app_page_confirms_at_most_once_whatever_the_confirmer_allows(self):
        # get_app_page's own guard, with a confirmer that never refuses.
        for status in (200, 403):
            with self.subTest(status=status):
                self.github.reset()
                confirmations = []

                def confirm(response):
                    confirmations.append(response)
                    # Bounds the loop if get_app_page didn't.
                    self.assertLessEqual(len(confirmations), 2, 'confirmed more than once')

                self.github.get(PAGE, status=status, body=self.sudo_page)
                with self.assertRaisesRegex(
                        api.LoginChallengeError, 'right after a confirmation') as ctx:
                    app_pages.get_app_page(self.session, PAGE, 5, confirm)
                if status == 403:
                    self.assertIsInstance(ctx.exception.__cause__, requests.HTTPError)
                    self.assertEqual(ctx.exception.__cause__.response.status_code, 403)
                else:
                    self.assertIsNone(ctx.exception.__cause__)
                self.assertEqual(len(confirmations), 1)
                self.assertEqual(self._sent(), [('GET', PAGE), ('GET', PAGE)])

    def test_get_app_page_never_answers_a_page_whose_forms_post_back(self):
        # A confirm access page whose forms post back to the page asked for
        # (as GitHub renders it in place of a guarded POST) is not answered.
        page = self.resubmitting_page.replace(
            'action="/organizations/test-org/settings/apps/test-app/transfer"',
            'action="/organizations/test-org/settings/apps/test-app/advanced"')
        for status in (200, 403):
            with self.subTest(status=status):
                self.github.reset()
                self.github.get(PAGE, status=status, body=page)
                with self.assertRaisesRegex(
                        api.LoginChallengeError,
                        'Could not confirm access: GET .* post back to the page asked for.*not '
                        'answered') as ctx:
                    self._get()
                if status == 403:
                    self.assertIsInstance(ctx.exception.__cause__, requests.HTTPError)
                    self.assertEqual(ctx.exception.__cause__.response.status_code, 403)
                else:
                    self.assertIsNone(ctx.exception.__cause__)
                self.assertTrue(ctx.exception.summary.startswith(f'HTTP {status} at {PAGE}'))
                self.assertFalse(self.confirm.used)
                self.assertEqual(self._sent(), [('GET', PAGE)])

    def test_get_app_page_sign_in_path_on_another_origin_is_not_the_sign_in_page(self):
        for login in ('https://other.example.com/login', 'http://github.example.com/login'):
            with self.subTest(login):
                self.github.reset()
                self.github.get(PAGE, status=302, headers={'Location': login})
                self.github.get(login, body='<title>Elsewhere</title>')
                self.assertEqual(self._page().url, login)

    def test_get_app_page_confirm_access_on_another_origin_is_not_confirmed(self):
        resubmitting = self.resubmitting_page.replace(
            'action="/organizations/test-org/settings/apps/test-app/transfer"',
            'action="/organizations/test-org/settings/apps/test-app/advanced"')
        cases = (
            ('https://other.example.com/sessions/sudo', self.sudo_page),
            ('http://github.example.com/sessions/sudo', self.sudo_page),
            ('https://other.example.com/organizations/test-org/settings/apps/test-app/advanced',
             self.sudo_page),
            ('https://other.example.com/organizations/test-org/settings/apps/test-app/advanced',
             resubmitting),
        )
        for target, body in cases:
            for status in (200, 403):
                with self.subTest(target=target, status=status):
                    self.github.reset()
                    self.confirm = self.gh._access_confirmer(timeout=5)
                    self.github.get(PAGE, status=302, headers={'Location': target})
                    self.github.get(target, status=status, body=body)
                    if status == 200:
                        self.assertEqual(self._page().url, target)
                    else:
                        with self.assertRaises(forms.PageShapeError):
                            self._get()
                    self.assertFalse(self.confirm.used)
                    self.assertEqual(self._sent(), [('GET', PAGE), ('GET', target)])

    def test_get_app_page_confirmation_without_answer_or_with_5xx_raises_requests_error(self):
        # Before any POST of the operation, a failed confirmation is a
        # failed request, as for the GET itself; nothing is resent.
        for answer, expected in ((dict(body=requests.ReadTimeout('read timed out')),
                                  requests.ReadTimeout),
                                 (dict(body=requests.ConnectionError('reset')),
                                  requests.ConnectionError),
                                 (dict(status=502), requests.HTTPError)):
            with self.subTest(expected.__name__):
                self.github.reset()
                self.github.get(PAGE, status=302, headers={'Location': SUDO})
                self.github.get(SUDO, body=self.sudo_page)
                self.github.post(SUDO, **answer)
                with self.assertRaises(expected) as ctx:
                    app_pages.get_app_page(self.session, PAGE, 5,
                                           self.gh._access_confirmer(timeout=5))
                self.assertNotIsInstance(ctx.exception, forms.OutcomeUnknownError)
                self.assertEqual(self._sent(), [('GET', PAGE), ('GET', SUDO), ('POST', SUDO)])

    @mock.patch('time.sleep', return_value=None)
    def test_get_app_page_raises_http_error_with_response_after_rate_limit_retries(self, sleep):
        self.github.get(PAGE, status=429)
        with self.assertRaises(requests.HTTPError) as ctx:
            self._get(max_retries=2)
        self.assertEqual(ctx.exception.response.status_code, 429)
        self.assertEqual(len(self.github.requests), 3)

    @mock.patch('time.sleep', return_value=None)
    def test_get_app_page_respects_retry_limits(self, sleep):
        self.github.get(PAGE, status=503, headers={'Retry-After': '600'})
        with self.assertRaises(requests.HTTPError):
            self._get(max_retries=0)
        self.assertEqual(len(self.github.requests), 1)
        sleep.assert_not_called()
        self.github.reset()
        self.github.get(PAGE, status=503, headers={'Retry-After': '600'})
        with self.assertRaises(requests.HTTPError):
            self._get(max_retries=1, max_delay=3.0)
        self.assertEqual(len(self.github.requests), 2)
        self.assertLessEqual(sleep.call_args[0][0], 3.0 + forms.JITTER_MAX_SECONDS)

    def test_get_app_page_raises_page_shape_on_unexpected_status(self):
        for status in (401, 403, 410, 422, 201):
            with self.subTest(status):
                self.github.reset()
                self.github.get(PAGE, status=status, body=f'<p>{BODY_MARKER}</p>')
                with self.assertRaisesRegex(forms.PageShapeError, 'unexpected status') as ctx:
                    self._get()
                self.assertNotIn(BODY_MARKER, str(ctx.exception))
                self.assertIn(BODY_MARKER, ctx.exception.body_excerpt)

    def test_get_app_page_passes_timeout_and_extra_arguments(self):
        self.github.get(PAGE, body='ok')
        app_pages.get_app_page(self.session, PAGE, 9, self.confirm, params={'q': 'x'},
                               headers={'Accept': 'text/fragment+html'})
        self.assertEqual(self.github.timeouts, [9])
        self.assertTrue(self.github.requests[0].url.endswith('?q=x'))
        self.assertEqual(self.github.requests[0].headers['Accept'], 'text/fragment+html')


class GetPageAtTest(_Base):

    PATH = '/organizations/test-org/settings/apps/test-app/advanced'

    def _get_at(self, path=PATH, **kwargs):
        return app_pages.get_page_at(
            self.session, BASE, path, 'the app page', timeout=5, confirm_access=self.confirm,
            **kwargs)

    def test_returns_page_on_same_path_or_canonical_case_redirect(self):
        self.github.get(PAGE, body='<title>Advanced</title>')
        self.assertEqual(self._get_at().text, '<title>Advanced</title>')
        self.github.reset()
        mixed = BASE + '/Organizations/Test-Org/settings/apps/Test-App/advanced'
        self.github.get(mixed, status=301, headers={'Location': PAGE + '?tab=1'})
        self.github.get(PAGE, body='<title>Canonical</title>')
        self.assertEqual(
            self._get_at('/Organizations/Test-Org/settings/apps/Test-App/advanced').text,
            '<title>Canonical</title>')

    def test_returns_none_on_404(self):
        self.github.get(PAGE, status=404, body='Not Found')
        self.assertIsNone(self._get_at())

    def test_rejects_redirect_to_another_path_or_origin(self):
        for target, expected in (
            (BASE + '/organizations/test-org/settings/apps',
             '/organizations/test-org/settings/apps'),
            ('https://other.example.com' + self.PATH,
             'https://other.example.com' + self.PATH),
            ('http://github.example.com' + self.PATH,
             'http://github.example.com' + self.PATH),
        ):
            with self.subTest(target):
                self.github.reset()
                self.github.get(PAGE, status=302, headers={'Location': target})
                self.github.get(target, body=f'<p>{BODY_MARKER}</p>')
                with self.assertRaisesRegex(
                        forms.PageShapeError,
                        f'redirected to another page \\({expected}\\), not the app page') as ctx:
                    self._get_at()
                self.assertNotIn(BODY_MARKER, str(ctx.exception))
                self.assertIn(BODY_MARKER, ctx.exception.body_excerpt)

    def test_rejects_off_origin_path_or_url_before_sending_get(self):
        for bad in (
            'https://evil.example.com/foo',
            'http://github.example.com/foo',
            '//evil.example.com/foo',
        ):
            with self.subTest(bad=bad):
                self.github.reset()
                with self.assertRaisesRegex(
                        forms.PageShapeError, 'Refusing to GET the app page off the GitHub origin'):
                    self._get_at(bad)
                self.assertEqual(self.github.requests, [])

    def test_trailing_slash_base_url_works(self):
        self.github.get(PAGE, body='<title>Advanced</title>')
        page = app_pages.get_page_at(
            self.session, BASE + '/', self.PATH, 'the app page', timeout=5,
            confirm_access=self.confirm)
        self.assertEqual(page.text, '<title>Advanced</title>')

    def test_passes_extra_arguments(self):
        self.github.get(PAGE, body='ok')
        self._get_at(params={'q': 'ent'}, headers={'Accept': 'text/fragment+html'})
        self.assertTrue(self.github.requests[0].url.endswith('?q=ent'))
        self.assertEqual(self.github.requests[0].headers['Accept'], 'text/fragment+html')


class PathMatchingTest(TestCase):

    def test_app_paths(self):
        self.assertEqual(
            app_pages.org_app_path('my-org', 'my-app'),
            '/organizations/my-org/settings/apps/my-app')
        self.assertEqual(
            app_pages.enterprise_app_path('my-ent', 'my-app'),
            '/enterprises/my-ent/settings/apps/my-app')

    def test_check_path_segment(self):
        for valid in ('test-org', 'Test_App.1', 'a'):
            with self.subTest(valid=valid):
                app_pages.check_path_segment('org_name', valid)
        for bad in ('', '.', '..', 'a/b', 'a\\b', 'a?b', 'a#b', 'a%2fb', 'a b', 'a\nb', 'a\x00b',
                    'a\x7fb', None, 123):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, 'org_name must be a GitHub account name'):
                    app_pages.check_path_segment('org_name', bad)

    def test_forms_with_action_ignore_case_and_need_the_method(self):
        doc = forms.parse_page(
            '<form method="post" action="/Organizations/Test-Org/settings/apps/Test-App/transfer">'
            '<input type="hidden" name="_method" value="PUT"></form>'
            '<form method="post" action="/organizations/test-org/settings/apps/test-app/transfer">'
            '<input type="hidden" name="_method" value="delete"></form>'
            '<form method="post" action="https://other.example.com/organizations/test-org/settings'
            '/apps/test-app/transfer"><input type="hidden" name="_method" value="put"></form>'
            '<form action="/organizations/test-org/settings/apps/test-app/transfer">'
            '<input type="hidden" name="_method" value="put"></form>')
        found = app_pages.forms_with_action(
            doc, PAGE, '/organizations/test-org/settings/apps/test-app/transfer', 'put')
        self.assertEqual([f.attrib['action'] for f in found],
                         ['/Organizations/Test-Org/settings/apps/Test-App/transfer'])

    def test_forms_with_action_need_exactly_one_method_entry(self):
        # A submit button named _method adds an entry, so the form isn't a
        # PUT form only.
        action = '/organizations/test-org/settings/apps/test-app/transfer'
        doc = forms.parse_page(
            f'<form method="post" action="{action}"><input type="hidden" name="_method" value="put">'
            '<button type="submit" name="_method" value="delete">Delete</button></form>')
        self.assertEqual(app_pages.forms_with_action(doc, PAGE, action, 'put'), [])

    def test_forms_with_action_need_the_page_origin(self):
        doc = forms.parse_page(
            '<form method="post" action="http://github.example.com/organizations/test-org/settings'
            '/apps/test-app/transfer"><input type="hidden" name="_method" value="put"></form>')
        self.assertEqual(app_pages.forms_with_action(
            doc, PAGE, '/organizations/test-org/settings/apps/test-app/transfer', 'put'), [])

    def test_same_path_folds_ascii_case_only(self):
        self.assertTrue(app_pages.same_path('/A/Kb/', '/a/kB'))
        self.assertFalse(app_pages.same_path('/a/\u212a', '/a/k'))  # Kelvin sign.
        self.assertFalse(app_pages.same_path('/\u017fx', '/sx'))  # Long s.

    def test_transfer_links_are_distinct_same_origin_paths(self):
        doc = forms.parse_page(
            '<a href="/enterprises/test-enterprise/settings/apps/transfers/1">a</a>'
            '<a href="/Enterprises/Test-Enterprise/settings/apps/transfers/1/">b</a>'
            '<a href="https://other.example.com/enterprises/x/settings/apps/transfers/2">c</a>'
            '<a href="http://github.example.com/enterprises/x/settings/apps/transfers/3">c</a>'
            '<a href="/enterprises/test-enterprise/settings/apps/transfers/1/accept">d</a>'
            '<a href="/enterprises/test-enterprise/settings/apps">e</a>'
            '<a href="/enterprises/x/settings/apps/tran\u017ffers/4">f</a>')
        self.assertEqual(app_pages.transfer_links(doc, PAGE),
                         ['/enterprises/test-enterprise/settings/apps/transfers/1'])

    def test_enterprise_transfer_path_pattern(self):
        pattern = app_pages.enterprise_transfer_path_pattern('test.enterprise')
        self.assertTrue(pattern.fullmatch('/Enterprises/TEST.ENTERPRISE/settings/apps/transfers/12'))
        self.assertFalse(pattern.fullmatch('/enterprises/testxenterprise/settings/apps/transfers/12'))
        self.assertFalse(pattern.fullmatch('/enterprises/test.enterprise/settings/apps/transfers/x'))
        self.assertFalse(pattern.fullmatch('/organizations/test.enterprise/settings/apps/transfers/1'))
        # Only ASCII letters match ignoring case: not the long s or the Kelvin
        # sign, which re.I alone would match.
        self.assertFalse(pattern.fullmatch('/enterprises/te\u017ft.enterprise/settings/apps/transfers/1'))
        kube = app_pages.enterprise_transfer_path_pattern('kube')
        self.assertFalse(kube.fullmatch('/enterprises/\u212aube/settings/apps/transfers/1'))

    def test_api_reexports_all_public_exceptions(self):
        self.assertIs(api.FormError, forms.FormError)
        self.assertIs(api.PageShapeError, forms.PageShapeError)
        self.assertIs(api.FormRejectedError, forms.FormRejectedError)
        self.assertIs(api.OutcomeUnknownError, forms.OutcomeUnknownError)
        self.assertIs(api.VerificationError, forms.VerificationError)
        self.assertIs(api.AppNotFoundError, app_pages.AppNotFoundError)
        self.assertIs(api.InvalidAppChangeError, app_pages.InvalidAppChangeError)
        for name in ('FormError', 'PageShapeError', 'FormRejectedError', 'OutcomeUnknownError',
                     'VerificationError', 'AppNotFoundError', 'InvalidAppChangeError',
                     'LoginChallengeError', 'Api', 'create_login_session'):
            self.assertIn(name, api.__all__)
            self.assertTrue(hasattr(api, name))
        for exc in (api.AppNotFoundError, api.InvalidAppChangeError, api.VerificationError,
                    api.LoginChallengeError):
            self.assertTrue(issubclass(exc, api.FormError))


class SubmitAndVerifyTest(_Base):

    def setUp(self):
        super().setUp()
        self.verify = mock.Mock(return_value=(False, 'ownership organization'))

    def _submit(self, baseline=()):
        return app_pages.submit_and_verify(
            self.session, FORM, [('a', 'b')], timeout=5, confirm_access=self.confirm,
            baseline_errors=list(baseline), verify=self.verify, what='the change')

    def _posts(self):
        return [r for r in self.github.requests if r.method == 'POST' and r.url == FORM]

    def test_submit_and_verify_success_ignores_visible_errors(self):
        self.github.post(FORM, body='<div class="flash flash-error">There was a problem...</div>')
        self.verify.return_value = (True, 'ownership enterprise')
        self.assertEqual(self._submit(), 'ownership enterprise')
        self.verify.assert_called_once_with()
        self.assertEqual(self.github.requests[0].body, 'a=b')

    def test_submit_and_verify_new_visible_errors_raise_form_rejected(self):
        self.github.post(FORM, status=422, body=(
            f'<p>{BODY_MARKER}</p><div class="flash flash-error">Notice</div>'
            '<div class="flash flash-error">Name is invalid</div>'))
        with self.assertRaises(forms.FormRejectedError) as ctx:
            self._submit(baseline=['Notice'])
        self.assertEqual(ctx.exception.errors, ['Name is invalid'])
        self.assertNotIn(BODY_MARKER, str(ctx.exception))
        self.assertEqual(ctx.exception.body_excerpt, '')

    def test_submit_and_verify_baseline_errors_alone_raise_verification_error(self):
        self.github.post(FORM, body='<div class="flash flash-error">Notice</div>')
        with self.assertRaisesRegex(forms.VerificationError, 'ownership organization'):
            self._submit(baseline=['Notice'])

    def test_submit_and_verify_redirect_without_errors_raises_verification_error(self):
        self.github.post(FORM, status=302, headers={'Location': PAGE})
        with self.assertRaisesRegex(forms.VerificationError, 'ownership organization'):
            self._submit()
        self.verify.assert_called_once_with()
        self.assertEqual(len(self.github.requests), 1)  # The redirect isn't followed.

    def test_submit_and_verify_4xx_without_errors_raises_page_shape_with_excerpt(self):
        self.github.post(FORM, status=422, body=f'<p>{BODY_MARKER}</p>')
        with self.assertRaisesRegex(forms.PageShapeError, 'client error') as ctx:
            self._submit()
        self.assertIn(BODY_MARKER, ctx.exception.body_excerpt)
        self.assertNotIn(BODY_MARKER, str(ctx.exception))

    def test_submit_and_verify_redirect_to_sign_in_raises_outcome_unknown(self):
        # GitHub isn't expected to act on a POST it redirects to the sign-in
        # page, but nothing confirms that: the outcome is unknown, and the
        # sign-in page is the cause.
        self.github.post(FORM, status=302, headers={'Location': '/login?return_to=x'})
        with self.assertRaisesRegex(forms.OutcomeUnknownError,
                                    'sign-in page.*whether the POST took effect is unknown') as ctx:
            self._submit()
        self.assertNotIsInstance(ctx.exception, api.LoginChallengeError)
        self.assertIs(type(ctx.exception.__cause__), api.LoginChallengeError)
        self.assertIn('sign-in page', str(ctx.exception.__cause__))
        self.assertIn('HTTP 302', ctx.exception.summary)
        self.verify.assert_not_called()
        self.assertEqual(len(self.github.requests), 1)

    def test_check_post_answer_non_3xx_login_page_raises_outcome_unknown(self):
        login_url = BASE + '/login'
        self.github.post(login_url, status=200, body='<title>Sign in</title>')
        response = self.session.post(login_url, data={}, allow_redirects=False, timeout=5)
        with self.assertRaisesRegex(forms.OutcomeUnknownError,
                                    'answered with.*sign-in page.*unknown') as ctx:
            app_pages.check_post_answer(response, FORM, self.confirm)
        self.assertIs(type(ctx.exception.__cause__), api.LoginChallengeError)
        self.assertIn('answered with', str(ctx.exception.__cause__))

    def test_submit_and_verify_sign_in_path_on_another_origin_lets_the_read_decide(self):
        for login in ('https://other.example.com/login', 'http://github.example.com/login'):
            with self.subTest(login):
                self.github.reset()
                self.verify.reset_mock()
                self.github.post(FORM, status=302, headers={'Location': login})
                with self.assertRaises(forms.VerificationError):
                    self._submit()
                self.verify.assert_called_once_with()

    def test_submit_and_verify_redirect_body_errors_do_not_count(self):
        # A redirect's own body isn't shown; only its target's errors count.
        self.github.post(FORM, status=302, headers={'Location': PAGE},
                         body='<div class="flash flash-error">In the redirect body</div>')
        with self.assertRaises(forms.VerificationError):
            self._submit()

    def test_submit_and_verify_vanished_app_after_post_is_outcome_unknown(self):
        self.github.post(FORM, status=422, body='<title>Unprocessable</title>')
        self.verify.side_effect = app_pages.AppNotFoundError('both 404')
        with self.assertRaisesRegex(forms.OutcomeUnknownError, 'found no app.*unknown') as ctx:
            self._submit()
        self.assertNotIn('unchanged', str(ctx.exception))
        self.assertIsInstance(ctx.exception.__cause__, app_pages.AppNotFoundError)

    def test_submit_and_verify_invalid_change_after_post_says_it_may_have_taken_effect(self):
        self.github.post(FORM, status=302, headers={'Location': PAGE})
        self.verify.side_effect = app_pages.InvalidAppChangeError('pending to another account')
        with self.assertRaisesRegex(app_pages.InvalidAppChangeError,
                                    'may have taken effect.*pending to another account') as ctx:
            self._submit()
        self.assertNotIn('unchanged', str(ctx.exception))

    def test_submit_and_verify_unconfirmed_access_after_post_is_outcome_unknown(self):
        self.github.post(FORM, status=302, headers={'Location': '/sessions/sudo'})
        self.github.get(SUDO, body=self.sudo_page)
        self.github.post(SUDO, status=302, headers={'Location': '/sessions/sudo'})
        with self.assertRaisesRegex(forms.OutcomeUnknownError,
                                    "confirm access page, and access couldn't be confirmed, so "
                                    'whether the POST took effect is unknown') as ctx:
            self._submit()
        # The confirmer's own error, unwrapped.
        cause = ctx.exception.__cause__
        self.assertIs(type(cause), api.LoginChallengeError)
        self.assertRegex(str(cause), '^GitHub did not accept the access confirmation')
        self.assertEqual(ctx.exception.summary, cause.summary)
        self.verify.assert_not_called()
        self.assertEqual(self._sent(), [('POST', FORM), ('GET', SUDO), ('POST', SUDO)])

    def test_submit_and_verify_second_confirmation_after_post_is_outcome_unknown(self):
        # The confirmer was already used in this call: its LoginChallengeError
        # is the cause, and nothing is sent.
        self.github.post(FORM, status=302, headers={'Location': '/sessions/sudo'})
        self.confirm.used = True
        with self.assertRaisesRegex(forms.OutcomeUnknownError, 'unknown') as ctx:
            self._submit()
        self.assertIs(type(ctx.exception.__cause__), api.LoginChallengeError)
        self.assertIn('again in the same call', str(ctx.exception.__cause__))
        self.verify.assert_not_called()
        self.assertEqual(self._sent(), [('POST', FORM)])

    def test_submit_and_verify_confirmation_answered_307_and_308_is_outcome_unknown(self):
        for status in (307, 308):
            with self.subTest(status=status):
                self.github.reset()
                self.verify.reset_mock()
                self.confirm = self.gh._access_confirmer(timeout=5)
                self.github.post(FORM, status=302, headers={'Location': '/sessions/sudo'})
                self.github.get(SUDO, body=self.sudo_page)
                self.github.post(SUDO, status=status, headers={'Location': FORM})
                with self.assertRaisesRegex(forms.OutcomeUnknownError, 'sent again') as ctx:
                    self._submit()
                self.assertIs(type(ctx.exception.__cause__), api.LoginChallengeError)
                self.assertIn(f'HTTP {status}', ctx.exception.summary)
                self.verify.assert_not_called()
                self.assertEqual(self._sent(), [('POST', FORM), ('GET', SUDO), ('POST', SUDO)])

    def test_submit_and_verify_confirm_access_answer_confirms_and_signals_restart_without_resend(self):
        self.github.post(FORM, status=302, headers={'Location': '/sessions/sudo'})
        self._add_sudo()
        with self.assertRaises(app_pages.RestartFromStateRead) as ctx:
            self._submit()
        self.assertIn('HTTP 302', ctx.exception.summary)
        self.assertIs(ctx.exception.access_confirmed, True)
        self.assertTrue(self.confirm.used)
        self.verify.assert_not_called()
        self.assertEqual(self._sent(), [('POST', FORM), ('GET', SUDO), ('POST', SUDO)])

    def test_submit_and_verify_in_place_200_confirm_access_confirms_and_signals_restart(self):
        self.github.post(FORM, status=200, body=self.sudo_page)
        self.github.post(SUDO, status=302, headers={'Location': PAGE})
        with self.assertRaises(app_pages.RestartFromStateRead) as ctx:
            self._submit()
        self.assertIn('HTTP 200', ctx.exception.summary)
        self.assertIs(ctx.exception.access_confirmed, True)
        self.assertTrue(self.confirm.used)
        self.verify.assert_not_called()
        self.assertEqual(self._sent(), [('POST', FORM), ('POST', SUDO)])

    def test_classify_post_answer_redirect_uses_extra_errors(self):
        self.github.post(FORM, status=302, headers={'Location': PAGE})
        response = self.session.post(FORM, data={}, allow_redirects=False, timeout=5)
        with self.assertRaises(forms.FormRejectedError) as ctx:
            app_pages.classify_post_answer(
                response, [], self.verify, 'the change',
                extra_errors=['This GitHub App cannot be transferred.'])
        self.assertEqual(ctx.exception.errors, ['This GitHub App cannot be transferred.'])
        self.assertEqual(ctx.exception.body_excerpt, '')

    def test_submit_and_verify_page_posting_back_signals_restart_without_answering_it(self):
        # GitHub renders its confirm access page in place of the POST, with
        # forms that post back to FORM with the POST's fields. Neither the
        # page nor the POST is sent again, the confirmer isn't called, and
        # the state isn't read: the operation starts again from its state
        # read, whose GET gets the page that the confirmer answers.
        confirm = mock.Mock(side_effect=AssertionError('the page was passed to the confirmer'))
        for status in (200, 403):
            with self.subTest(status=status):
                self.github.reset()
                self.verify.reset_mock()
                self.github.post(FORM, status=status, body=self.resubmitting_page)
                with self.assertRaises(app_pages.RestartFromStateRead) as ctx:
                    app_pages.submit_and_verify(
                        self.session, FORM, [('a', 'b')], timeout=5, confirm_access=confirm,
                        baseline_errors=[], verify=self.verify, what='the change')
                self.assertIs(ctx.exception.access_confirmed, False)
                self.assertTrue(ctx.exception.summary.startswith(f'HTTP {status} at {FORM}'),
                                ctx.exception.summary)
                confirm.assert_not_called()
                self.verify.assert_not_called()
                self.assertEqual(self._sent(), [('POST', FORM)])

    def test_submit_and_verify_page_posting_back_elsewhere_is_classified(self):
        # The same page answering a POST to another URL doesn't post back to
        # it, and isn't the page that posts to /sessions/sudo either: the
        # verification read decides, and nothing is answered.
        other = BASE + '/organizations/test-org/settings/apps/test-app/public'
        self.github.post(other, body=self.resubmitting_page)
        with self.assertRaises(forms.VerificationError):
            app_pages.submit_and_verify(
                self.session, other, [('a', 'b')], timeout=5, confirm_access=self.confirm,
                baseline_errors=[], verify=self.verify, what='the change')
        self.assertFalse(self.confirm.used)
        self.assertEqual(self._sent(), [('POST', other)])

    def test_submit_and_verify_failed_confirmation_after_post_raises_outcome_unknown(self):
        # GitHub answered the POST with its confirm access page, so the
        # confirmer's own requests error leaves the POST's outcome unknown;
        # neither POST is resent and the state isn't read.
        for answer, cause in ((dict(body=requests.ReadTimeout('read timed out')),
                               requests.ReadTimeout),
                              (dict(body=requests.ConnectionError('reset')),
                               requests.ConnectionError),
                              (dict(status=502), requests.HTTPError)):
            with self.subTest(cause.__name__):
                self.github.reset()
                self.verify.reset_mock()
                self.github.post(FORM, status=302, headers={'Location': '/sessions/sudo'})
                self.github.get(SUDO, body=self.sudo_page)
                self.github.post(SUDO, **answer)
                self.confirm = self.gh._access_confirmer(timeout=5)
                with self.assertRaisesRegex(forms.OutcomeUnknownError,
                                            'confirm access page.*unknown') as ctx:
                    self._submit()
                self.assertIs(type(ctx.exception.__cause__), cause)
                self.assertIn('HTTP 302', ctx.exception.summary)
                self.verify.assert_not_called()
                self.assertEqual(self._sent(), [('POST', FORM), ('GET', SUDO), ('POST', SUDO)])

    def test_submit_and_verify_rate_limited_confirmation_after_post_raises_outcome_unknown(self):
        # As for a rate-limited read after a POST: the state read that would
        # decide doesn't happen, so the outcome is unknown; the cause is the
        # rate limit.
        for status, headers in ((429, {}), (403, {'Retry-After': '60'})):
            with self.subTest(status=status):
                self.github.reset()
                self.verify.reset_mock()
                self.confirm = self.gh._access_confirmer(timeout=5)
                self.github.post(FORM, status=302, headers={'Location': '/sessions/sudo'})
                self.github.get(SUDO, body=self.sudo_page)
                self.github.post(SUDO, status=status, headers=headers)
                with self.assertRaisesRegex(forms.OutcomeUnknownError,
                                            'confirm access page.*unknown') as ctx:
                    self._submit()
                self.assertIs(type(ctx.exception.__cause__), requests.HTTPError)
                self.assertEqual(ctx.exception.__cause__.response.status_code, status)
                self.verify.assert_not_called()
                self.assertEqual(self._sent(), [('POST', FORM), ('GET', SUDO), ('POST', SUDO)])

    def test_submit_and_verify_429_raises_http_error(self):
        self.github.post(FORM, status=429)
        with self.assertRaises(requests.HTTPError) as ctx:
            self._submit()
        self.assertEqual(ctx.exception.response.status_code, 429)
        self.verify.assert_not_called()

    def test_submit_and_verify_rate_limit_403_raises_http_error(self):
        self.github.post(FORM, status=403, headers={'X-RateLimit-Remaining': '0'})
        with self.assertRaises(requests.HTTPError):
            self._submit()
        self.verify.assert_not_called()

    def test_submit_and_verify_5xx_raises_outcome_unknown(self):
        self.github.post(FORM, status=502)
        with self.assertRaises(forms.OutcomeUnknownError) as ctx:
            self._submit()
        self.assertIn('HTTP 502', ctx.exception.summary)
        self.verify.assert_not_called()
        self.assertEqual(len(self._posts()), 1)

    def test_submit_and_verify_never_sent_post_reraises_request_exception(self):
        self.github.post(FORM, body=requests.ConnectTimeout('connect timed out'))
        with self.assertRaises(requests.ConnectTimeout):
            self._submit()
        self.verify.assert_not_called()

    def test_submit_and_verify_failed_verification_read_raises_outcome_unknown(self):
        for error in (requests.ConnectionError('reset'), forms.PageShapeError('changed'),
                      requests.HTTPError('429')):
            with self.subTest(type(error).__name__):
                self.github.reset()
                self.github.post(FORM, status=302, headers={'Location': PAGE})
                self.verify.side_effect = error
                with self.assertRaisesRegex(forms.OutcomeUnknownError,
                                            'whether it took effect is unknown') as ctx:
                    self._submit()
                self.assertIs(ctx.exception.__cause__, error)

    def test_submit_and_verify_verification_read_on_sign_in_page_raises_outcome_unknown(self):
        self.github.post(FORM, status=302, headers={'Location': PAGE})
        error = api.LoginChallengeError('sign-in page', summary='HTTP 200 at /login',
                                        errors=['Sign in again'])
        self.verify.side_effect = error
        with self.assertRaisesRegex(forms.OutcomeUnknownError,
                                    're-reading the state failed, so whether it took effect is '
                                    'unknown: sign-in page') as ctx:
            self._submit()
        self.assertNotIsInstance(ctx.exception, api.LoginChallengeError)
        self.assertIs(ctx.exception.__cause__, error)
        self.assertEqual((ctx.exception.summary, ctx.exception.errors),
                         ('HTTP 200 at /login', ['Sign in again']))
        self.assertEqual(len(self._posts()), 1)

    def test_submit_and_verify_never_resends_post(self):
        answers = [
            (dict(status=500), forms.OutcomeUnknownError),
            (dict(status=429), requests.HTTPError),
            (dict(status=302, headers={'Location': '/login'}), forms.OutcomeUnknownError),
            (dict(status=422), forms.PageShapeError),
            (dict(status=302, headers={'Location': PAGE}), forms.VerificationError),
            (dict(body='ok'), forms.VerificationError),
        ]
        for answer, error in answers:
            with self.subTest(answer):
                self.github.reset()
                self.github.post(FORM, **answer)
                with self.assertRaises(error):
                    self._submit()
                self.assertEqual(len(self._posts()), 1)
