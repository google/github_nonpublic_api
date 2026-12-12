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

"""What the forms module sees on the captured GitHub App settings pages.

The shared tests of the GitHub App settings page fixtures: they pin the
shapes of the captured pages that the app_pages helpers, and the operations
built on them, depend on. The fixtures are a GitHub Enterprise Server's
pages of a private organization-owned app (its advanced settings page,
which any operation on that page reads, and the pages of transferring it to
an enterprise) and the enterprise's general page of the app after the
transfer. Operations on other app settings pages add their fixtures and
tests here.
"""

import os
import re
import unittest
from urllib.parse import urlparse

from github_nonpublic_api import app_pages
from github_nonpublic_api import forms
from tests.test_confirm_access import CONFIRM_ACCESS_HTML


def _path(name):
    return os.path.join(os.path.dirname(__file__), name)


APP_SETTINGS_ADVANCED_HTML = _path('app_settings_advanced.html')
APP_TRANSFER_SUGGESTIONS_HTML = _path('app_transfer_suggestions.html')
APP_TRANSFER_PENDING_ADVANCED_HTML = _path('app_transfer_pending_advanced.html')
APP_TRANSFER_PAGE_HTML = _path('app_transfer_page.html')
APP_TRANSFER_REFUSED_HTML = _path('app_transfer_refused.html')
APP_ENTERPRISE_SETTINGS_GENERAL_HTML = _path('app_enterprise_settings_general.html')

APP_PATH = '/organizations/test-org/settings/apps/test-app'
ENTERPRISE_APP_PATH = '/enterprises/test-enterprise/settings/apps/test-app'
TRANSFER_PATH = '/enterprises/test-enterprise/settings/apps/transfers/1'
TRANSFER_LINK = re.compile(r'/settings/apps/transfers/[0-9]+$')


def _read(path):
    with open(path, encoding='utf-8') as fp:
        return fp.read()


def _page(path):
    return forms.parse_page(_read(path))


def _named(doc, form, name):
    return [c for c in forms.browser_controls(doc, form)[0] if c.attrib.get('name') == name]


def _transfer_links(doc):
    return [a.attrib['href'] for a in doc.iter('a')
            if TRANSFER_LINK.search(urlparse(a.attrib.get('href', '')).path)]


class AdvancedPageTest(unittest.TestCase):
    """/organizations/<org>/settings/apps/<slug>/advanced."""

    def setUp(self):
        self.doc = _page(APP_SETTINGS_ADVANCED_HTML)

    def test_delete_form_asks_for_the_app_name(self):
        form = forms.find_form_by_action(self.doc, APP_PATH, method='delete')
        self.assertIsNotNone(form)
        self.assertEqual(form.attrib.get('method'), 'post')
        verify = _named(self.doc, form, 'verify')
        self.assertEqual(len(verify), 1)
        self.assertIn('required', verify[0].attrib)
        # The name, matched case-insensitively (the app's name was its slug).
        self.assertEqual(verify[0].attrib.get('pattern'), '[tT][eE][sS][tT]-[aA][pP][pP]')
        self.assertEqual(
            forms.browser_form_data(self.doc, form, values={'verify': 'test-app'}),
            [('_method', 'delete'), ('authenticity_token', 'FIXTURE_TOKEN'),
             ('verify', 'test-app')])

    def test_delete_form_is_the_only_form_for_the_app_path(self):
        self.assertIsNone(forms.find_form_by_action(self.doc, APP_PATH, method='put'))
        actions = [f.attrib.get('action') for f in self.doc.findall('.//form')]
        self.assertEqual(actions.count(APP_PATH), 1)

    def test_private_app_offers_make_public(self):
        form = forms.find_form_by_action(self.doc, APP_PATH + '/public', method='put')
        self.assertIsNotNone(form)

    def test_transfer_form_shape(self):
        transfer_forms = app_pages.forms_with_action(
            self.doc, 'https://github.example.com' + APP_PATH + '/advanced',
            APP_PATH + '/transfer', 'put')
        self.assertEqual(len(transfer_forms), 1)
        form = transfer_forms[0]
        self.assertEqual(form.attrib.get('method'), 'post')
        # The name confirmation input has no name, so it is never submitted.
        self.assertEqual(
            forms.browser_form_data(self.doc, form, values={'transfer_to': 'Business/0'}),
            [('_method', 'put'), ('authenticity_token', 'FIXTURE_TOKEN'),
             ('transfer_to', 'Business/0')])
        completes = [e for e in form.iter() if e.tag == 'auto-complete']
        self.assertEqual(len(completes), 1)
        self.assertEqual(completes[0].attrib.get('src'), APP_PATH + '/transfer_suggestions')
        self.assertEqual([i.attrib.get('name') for i in completes[0].iter('input')],
                         ['transfer_to'])

    def test_no_transfer_link(self):
        self.assertEqual(_transfer_links(self.doc), [])

    def test_no_visible_errors_or_flash_errors(self):
        html = _read(APP_SETTINGS_ADVANCED_HTML)
        self.assertEqual(forms.page_errors(html), [])
        self.assertEqual(forms.flash_errors(html), [])


