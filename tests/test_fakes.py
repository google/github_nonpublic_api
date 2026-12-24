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

"""Unit tests for tests/fakes.py."""

import unittest

import requests

from tests.fakes import FakeGitHub


class FakeGitHubTest(unittest.TestCase):

    def setUp(self):
        self.github = FakeGitHub(self)
        self.session = requests.Session()

    def test_records_request_copy_unaffected_by_later_body_redaction(self):
        self.github.post('https://github.example.com/submit', body='ok')
        response = self.session.post(
            'https://github.example.com/submit', data={'secret': 'topsecret'})
        response.request.body = None
        self.assertEqual(len(self.github.requests), 1)
        self.assertIn('topsecret', self.github.requests[0].body)

    def test_no_answer_attaches_request_to_connection_error(self):
        with self.assertRaises(requests.ConnectionError) as ctx:
            self.session.post('https://github.example.com/missing', data={'a': '1'})
        self.assertIsNotNone(ctx.exception.request)
        self.assertEqual(ctx.exception.request.url, 'https://github.example.com/missing')
        self.assertEqual(ctx.exception.request.body, 'a=1')

    def test_request_exception_instance_attaches_fresh_request_on_repeat(self):
        error = requests.ReadTimeout('timed out')
        self.github.post('https://github.example.com/slow', body=error)
        with self.assertRaises(requests.ReadTimeout) as first:
            self.session.post('https://github.example.com/slow', data={'attempt': '1'})
        self.assertEqual(first.exception.request.body, 'attempt=1')
        first.exception.request.body = None

        with self.assertRaises(requests.ReadTimeout) as second:
            self.session.post('https://github.example.com/slow', data={'attempt': '2'})
        self.assertEqual(second.exception.request.body, 'attempt=2')

    def test_request_exception_preserves_prebound_request(self):
        prebound = requests.Request('GET', 'https://github.example.com/original').prepare()
        error = requests.ReadTimeout('timed out', request=prebound)
        self.github.post('https://github.example.com/slow', body=error)
        for attempt in ('1', '2'):
            with self.subTest(attempt=attempt):
                with self.assertRaises(requests.ReadTimeout) as ctx:
                    self.session.post('https://github.example.com/slow', data={'attempt': attempt})
                self.assertIs(ctx.exception.request, prebound)

    def test_callable_body_attaches_request_unless_prebound(self):
        self.github.post(
            'https://github.example.com/dyn',
            body=lambda _req: requests.ReadTimeout('dynamic'),
        )
        with self.assertRaises(requests.ReadTimeout) as ctx:
            self.session.post('https://github.example.com/dyn', data={'k': 'v'})
        self.assertIsNotNone(ctx.exception.request)
        self.assertEqual(ctx.exception.request.body, 'k=v')

        prebound = requests.Request('GET', 'https://github.example.com/pre').prepare()
        self.github.post(
            'https://github.example.com/dyn-pre',
            body=lambda _req: requests.ReadTimeout('dynamic', request=prebound),
        )
        with self.assertRaises(requests.ReadTimeout) as ctx:
            self.session.post('https://github.example.com/dyn-pre', data={'k': 'v'})
        self.assertIs(ctx.exception.request, prebound)

    def test_callable_returning_non_exception_raises_type_error(self):
        self.github.get('https://github.example.com/bad', body=lambda _req: 'not-an-exception')
        with self.assertRaises(TypeError):
            self.session.get('https://github.example.com/bad')


if __name__ == '__main__':
    unittest.main()
