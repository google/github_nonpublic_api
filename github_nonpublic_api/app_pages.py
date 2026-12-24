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

"""Reads and submits GitHub App settings pages (internal).

The helpers that `Api`'s GitHub App operations share: app paths and
case-insensitive matchers for them, GET helpers (`get_app_page`,
`get_page_at`) that answer GitHub's confirm access page, and one submission
classified against a verification read (`submit_and_verify`).

Callers import the exceptions from `api`, which re-exports them; this module
is not a public interface.
"""

from __future__ import annotations

import re
from typing import Callable, Optional, Tuple, TypeVar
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
    have taken effect (see `read_after_post`)."""


class RestartFromStateRead(Exception):
    """GitHub answered a POST with its confirm access page. The operation
    starts again from its state read; the POST is not resent. Never escapes
    an operation.

    `access_confirmed` tells whether access has been confirmed: True after
    the confirmer answered the page; False if the page's forms post back to
    the POST's own action (`AuthPage.RESUBMITTING_CONFIRM_ACCESS`), so that
    it is never answered, and the state read's GET is expected to be
    answered with the confirm access page that the confirmer answers.
    `summary` is the summary of the POST's answer."""

    def __init__(self, summary: str = "", access_confirmed: bool = True):
        super().__init__(summary)
        self.summary = summary
        self.access_confirmed = access_confirmed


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


# A transfer page's path, for any owner. re.ASCII: without it, re.I also
# matches non-ASCII letters such as the long s and the Kelvin sign.
_TRANSFER_PATH_TAIL = re.compile(r"/settings/apps/transfers/[0-9]+$", re.I | re.ASCII)


def enterprise_transfer_path_pattern(enterprise_slug: str):
    """Matches the path of a transfer page for a transfer to
    `enterprise_slug`, ignoring ASCII case."""
    return re.compile(
        rf"^/enterprises/{re.escape(enterprise_slug)}/settings/apps/transfers/[0-9]+$",
        re.I | re.ASCII,
    )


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


def transfer_links(doc, page_url: str) -> list:
    """The distinct paths (ignoring ASCII case) of the links in `doc` to a
    transfer page on `page_url`'s origin, as rendered."""
    paths: list[str] = []
    for link in doc.iter("a"):
        href = link.attrib.get("href")
        if not href:
            continue
        url = urljoin(page_url, href)
        path = urlparse(url).path.rstrip("/")
        if (
            forms.same_origin(url, page_url)
            and _TRANSFER_PATH_TAIL.search(path)
            and not any(same_path(path, p) for p in paths)
        ):
            paths.append(path)
    return paths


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


