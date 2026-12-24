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

"""Reads GitHub App settings pages (internal).

The GET-side helpers that `Api`'s GitHub App operations share: app paths
and case-insensitive matchers for them, and GET helpers (`get_app_page`,
`get_page_at`) that answer GitHub's confirm access page.

Callers import the exceptions from `api`, which re-exports them; this module
is not a public interface.
"""

from __future__ import annotations

import re
from typing import Callable, Optional
from urllib.parse import urljoin, urlparse

import requests

from github_nonpublic_api import forms
from github_nonpublic_api.confirm_access import (
    AuthPage,
    LoginChallengeError,
    classify_auth_page,
    is_login_url,
)


class AppNotFoundError(forms.FormError, LookupError):
    """No app with the slug exists under the owner the operation requires
    (or GitHub answers as if none does: for an organization the signed-in
    user can't administer, it answers the same 404). Raised only before any
    POST that GitHub may have acted on: an app that is gone when the state
    is read after such a POST is reported as `forms.OutcomeUnknownError`."""


class InvalidAppChangeError(forms.FormError, ValueError):
    """The requested change can't be applied to the app as GitHub renders
    it (for example, the app is public). Raised before any POST that GitHub
    may have acted on, or when the state read after such a POST shows that
    the change can't be applied; the message then says that the POST may
    have taken effect."""


# Every app page path is relative to the base URL. GitHub treats account
# names and app slugs case-insensitively, so rendered paths and form actions
# are matched ignoring case.
def org_app_path(org_name: str, app_slug: str) -> str:
    """The path of an organization-owned app's general settings page; its
    other pages are below it (`/advanced`, `/permissions`)."""
    return f"/organizations/{org_name}/settings/apps/{app_slug}"


def enterprise_app_path(enterprise_slug: str, app_slug: str) -> str:
    """The path of an enterprise-owned app's general settings page."""
    return f"/enterprises/{enterprise_slug}/settings/apps/{app_slug}"


# Characters that would change the structure of a URL path built from an
# account name or slug, which GitHub never uses in them.
_NOT_IN_PATH_SEGMENT = re.compile(r"[/\\?#%\s\x00-\x1f\x7f]")


def check_path_segment(argument: str, value: str) -> None:
    """Raises ValueError, before any request, if `value` (the argument
    named `argument`) is not usable as one segment of an app page path:
    it is empty, "." or "..", or contains a slash, backslash, "?", "#",
    "%", whitespace or a control character."""
    if not isinstance(value, str) or value in ("", ".", "..") or _NOT_IN_PATH_SEGMENT.search(value):
        raise ValueError(f"{argument} must be a GitHub account name or slug, got {value!r}")


def same_path(path: str, other_path: str) -> bool:
    """True if two URL paths are equal, ignoring ASCII case and a trailing
    slash."""
    return forms.ascii_lower(path.rstrip("/")) == forms.ascii_lower(other_path.rstrip("/"))


def forms_with_action(doc, page_url: str, path: str, method: str) -> list:
    """The POST forms in `doc` whose action is `path` on `page_url`'s origin
    (ignoring ASCII case and the query) and that a browser submits with
    exactly one Rails `_method` entry, set to `method` (for example
    "put")."""
    found = []
    for form in doc.findall(".//form"):
        action = forms.action_url(form, page_url)
        if (form.attrib.get("method") or "get").lower() != "post":
            continue
        if not forms.same_origin(action, page_url) or not same_path(urlparse(action).path, path):
            continue
        methods = [
            forms.ascii_lower(v) for n, v in forms.browser_form_data(doc, form) if n == "_method"
        ]
        if methods == [forms.ascii_lower(method)]:
            found.append(form)
    return found


def page_shape_error(message: str, response: requests.Response) -> forms.PageShapeError:
    """A `forms.PageShapeError` for `response` with its summary and redacted
    body excerpt."""
    summary = forms.response_summary(response)
    return forms.PageShapeError(
        f"{message}: {summary}.",
        summary=summary,
        body_excerpt=forms.redacted_body_excerpt(response.text),
    )