class TransferSuggestionsTest(unittest.TestCase):
    """/organizations/<org>/settings/apps/<slug>/transfer_suggestions?q=<enterprise>."""

    def test_enterprise_entry_identifies_account_type(self):
        doc = _page(APP_TRANSFER_SUGGESTIONS_HTML)
        items = [e for e in doc.iter()
                 if 'js-transfer-target-autocomplete-item' in (e.attrib.get('class') or '').split()]
        self.assertEqual(len(items), 1)
        options = [e for e in items[0].iter() if e.attrib.get('role') == 'option']
        self.assertEqual([o.attrib.get('data-autocomplete-value') for o in options],
                         ['test-enterprise'])
        badges = [e for e in items[0].iter()
                  if 'js-transfer-selection-badge' in (e.attrib.get('class') or '').split()]
        self.assertEqual(len(badges), 1)
        self.assertEqual([e.attrib['data-transfer-to'] for e in badges[0].iter()
                          if 'data-transfer-to' in e.attrib], ['Business/0'])
        # The badge has no form control: page script copies its value.
        self.assertEqual([e for e in badges[0].iter() if e.tag in ('input', 'select')], [])


class TransferFlowPagesTest(unittest.TestCase):
    """The pages of a transfer to an enterprise."""

    def test_pending_advanced_page_links_one_transfer_page(self):
        doc = _page(APP_TRANSFER_PENDING_ADVANCED_HTML)
        self.assertEqual(set(_transfer_links(doc)), {TRANSFER_PATH})
        self.assertEqual(
            app_pages.transfer_links(doc, 'https://github.example.com' + APP_PATH + '/advanced'),
            [TRANSFER_PATH])
        self.assertTrue(app_pages.enterprise_transfer_path_pattern('test-enterprise').match(
            TRANSFER_PATH))

    def test_pending_advanced_page_has_no_transfer_form_but_make_public(self):
        doc = _page(APP_TRANSFER_PENDING_ADVANCED_HTML)
        page_url = 'https://github.example.com' + APP_PATH + '/advanced'
        self.assertEqual(app_pages.forms_with_action(doc, page_url, APP_PATH + '/transfer', 'put'),
                         [])
        self.assertEqual([e for e in doc.iter() if e.tag == 'auto-complete'], [])
        self.assertEqual(
            len(app_pages.forms_with_action(doc, page_url, APP_PATH + '/public', 'put')), 1)
        # The banner's Cancel transfer form.
        self.assertEqual(
            len(app_pages.forms_with_action(doc, page_url, TRANSFER_PATH, 'delete')), 1)

    def test_transfer_page_has_one_accept_form(self):
        doc = _page(APP_TRANSFER_PAGE_HTML)
        page_url = 'https://github.example.com' + TRANSFER_PATH
        accept = app_pages.forms_with_action(doc, page_url, TRANSFER_PATH + '/accept', 'put')
        self.assertEqual(len(accept), 1)
        self.assertEqual(forms.browser_form_data(doc, accept[0]),
                         [('_method', 'put'), ('authenticity_token', 'FIXTURE_TOKEN')])

    def test_transfer_page_cancel_form_is_not_selected(self):
        doc = _page(APP_TRANSFER_PAGE_HTML)
        page_url = 'https://github.example.com' + TRANSFER_PATH
        cancel = forms.find_form_by_action(doc, TRANSFER_PATH, method='delete')
        self.assertIsNotNone(cancel)
        accept = app_pages.forms_with_action(doc, page_url, TRANSFER_PATH + '/accept', 'put')
        self.assertNotIn(cancel, accept)
        self.assertEqual(app_pages.forms_with_action(doc, page_url, TRANSFER_PATH, 'put'), [])

    def test_refused_flash_is_in_flash_container(self):
        html = _read(APP_TRANSFER_REFUSED_HTML)
        self.assertEqual(forms.flash_errors(html), ['This GitHub App cannot be transferred.'])
        self.assertEqual(forms.page_errors(html), [
            'This GitHub App cannot be transferred.', 'There was a problem...'])

    def test_flow_pages_have_no_flash_errors(self):
        for path in (APP_SETTINGS_ADVANCED_HTML, APP_TRANSFER_PENDING_ADVANCED_HTML,
                     APP_TRANSFER_PAGE_HTML, APP_ENTERPRISE_SETTINGS_GENERAL_HTML):
            with self.subTest(os.path.basename(path)):
                self.assertEqual(forms.flash_errors(_read(path)), [])