def check_post_answer(
    response: requests.Response,
    submit_url: str,
    confirm_access: Callable[[requests.Response], None],
) -> None:
    """Steps that come before reading the state again after a POST.

    GitHub may have acted on the POST, so every failure here that leaves
    its outcome undecided is `forms.OutcomeUnknownError`, never
    `LoginChallengeError`: calling the operation again reads the state
    before submitting anything, and raises `LoginChallengeError` then if
    signing in or confirming access still fails.

    Raises:
        RestartFromStateRead: GitHub answered with its confirm access page:
            start the operation again from its state read, without resending
            the POST. Either the page was a redirect to it on the same
            origin, or the page in place with forms that post to the confirm
            access path, and access is now confirmed (`access_confirmed` is
            True); or it was the page in place with forms that post back to
            the POST's own action, carrying its fields
            (`AuthPage.RESUBMITTING_CONFIRM_ACCESS`), which is never
            answered, since that would send the POST again with the
            credential (`access_confirmed` is False; the state read's GET is
            then expected to be answered with the confirm access page that
            the confirmer answers).
        forms.OutcomeUnknownError: GitHub isn't expected to act on a POST
            it answers in these ways, but nothing confirms that it didn't,
            and the state read that would decide doesn't happen:
            GitHub answered with or redirected to its sign-in page on the
            same origin (the `__cause__` is a `LoginChallengeError` saying
            so); or it answered with its confirm access page and access
            couldn't be confirmed: the confirmer raised `LoginChallengeError`
            (for example, GitHub rejected the confirmation, answered with a
            307 or 308 redirect, or the confirmer was already used in this
            call) or a `requests` error (the confirmation got no answer, a
            5xx or a rate limit, or the page couldn't be fetched), which is
            the `__cause__`.
        requests.HTTPError: GitHub rate limited the POST itself (429, or a
            403 with rate-limit signals), so it didn't act on it.
    """
    on_origin = forms.same_origin(response.url, submit_url)
    auth_page = classify_auth_page(response) if on_origin else AuthPage.NONE
    if auth_page is AuthPage.RESUBMITTING_CONFIRM_ACCESS:
        raise RestartFromStateRead(forms.response_summary(response), access_confirmed=False)
    if auth_page is AuthPage.CONFIRM_ACCESS:
        summary = forms.response_summary(response)
        try:
            confirm_access(response)
        except LoginChallengeError as e:
            raise forms.OutcomeUnknownError(
                f"POST {submit_url} was answered with GitHub's confirm access page, and access "
                f"couldn't be confirmed, so whether the POST took effect is unknown: {e}",
                summary=e.summary,
                errors=e.errors,
            ) from e
        except requests.RequestException as e:
            # Also a rate limit: as on the read after a POST, the outcome is
            # what the caller needs to know; the cause tells why.
            raise forms.OutcomeUnknownError(
                f"POST {submit_url} was answered with GitHub's confirm access page, but confirming "
                f"access failed, so whether the POST took effect is unknown: {e}",
                summary=summary,
            ) from e
        raise RestartFromStateRead(summary)
    if auth_page is AuthPage.LOGIN:
        summary = forms.response_summary(response)
        how = "redirected to" if 300 <= response.status_code < 400 else "answered with"
        cause = LoginChallengeError(
            f"POST {submit_url} was {how} GitHub's sign-in page: {summary}",
            summary=summary,
        )
        raise forms.OutcomeUnknownError(
            f"POST {submit_url} was {how} GitHub's sign-in page. GitHub isn't expected "
            f"to act on a POST it answers this way, but nothing confirms that, so whether the "
            f"POST took effect is unknown; call again, after signing in if needed: {summary}",
            summary=summary,
        ) from cause
    if forms.is_retryable(response):
        response.raise_for_status()


# A verification callable reads the state again and returns whether the
# target state holds, and a short description of the state it found.
Verify = Callable[[], Tuple[bool, str]]
_T = TypeVar("_T")


def read_after_post(read: Callable[[], _T], what: str, summary: str) -> _T:
    """Runs `read`, a GET-only read, after `what` was answered (with
    `summary`).

    Raises:
        InvalidAppChangeError: The read shows that the change can't be
            applied (for example, a transfer to another account is
            pending); `what` may have taken effect.
        forms.OutcomeUnknownError: The read found no app (`AppNotFoundError`
            is its `__cause__`), landed on GitHub's sign-in page or couldn't
            confirm access (the `LoginChallengeError` is its `__cause__`),
            or failed in any other way (transport, rate limit, unexpected
            status), so whether `what` took effect is unknown.
    """
    try:
        return read()
    except AppNotFoundError as e:
        raise forms.OutcomeUnknownError(
            f"{what} was answered ({summary}), but re-reading the state found no app, so whether "
            f"it took effect is unknown: {e}",
            summary=summary,
        ) from e
    except InvalidAppChangeError as e:
        raise InvalidAppChangeError(
            f"{what} was answered ({summary}), and it may have taken effect, but re-reading the "
            f"state shows that the change can't be applied: {e}",
            summary=e.summary,
            errors=e.errors,
        ) from e
    except LoginChallengeError as e:
        raise forms.OutcomeUnknownError(
            f"{what} was answered ({summary}), but re-reading the state failed, so whether it "
            f"took effect is unknown: {e}",
            summary=e.summary,
            errors=e.errors,
        ) from e
    except (requests.RequestException, forms.PageShapeError) as e:
        raise forms.OutcomeUnknownError(
            f"{what} was answered ({summary}), but re-reading the state failed, so whether it "
            f"took effect is unknown: {e}",
            summary=summary,
        ) from e


