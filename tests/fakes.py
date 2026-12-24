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

"""Test doubles shared by the unit tests."""

import http
import io
from unittest import TestCase, mock

import requests
import urllib3


class FakeGitHub:
    """Answers the requests that any requests.Session sends, in place of
    GitHub's web server.

    It replaces `HTTPAdapter.send`, the transport under every session, with
    unittest.mock, so nothing reaches the network while requests itself
    still follows redirects and records the response history. Answers are
    matched by method and by URL without its query string. A URL's answers
    are given in the order they were added, the last one repeating; a
    request with no answer raises `requests.ConnectionError`.

    Like requests' own adapter, it attaches the `PreparedRequest` sent, body
    included, to its answers and to the `requests` errors it raises.
    `self.requests` records a copy of each request as it was sent, so a caller
    that later clears a request's body doesn't change what was recorded.
    """

    def __init__(self, test_case: TestCase):
        self._answers = {}
        # A copy of every request sent, and the timeout it was sent with, in
        # order.
        self.requests = []
        self.timeouts = []
        patcher = mock.patch.object(requests.adapters.HTTPAdapter, 'send', autospec=True,
                                    side_effect=self._send)
        patcher.start()
        test_case.addCleanup(patcher.stop)

    def reset(self):
        self._answers.clear()
        self.requests.clear()
        self.timeouts.clear()

    def add(self, method, url, body='', status=200, headers=None):
        """Answers `method` `url` with `status`, `headers` and `body`, or by
        raising `body` if it is an exception, or the exception `body(request)`
        returns if it is callable."""
        prebound = isinstance(body, requests.RequestException) and body.request is not None
        self._answers.setdefault((method, url), []).append(
            (body, status, headers or {}, prebound)
        )

    def get(self, url, **kwargs):
        self.add('GET', url, **kwargs)

    def post(self, url, **kwargs):
        self.add('POST', url, **kwargs)

    def _send(self, adapter, request, **kwargs):
        self.requests.append(request.copy())
        self.timeouts.append(kwargs.get('timeout'))
        answers = self._answers.get((request.method, request.url.split('?')[0]))
        if not answers:
            raise requests.ConnectionError(
                f'FakeGitHub has no answer for {request.method} {request.url}',
                request=request,
            )
        body, status, headers, prebound = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(body, Exception):
            if isinstance(body, requests.RequestException) and not prebound:
                # As requests' own adapter does, attach the request that
                # failed, with its body.
                body.request = request
            raise body
        if callable(body):
            error = body(request)
            if isinstance(error, requests.RequestException) and error.request is None:
                error.request = request
            raise error
        headers = {'Content-Type': 'text/html; charset=utf-8', **headers}
        raw = urllib3.HTTPResponse(body=io.BytesIO(body.encode()), headers=headers,
                                   status=status, reason=http.HTTPStatus(status).phrase,
                                   preload_content=False)
        return adapter.build_response(request, raw)