def get_app_page(
    session: requests.Session,
    url: str,
    timeout: int,
    confirm_access: Callable[[requests.Response], None],
    *,
    max_retries: int = forms.MAX_RETRIES,
    max_delay: float = forms.MAX_DELAY_SECONDS,
    **kwargs,
) -> Optional[requests.Response]:
    """GETs a page with `forms.request_with_retry`, following redirects.

    If GitHub answers with its confirm access page (by a redirect or in
    place), passes it to `confirm_access`, the operation's confirmer, and
    sends the GET once more. Extra keyword arguments (such as `params` or
    `headers`) are passed to the request.

    Returns:
        The 200 response, or None if GitHub answered 404 at `url`'s path
        itself (after redirects, if any, to that path on its origin).

    Raises:
        LoginChallengeError: GitHub answered with its sign-in page (also with
            a 404 there or at its confirm access path), asked to confirm
            access again right after a confirmation, or access couldn't be
            confirmed, including a confirm access page whose forms post back
            to the page asked for (`AuthPage.RESUBMITTING_CONFIRM_ACCESS`),
            which is never answered.
        requests.HTTPError: Retries on a rate limit or server error were
            exhausted, or confirming access was rate limited or answered
            with a server error; its `response` is the last answer.
        forms.PageShapeError: GitHub answered any other status, including a
            404 at another page that a redirect led to.
        requests.RequestException: The request failed, or confirming access
            got no answer.
    """
    confirmed = False
    while True:
        http_error = None
        try:
            response = forms.request_with_retry(
                session,
                "GET",
                url,
                max_retries=max_retries,
                max_delay=max_delay,
                timeout=timeout,
                **kwargs,
            )
        except requests.HTTPError as e:
            response = e.response
            if response is None or forms.is_retryable(response):
                raise
            http_error = e
            on_origin = forms.same_origin(response.url, url)
            if response.status_code == 404:
                if on_origin and same_path(urlparse(response.url).path, urlparse(url).path):
                    return None
                summary = forms.response_summary(response)
                if on_origin and is_login_url(response.url):
                    raise LoginChallengeError(
                        f"GET {url} was answered with a 404 at GitHub's sign-in or confirm access "
                        f"page: {summary}",
                        summary=summary,
                    ) from e
                raise page_shape_error(
                    f"GET {url} was redirected to another page that answered 404", response
                ) from e
        else:
            on_origin = forms.same_origin(response.url, url)

        auth_page = classify_auth_page(response) if on_origin else AuthPage.NONE
        if auth_page is AuthPage.RESUBMITTING_CONFIRM_ACCESS:
            # Its forms would send the request again with the credential.
            summary = forms.response_summary(response)
            err = LoginChallengeError(
                f"Could not confirm access: GET {url} was answered with GitHub's confirm access "
                f"page, but its forms post back to the page asked for instead of to the confirm "
                f"access path; it is not answered: {summary}",
                summary=summary,
            )
            if http_error is not None:
                raise err from http_error
            raise err
        if auth_page is AuthPage.CONFIRM_ACCESS:
            if confirmed:
                summary = forms.response_summary(response)
                err = LoginChallengeError(
                    f"GitHub asked to confirm access again right after a confirmation: {summary}",
                    summary=summary,
                )
                if http_error is not None:
                    raise err from http_error
                raise err
            confirm_access(response)
            confirmed = True
            continue
        if auth_page is AuthPage.LOGIN:
            summary = forms.response_summary(response)
            err = LoginChallengeError(
                f"GET {url} was answered with GitHub's sign-in page: {summary}", summary=summary
            )
            if http_error is not None:
                raise err from http_error
            raise err
        if http_error is not None:
            raise page_shape_error(
                f"GET {url} answered an unexpected status", response
            ) from http_error
        if response.status_code != 200:
            raise page_shape_error(f"GET {url} answered an unexpected status", response)
        return response


def get_page_at(
    session: requests.Session,
    base_url: str,
    path_or_url: str,
    what: str,
    *,
    timeout: int,
    confirm_access: Callable[[requests.Response], None],
    max_retries: int = forms.MAX_RETRIES,
    max_delay: float = forms.MAX_DELAY_SECONDS,
    **kwargs,
) -> Optional[requests.Response]:
    """GETs `what`, the page at `path_or_url` (resolved against `base_url`),
    or None if it answered 404. Extra keyword arguments are passed to
    `get_app_page`.

    Refuses to send a request if `path_or_url` resolves off `base_url`'s
    origin, and rejects redirects that lead to another origin or path
    (ignoring ASCII case and the query), so an unexpected target or redirect
    cannot silently supply state, suggestions, forms, or flash errors.

    Raises:
        forms.PageShapeError: `path_or_url` resolves off `base_url`'s origin,
            or the answer comes from another page or origin.
        LoginChallengeError, requests.RequestException: See `get_app_page`.
    """
    url = urljoin(base_url.rstrip("/") + "/", path_or_url)
    if not forms.same_origin(url, base_url):
        parsed = urlparse(url)
        where = f"{parsed.scheme}://{parsed.netloc}{parsed.path}" if parsed.netloc else url
        raise forms.PageShapeError(f"Refusing to GET {what} off the GitHub origin ({where})")
    page = get_app_page(
        session,
        url,
        timeout,
        confirm_access,
        max_retries=max_retries,
        max_delay=max_delay,
        **kwargs,
    )
    if page is not None:
        final = urlparse(page.url)
        on_origin = forms.same_origin(page.url, base_url)
        if not (on_origin and same_path(final.path, urlparse(url).path)):
            where = final.path if on_origin else f"{final.scheme}://{final.netloc}{final.path}"
            raise page_shape_error(
                f"GET {urlparse(url).path} was redirected to another page ({where}), not {what}",
                page,
            )
    return page