def classify_post_answer(
    response: requests.Response,
    baseline_errors: list,
    verify: Verify,
    what: str,
    extra_errors: Optional[list] = None,
) -> str:
    """Decides the outcome of a POST from a verification read.

    `baseline_errors` are the visible errors (`forms.page_errors`) of the
    page the form came from; GitHub shows permanent notices with the same
    markup, so only new ones count. For a redirect, which is not followed,
    `extra_errors` are the errors the caller read from its target instead.

    Returns:
        The description of the state the verification read found, if the
        target state holds. Visible errors on the answer are then ignored.

    Raises:
        InvalidAppChangeError, forms.OutcomeUnknownError: See
            `read_after_post`.
        forms.FormRejectedError: The target state doesn't hold and the
            answer shows new visible errors (for a redirect, `extra_errors`).
        forms.PageShapeError: The target state doesn't hold, and the answer
            is a client error (4xx) without new visible errors. Its
            `body_excerpt` holds a redacted excerpt of the answer.
        forms.VerificationError: The target state doesn't hold, and the
            answer was neither an error nor carried visible errors.

        None of these says that the state is unchanged: the verification
        read only shows that the target state doesn't hold, and the state
        it found (for example, after a Complete transfer POST, a transfer
        that is no longer pending) may differ from the one before the POST.
    """
    summary = forms.response_summary(response)
    holds, state = read_after_post(verify, what, summary)
    if holds:
        return state
    if 300 <= response.status_code < 400:
        new_errors = list(extra_errors or [])
    else:
        new_errors = [e for e in forms.page_errors(response.text) if e not in baseline_errors]
    if new_errors:
        raise forms.FormRejectedError(
            f"GitHub rejected {what}: {summary}. Visible errors: {'; '.join(new_errors)}.",
            summary=summary,
            errors=new_errors,
        )
    if 400 <= response.status_code < 500:
        raise forms.PageShapeError(
            f"GitHub answered {what} with a client error and no new visible errors, and "
            f"re-reading shows it did not take effect ({state}): {summary}.",
            summary=summary,
            body_excerpt=forms.redacted_body_excerpt(response.text),
        )
    raise forms.VerificationError(
        f"GitHub answered {what} without an error ({summary}), but re-reading shows it did not "
        f"take effect: {state}.",
        summary=summary,
    )


def submit_and_verify(
    session: requests.Session,
    submit_url: str,
    data,
    *,
    timeout: int,
    confirm_access: Callable[[requests.Response], None],
    baseline_errors: list,
    verify: Verify,
    what: str,
) -> str:
    """Submits one serialized form once, without following redirects, and
    decides the outcome by reading the state again.

    Returns:
        The description of the state found, if the target state holds.

    Raises:
        forms.OutcomeUnknownError: The POST may have been sent, but no answer
            or a 5xx came back; GitHub redirected it to its sign-in page or
            confirming access on its answer failed (see
            `check_post_answer`); or the verification read failed, including
            on the sign-in or confirm access page (see `read_after_post`).
            Never `LoginChallengeError`: that is raised only before a POST.
        requests.RequestException: The POST was never sent.
        RestartFromStateRead, requests.HTTPError: See
            `check_post_answer`.
        forms.FormRejectedError, forms.PageShapeError,
            forms.VerificationError, InvalidAppChangeError: See
            `classify_post_answer`.
    """
    response = forms.submit_once(session, submit_url, data=data, allow_redirects=False, timeout=timeout)
    check_post_answer(response, submit_url, confirm_access)
    return classify_post_answer(response, baseline_errors, verify, what)