class EnterpriseGeneralPageTest(unittest.TestCase):
    """/enterprises/<enterprise>/settings/apps/<slug> of an enterprise-owned app."""

    PAGE_URL = 'https://github.example.com' + ENTERPRISE_APP_PATH

    def setUp(self):
        self.doc = _page(APP_ENTERPRISE_SETTINGS_GENERAL_HTML)

    def test_has_one_basic_information_form(self):
        found = app_pages.forms_with_action(self.doc, self.PAGE_URL, ENTERPRISE_APP_PATH, 'put')
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].attrib.get('id'), 'edit_integration_0')
        self.assertEqual(found[0].attrib.get('method'), 'post')
        self.assertEqual(
            [name for name, _ in forms.browser_form_data(self.doc, found[0])],
            ['_method', 'authenticity_token', 'integration[name]', 'integration[description]',
             'integration[url]', 'commit'])

    def test_basic_information_form_matched_ignoring_case_and_only_for_this_path(self):
        for path, count in ((ENTERPRISE_APP_PATH.upper(), 1),
                            ('/enterprises/Test-Enterprise/settings/apps/Test-App', 1),
                            ('/enterprises/other-enterprise/settings/apps/test-app', 0),
                            ('/enterprises/test-enterprise/settings/apps/other-app', 0),
                            (APP_PATH, 0)):
            with self.subTest(path):
                self.assertEqual(
                    len(app_pages.forms_with_action(self.doc, self.PAGE_URL, path, 'put')), count)

    def test_owned_by_the_enterprise(self):
        owners = [a.attrib.get('href') for a in self.doc.iter('a')
                  if (a.text or '').strip() == '@test-enterprise']
        self.assertEqual(owners, ['/enterprises/test-enterprise'])

    def test_no_visible_errors(self):
        self.assertEqual(forms.page_errors(_read(APP_ENTERPRISE_SETTINGS_GENERAL_HTML)), [])

    def test_other_pages_have_no_basic_information_form_for_the_enterprise_path(self):
        # Only the enterprise's general page has it: not the organization's
        # pages, the transfer pages, the confirm access page, the
        # enterprise's advanced page (which has a DELETE to the same path)
        # or the organization's general page (whose PUT goes to the
        # organization's path).
        advanced = _read(APP_SETTINGS_ADVANCED_HTML)
        general = _read(APP_ENTERPRISE_SETTINGS_GENERAL_HTML)
        pages = {
            os.path.basename(path): _read(path)
            for path in (APP_SETTINGS_ADVANCED_HTML, APP_TRANSFER_SUGGESTIONS_HTML,
                         APP_TRANSFER_PENDING_ADVANCED_HTML, APP_TRANSFER_PAGE_HTML,
                         APP_TRANSFER_REFUSED_HTML, CONFIRM_ACCESS_HTML)}
        pages['enterprise advanced page'] = advanced.replace(
            '/organizations/test-org/', '/enterprises/test-enterprise/')
        pages['organization general page'] = general.replace(ENTERPRISE_APP_PATH, APP_PATH)
        for name, html in pages.items():
            with self.subTest(name):
                self.assertEqual(app_pages.forms_with_action(
                    forms.parse_page(html), self.PAGE_URL, ENTERPRISE_APP_PATH, 'put'), [])
        enterprise_advanced = forms.parse_page(pages['enterprise advanced page'])
        self.assertEqual(len(app_pages.forms_with_action(
            enterprise_advanced, self.PAGE_URL, ENTERPRISE_APP_PATH, 'delete')), 1)


if __name__ == '__main__':
    unittest.main()
