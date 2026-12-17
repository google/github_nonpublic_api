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

"""Reads and submits a GitHub App's settings pages (internal).

The helpers that `Api`'s GitHub App operations share: app paths and
case-insensitive matchers for them, a GET that answers GitHub's confirm
access page (`get_app_page`), one submission classified against a
verification read (`submit_and_verify`), and the transfer of an
organization-owned app to an enterprise.

Callers import the exceptions from `api`, which re-exports them; this module
is not a public interface.
"""

from __future__ import annotations

import dataclasses
import enum
import re
from typing import Callable, Optional, Tuple, TypeVar
from urllib.parse import urljoin, urlparse

import requests
from absl import logging

from github_nonpublic_api import forms


class AppNotFoundError(forms.FormError, LookupError):
    """No app with the slug exists under the owner the operation requires
    (or GitHub answers as if none does: for an organization the signed-in
    user can't administer, it answers the same 404). Raised only before any
    POST that GitHub may have acted on: an app that is gone when the state
    is read after such a POST is reported as `forms.OutcomeUnknownError`
    (see `read_after_post`)."""


class InvalidAppChangeError(forms.FormError, ValueError):
    """The requested change can't be applied to the app as GitHub renders
    it (for example, the app is public). Raised before any POST that GitHub
    may have acted on, or when the state read after such a POST shows that
    the change can't be applied; the message then says that the POST may
    have taken effect (see `read_after_post`)."""


class _RestartFromStateRead(Exception):
    """GitHub answered a POST with its confirm access page. The operation
    starts again from its state read; the POST is not resent. Never escapes
    an operation.

    `access_confirmed` tells whether access has been confirmed: True after
    the confirmer answered the page; False if the page's forms post back to
    the POST's own action (see `api._is_resubmitting_confirm_access_page`),
    so that it is never answered, and the state read's GET is expected to be
    answered with the confirm access page that the confirmer answers.
    `summary` is the summary of the POST's answer."""

    def __init__(self, summary: str = "", access_confirmed: bool = True):
        super().__init__(summary)
        self.summary = summary
        self.access_confirmed = access_confirmed


def _api():
    """Lazily imports `github_nonpublic_api.api` to avoid a circular import.

    `api` imports `app_pages` at module load time (to re-export its
    exceptions and call its operations), while `app_pages` needs
    `LoginChallengeError` and the login/confirm-access helpers defined later
    in `api`. Importing `api` here defers the lookup until runtime, after
    both modules have finished initializing.
    """
    from github_nonpublic_api import api

    return api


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
# The value GitHub's transfer suggestions carry for an enterprise account.
_ENTERPRISE_TRANSFER_TARGET = re.compile(r"Business/[0-9]+", re.ASCII)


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
        methods = [forms.ascii_lower(v) for n, v in forms.browser_form_data(doc, form) if n == "_method"]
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


def _page_shape_error(message: str, response: requests.Response) -> forms.PageShapeError:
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
            to the page asked for (see
            `api._is_resubmitting_confirm_access_page`), which is never
            answered.
        requests.HTTPError: Retries on a rate limit or server error were
            exhausted, or confirming access was rate limited or answered
            with a server error; its `response` is the last answer.
        forms.PageShapeError: GitHub answered any other status, including a
            404 at another page that a redirect led to.
        forms.OutcomeUnknownError: Raised by `confirm_access`; see
            `api._AccessConfirmer`.
        requests.RequestException: The request failed, or confirming access
            got no answer.
    """
    api = _api()
    confirmed = False
    while True:
        try:
            response = forms.request_with_retry(
                session, "GET", url, max_retries=max_retries, max_delay=max_delay,
                timeout=timeout, **kwargs,
            )
            on_origin = forms.same_origin(response.url, url)
        except requests.HTTPError as e:
            response = e.response
            if response is None or forms.is_retryable(response):
                raise
            on_origin = forms.same_origin(response.url, url)
            if response.status_code == 404:
                if on_origin and same_path(
                    urlparse(response.url).path, urlparse(url).path
                ):
                    return None
                summary = forms.response_summary(response)
                if on_origin and api._is_login_page(response.url):
                    raise api.LoginChallengeError(
                        f"GET {url} was answered with a 404 at GitHub's sign-in or confirm access "
                        f"page: {summary}",
                        summary=summary,
                    ) from e
                raise _page_shape_error(
                    f"GET {url} was redirected to another page that answered 404", response
                ) from e
            if not (
                on_origin
                and (
                    api._is_confirm_access_page(response)
                    or api._is_resubmitting_confirm_access_page(response)
                )
            ):
                raise _page_shape_error(f"GET {url} answered an unexpected status", response) from e
        if on_origin and api._is_resubmitting_confirm_access_page(response):
            # Its forms would send the request again with the credential.
            summary = forms.response_summary(response)
            raise api.LoginChallengeError(
                f"Could not confirm access: GET {url} was answered with GitHub's confirm access "
                f"page, but its forms post back to the page asked for instead of to the confirm "
                f"access path; it is not answered: {summary}",
                summary=summary,
            )
        if on_origin and api._is_confirm_access_page(response):
            if confirmed:
                summary = forms.response_summary(response)
                raise api.LoginChallengeError(
                    f"GitHub asked to confirm access again right after a confirmation: {summary}",
                    summary=summary,
                )
            confirm_access(response)
            confirmed = True
            continue
        if on_origin and api._is_login_page(response.url):
            summary = forms.response_summary(response)
            raise api.LoginChallengeError(
                f"GET {url} was answered with GitHub's sign-in page: {summary}", summary=summary
            )
        if response.status_code != 200:
            raise _page_shape_error(f"GET {url} answered an unexpected status", response)
        return response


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
        _RestartFromStateRead: GitHub answered with its confirm access page:
            start the operation again from its state read, without resending
            the POST. Either the page was a redirect to it on the same
            origin, or the page in place with forms that post to the confirm
            access path, and access is now confirmed (`access_confirmed` is
            True); or it was the page in place with forms that post back to
            the POST's own action, carrying its fields (see
            `api._is_resubmitting_confirm_access_page`), which is never
            answered, since that would send the POST again with the
            credential (`access_confirmed` is False; the state read's GET is
            then expected to be answered with the confirm access page that
            the confirmer answers).
        forms.OutcomeUnknownError: GitHub isn't expected to act on a POST
            it answers in these ways, but nothing confirms that it didn't,
            and the state read that would decide doesn't happen:
            GitHub redirected to its sign-in page on the same origin (the
            `__cause__` is a `LoginChallengeError` saying so); or it
            answered with its confirm access page and access couldn't be
            confirmed: the confirmer raised `LoginChallengeError` (for
            example, GitHub rejected the confirmation, or the confirmer was
            already used in this call) or a `requests` error (the
            confirmation got no answer, a 5xx or a rate limit, or the page
            couldn't be fetched), which is the `__cause__`, or GitHub
            answered the confirmation with a 307 or 308 redirect.
        requests.HTTPError: GitHub rate limited the POST itself (429, or a
            403 with rate-limit signals), so it didn't act on it.
    """
    api = _api()
    on_origin = forms.same_origin(response.url, submit_url)
    if on_origin and api._is_resubmitting_confirm_access_page(response):
        raise _RestartFromStateRead(forms.response_summary(response), access_confirmed=False)
    if on_origin and api._is_confirm_access_page(response):
        summary = forms.response_summary(response)
        try:
            confirm_access(response)
        except api.LoginChallengeError as e:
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
        raise _RestartFromStateRead(summary)
    location = response.headers.get("Location")
    if 300 <= response.status_code < 400 and location:
        target = urljoin(submit_url, location)
        if forms.same_origin(target, submit_url) and api._is_login_page(target):
            summary = forms.response_summary(response)
            cause = api.LoginChallengeError(
                f"POST {submit_url} was redirected to GitHub's sign-in page: {summary}",
                summary=summary,
            )
            raise forms.OutcomeUnknownError(
                f"POST {submit_url} was redirected to GitHub's sign-in page. GitHub isn't expected "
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
    api = _api()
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
    except api.LoginChallengeError as e:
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
        _RestartFromStateRead, requests.HTTPError: See
            `check_post_answer`.
        forms.FormRejectedError, forms.PageShapeError,
            forms.VerificationError, InvalidAppChangeError: See
            `classify_post_answer`.
    """
    response = forms.submit_once(session, submit_url, data=data, allow_redirects=False, timeout=timeout)
    check_post_answer(response, submit_url, confirm_access)
    return classify_post_answer(response, baseline_errors, verify, what)


class _OwnershipState(enum.Enum):
    # The organization's advanced page has the transfer form and no transfer
    # link.
    ORGANIZATION = "organization"
    # The organization's advanced page links one transfer page, for the
    # enterprise, and has no transfer form.
    TRANSFER_PENDING = "pending"
    # The organization's advanced page is 404 and the enterprise's app page
    # answers with its Basic information form.
    ENTERPRISE = "enterprise"


@dataclasses.dataclass(frozen=True)
class _Ownership:
    state: _OwnershipState
    # The organization's advanced page; None for ENTERPRISE.
    advanced_page: Optional[requests.Response] = None
    # The transfer page's path as rendered, for TRANSFER_PENDING only.
    transfer_path: Optional[str] = None


# Headers that GitHub's <auto-complete> element sends for suggestions.
_SUGGESTIONS_HEADERS = {"Accept": "text/fragment+html", "X-Requested-With": "XMLHttpRequest"}


def _not_found_summary(base_url: str, path_or_url: str) -> str:
    """The `summary` of an error decided by a GET that answered 404, which
    `get_app_page` reports as None, without the response."""
    return f"HTTP 404 for GET {urljoin(base_url + '/', path_or_url)}"


def _error_summary(error: Exception) -> str:
    """The `summary` of the response behind `error`, or "" if none."""
    if isinstance(error, forms.FormError):
        return error.summary
    response = getattr(error, "response", None)
    return forms.response_summary(response) if response is not None else ""


class AppTransfer:
    """One call of `Api.transfer_app_to_enterprise`; see its docstring.

    `LoginChallengeError` is raised only while no POST of the call has been
    sent (`sent_post`). Once one may have taken effect, a sign-in page or an
    access confirmation that fails, anywhere in the call, raises
    `forms.OutcomeUnknownError` chained to the `LoginChallengeError`, and no
    further POST is sent: calling again reads the ownership first, so it
    returns if the transfer happened, and raises `LoginChallengeError`
    before any POST if the problem persists.
    """

    def __init__(
        self,
        session: requests.Session,
        base_url: str,
        org_name: str,
        app_slug: str,
        enterprise_slug: str,
        *,
        timeout: int,
        confirm_access: Callable[[requests.Response], None],
        max_retries: int = forms.MAX_RETRIES,
        max_delay: float = forms.MAX_DELAY_SECONDS,
    ):
        check_path_segment("org_name", org_name)
        check_path_segment("app_slug", app_slug)
        check_path_segment("enterprise_slug", enterprise_slug)
        self._session = session
        self._base_url = base_url
        self._org = org_name
        self._slug = app_slug
        self._enterprise = enterprise_slug
        self._timeout = timeout
        self._confirm_access = confirm_access
        self._max_retries = max_retries
        self._max_delay = max_delay
        self._app_path = org_app_path(org_name, app_slug)
        self._transfer_path_pattern = enterprise_transfer_path_pattern(enterprise_slug)
        # Whether this call sent a POST, across a restart after confirming
        # access. From then on, its outcome may depend on that POST.
        self.sent_post = False

    def run(self) -> bool:
        """Runs the call. A `LoginChallengeError` raised before any POST
        says that calling again is safe; one raised after a POST becomes
        `forms.OutcomeUnknownError`, chained to it (the steps that read
        after a POST already raise it, with their context; this covers the
        restart bound and any other)."""
        api = _api()
        try:
            return self._run()
        except api.LoginChallengeError as e:
            if self.sent_post:
                raise forms.OutcomeUnknownError(
                    f"A POST of this call may have taken effect, so whether the transfer of app "
                    f"[{self._slug}] happened is unknown; call again, after signing in if needed: "
                    f"{e}",
                    summary=e.summary,
                    errors=e.errors,
                ) from e
            raise api.LoginChallengeError(
                f"{e} (No POST of this call was sent, so it changed nothing; calling again is "
                f"safe.)",
                summary=e.summary,
                errors=e.errors,
            ) from e

    def _run(self) -> bool:
        # The confirmer allows one confirmation per call, so a second confirm
        # access page raises LoginChallengeError from the confirmer, and this
        # restarts at most once, also when GitHub answers a POST with the
        # confirm access page whose forms post back to it, which is never
        # answered. A restart follows a POST, so `run` reports the
        # LoginChallengeError raised at the bound as an unknown outcome.
        restart: Optional[_RestartFromStateRead] = None
        for _ in range(2):
            try:
                return self._attempt(restart)
            except _RestartFromStateRead as e:
                restart = e
                if e.access_confirmed:
                    logging.info("Confirmed access; reading the ownership of %s again", self._slug)
                else:
                    logging.info(
                        "GitHub answered a POST with its confirm access page, with forms that post "
                        "back to it; not answering it, reading the ownership of %s again",
                        self._slug,
                    )
        assert restart is not None
        if restart.access_confirmed:
            problem = (
                f"GitHub asked to confirm access again after the restart of the transfer of app "
                f"[{self._slug}]"
            )
        else:
            # The first restart may have followed either kind of page.
            problem = (
                f"After the restart of the transfer of app [{self._slug}], GitHub answered a POST "
                f"with its confirm access page, with forms that post back to the POST (they were "
                f"not answered)"
            )
        raise _api().LoginChallengeError(
            f"{problem}: {restart.summary}",
            summary=restart.summary,
        )

    def _get(self, path_or_url: str, **kwargs) -> Optional[requests.Response]:
        return get_app_page(
            self._session,
            urljoin(self._base_url + "/", path_or_url),
            self._timeout,
            self._confirm_access,
            max_retries=self._max_retries,
            max_delay=self._max_delay,
            **kwargs,
        )

    def _get_page_at(self, path_or_url: str, what: str, **kwargs) -> Optional[requests.Response]:
        """GETs `what`, the page at `path_or_url` (relative to the base
        URL), or None if it answered 404. Extra keyword arguments are passed
        to `get_app_page`.

        GitHub answers the pages this operation reads (the app pages, the
        transfer suggestions, the transfer page and the page a refused
        transfer redirects to) without a redirect to another page, so a page
        that a redirect took to another origin or path (ignoring ASCII case
        and the query) is not the requested page. Without this check, the
        page a redirect leads to could decide the ownership, choose the
        transfer target, supply the form that the accept POST is sent to, or
        supply the errors a refusal is reported with.

        Raises:
            forms.PageShapeError: The answer comes from another page.
            LoginChallengeError, requests.RequestException: See
                `get_app_page`.
        """
        url = urljoin(self._base_url + "/", path_or_url)
        page = self._get(url, **kwargs)
        if page is not None:
            final = urlparse(page.url)
            same_origin = forms.same_origin(page.url, url)
            if not (same_origin and same_path(final.path, urlparse(url).path)):
                where = final.path if same_origin else f"{final.scheme}://{final.netloc}{final.path}"
                raise _page_shape_error(
                    f"GET {urlparse(url).path} was redirected to another page ({where}), not "
                    f"{what}",
                    page,
                )
        return page

    def _get_app_page_at(self, path: str) -> Optional[requests.Response]:
        """GETs the app page at `path`, or None if it answered 404 (see
        `_get_page_at`)."""
        return self._get_page_at(path, f"the app page of app [{self._slug}]")

    def _read_ownership(self) -> _Ownership:
        """Reads who owns the app, or that its transfer to the enterprise is
        pending.

        Raises:
            AppNotFoundError: Both the organization's advanced page and the
                enterprise's app page answered 404.
            InvalidAppChangeError: A transfer to another account is pending.
            forms.PageShapeError: The advanced page shows neither state, the
                enterprise's app page lacks its Basic information form, or
                either page was redirected to another page.
            LoginChallengeError, requests.RequestException: See
                `get_app_page`.
        """
        page = self._get_app_page_at(self._app_path + "/advanced")
        if page is None:
            return self._read_enterprise_ownership()
        doc = forms.parse_page(page.text)
        transfer_forms = forms_with_action(doc, page.url, self._app_path + "/transfer", "put")
        links = transfer_links(doc, page.url)
        if transfer_forms and not links:
            return _Ownership(_OwnershipState.ORGANIZATION, advanced_page=page)
        if not transfer_forms and len(links) == 1:
            if self._transfer_path_pattern.fullmatch(links[0]):
                return _Ownership(
                    _OwnershipState.TRANSFER_PENDING, advanced_page=page, transfer_path=links[0]
                )
            summary = forms.response_summary(page)
            raise InvalidAppChangeError(
                f"A transfer of app [{self._slug}] to another account is pending ({links[0]}), "
                f"not to enterprise [{self._enterprise}]; it is never cancelled here: {summary}.",
                summary=summary,
            )
        raise _page_shape_error(
            f"Expected the advanced page of app [{self._slug}] to have the transfer form or one "
            f"link to a pending transfer, found {len(transfer_forms)} transfer forms and transfer "
            f"links {links}",
            page,
        )

    def _read_enterprise_ownership(self) -> _Ownership:
        """Reads the enterprise's app page, after the organization's
        advanced page answered 404.

        The page is recognized by its Basic information form: exactly one
        form that a browser submits as a PUT to the app's enterprise path.
        The enterprise's other app pages (such as its advanced page, which
        has a DELETE to that path), the organization's general page (whose
        PUT goes to the organization's path) and any other page answering
        200 there don't have it. A confirm access or sign-in page there
        raises in get_app_page, and a redirect elsewhere in _get_page_at.

        Raises:
            AppNotFoundError: The page answered 404.
            forms.PageShapeError: The page lacks exactly one such form, or
                was redirected to another page.
            LoginChallengeError, requests.RequestException: See
                `get_app_page`.
        """
        enterprise_path = enterprise_app_path(self._enterprise, self._slug)
        page = self._get_app_page_at(enterprise_path)
        if page is None:
            raise AppNotFoundError(
                f"No app [{self._slug}] under organization [{self._org}] or enterprise "
                f"[{self._enterprise}]: both app pages answered 404 (GitHub answers the same "
                f"for an organization that doesn't exist or that the signed-in user doesn't "
                f"own)",
                summary=_not_found_summary(self._base_url, enterprise_path),
            )
        doc = forms.parse_page(page.text)
        settings_forms = forms_with_action(doc, page.url, enterprise_path, "put")
        if len(settings_forms) != 1:
            raise _page_shape_error(
                f"Expected the enterprise's app page of app [{self._slug}] to have one Basic "
                f"information form (a PUT to {enterprise_path}), found {len(settings_forms)}",
                page,
            )
        return _Ownership(_OwnershipState.ENTERPRISE)

    def _verify(self, accept_pending: bool, found: Optional[list] = None) -> Verify:
        """A verification callable whose target state is ENTERPRISE, or also
        TRANSFER_PENDING if `accept_pending`. It appends each ownership it
        reads to `found`, if given. `_read_ownership`'s errors propagate, so
        that `read_after_post` reports an app that is gone as an unknown
        outcome and a transfer pending to another account as
        InvalidAppChangeError, never as an unchanged state."""

        def verify() -> Tuple[bool, str]:
            ownership = self._read_ownership()
            if found is not None:
                found.append(ownership)
            targets = {_OwnershipState.ENTERPRISE}
            if accept_pending:
                targets.add(_OwnershipState.TRANSFER_PENDING)
            return ownership.state in targets, f"ownership {ownership.state.value}"

        return verify

    def _attempt(self, restart: Optional[_RestartFromStateRead] = None) -> bool:
        """One pass from the ownership read; `restart` is set when GitHub
        answered a POST of the previous pass with its confirm access page."""
        if restart is None:
            ownership = self._read_ownership()
        else:
            # GitHub may have acted on that POST, so this read decides its
            # outcome: a failure leaves it unknown, as after any POST. If
            # GitHub answered the POST with the confirm access page whose
            # forms post back to it, this read's GET is where access is
            # confirmed.
            what = f"a POST of the transfer of app [{self._slug}] to enterprise [{self._enterprise}]"
            if not restart.access_confirmed:
                what += (
                    " (with GitHub's confirm access page, whose forms post back to the POST and "
                    "were not answered)"
                )
            ownership = read_after_post(self._read_ownership, what, restart.summary)
        if ownership.state is _OwnershipState.ENTERPRISE:
            return self.sent_post
        if ownership.state is _OwnershipState.TRANSFER_PENDING:
            assert ownership.transfer_path is not None
            return self._complete(ownership.transfer_path, linked=True)

        page = ownership.advanced_page
        assert page is not None
        doc = forms.parse_page(page.text)
        summary = forms.response_summary(page)
        if not forms_with_action(doc, page.url, self._app_path + "/public", "put"):
            raise InvalidAppChangeError(
                f"App [{self._slug}] is public (its advanced page offers no \"Make public\" form); "
                f"only private apps can be transferred to an enterprise: {summary}.",
                summary=summary,
            )
        transfer_forms = forms_with_action(doc, page.url, self._app_path + "/transfer", "put")
        if len(transfer_forms) != 1:
            raise _page_shape_error(
                f"Expected one transfer form on the advanced page of app [{self._slug}], found "
                f"{len(transfer_forms)}",
                page,
            )
        form = transfer_forms[0]
        baseline_errors = forms.page_errors(page.text)
        try:
            target = self._resolve_target(doc, page, form)
        except _api().LoginChallengeError as e:
            # After a restart, a POST of this call came before this read.
            if not self.sent_post:
                raise
            raise self._outcome_unknown_after_post(e, "reading the transfer suggestions") from e
        data = forms.browser_form_data(doc, form, values={"transfer_to": target})
        submit_url = forms.action_url(form, page.url)
        what = f"the transfer of app [{self._slug}] to enterprise [{self._enterprise}]"

        logging.info("Transferring app %s to %s at %s", self._slug, target, submit_url)
        self.sent_post = True
        response = forms.submit_once(
            self._session, submit_url, data=data, allow_redirects=False, timeout=self._timeout
        )
        check_post_answer(response, submit_url, self._confirm_access)

        extra_errors = None
        location = response.headers.get("Location")
        if 300 <= response.status_code < 400 and location:
            target_url = urljoin(submit_url, location)
            if forms.same_origin(target_url, submit_url):
                path = urlparse(target_url).path.rstrip("/")
                if self._transfer_path_pattern.fullmatch(path):
                    # GitHub created the transfer.
                    return self._complete(path, linked=False)
                # GitHub shows why it refused in the flash container of the
                # page it redirects to, so open it once, as a browser does.
                extra_errors = self._flash_errors_at(target_url, what, response)
        found: list = []
        classify_post_answer(
            response, baseline_errors, self._verify(accept_pending=True, found=found), what,
            extra_errors,
        )
        # The target state holds, so the verification read found it.
        verified = found[-1]
        if verified.state is _OwnershipState.TRANSFER_PENDING:
            assert verified.transfer_path is not None
            return self._complete(verified.transfer_path, linked=True)
        return True

    def _outcome_unknown_after_post(self, error, step: str) -> forms.OutcomeUnknownError:
        """The `forms.OutcomeUnknownError` for `error`, a
        LoginChallengeError raised by `step` after a POST of this call; the
        caller chains it to `error`."""
        return forms.OutcomeUnknownError(
            f"A POST of this call may have taken effect, but {step} failed, so whether it took "
            f"effect is unknown; call again, after signing in if needed: {error}",
            summary=error.summary,
            errors=error.errors,
        )

    def _flash_errors_at(self, url: str, what: str, response: requests.Response) -> list:
        """The flash errors of the page at `url`, which `response`, the
        answer to `what`, redirected to; none if it answered 404. The page
        must be at `url` itself (see `_get_page_at`): a page that a further
        redirect leads to, such as one on another host, doesn't supply
        them, and the read then fails as an unknown outcome."""
        page = read_after_post(
            lambda: self._get_page_at(url, "the page the transfer redirected to"),
            what,
            forms.response_summary(response),
        )
        return forms.flash_errors(page.text) if page is not None else []

    def _resolve_target(self, doc, page: requests.Response, form) -> str:
        """The `transfer_to` value for the enterprise: the `Business/<id>`
        of the one suggestion for it."""
        completes = [
            element for element in form.iter()
            if element.tag == "auto-complete"
            and any(c.attrib.get("name") == "transfer_to" for c in element.iter("input"))
        ]
        if len(completes) != 1 or not completes[0].attrib.get("src"):
            raise _page_shape_error(
                f"Expected one <auto-complete> with a src around transfer_to in the transfer form "
                f"of app [{self._slug}], found {len(completes)} <auto-complete> elements, "
                f"{sum(1 for c in completes if c.attrib.get('src'))} with a src",
                page,
            )
        suggestions_url = urljoin(page.url, completes[0].attrib["src"])
        if not forms.same_origin(suggestions_url, page.url):
            raise _page_shape_error(
                f"The transfer suggestions of app [{self._slug}] are on another origin", page
            )
        # Only the suggestions page itself may choose the target, not a page
        # that a redirect leads to.
        answer = self._get_page_at(
            suggestions_url,
            f"the transfer suggestions of app [{self._slug}]",
            params={"q": self._enterprise},
            headers=_SUGGESTIONS_HEADERS,
        )
        if answer is None:
            raise forms.PageShapeError(
                f"The transfer suggestions of app [{self._slug}] answered 404 "
                f"({urlparse(suggestions_url).path})",
                summary=_not_found_summary(self._base_url, suggestions_url),
            )
        targets = []
        for item in forms.parse_page(answer.text).iter():
            if "js-transfer-target-autocomplete-item" not in (item.attrib.get("class") or "").split():
                continue
            options = [e for e in item.iter() if e.attrib.get("role") == "option"]
            values = [
                e.attrib["data-transfer-to"]
                for badge in item.iter()
                if "js-transfer-selection-badge" in (badge.attrib.get("class") or "").split()
                for e in badge.iter()
                if "data-transfer-to" in e.attrib
            ]
            if (
                len(options) == 1
                and forms.ascii_lower(options[0].attrib.get("data-autocomplete-value") or "")
                == forms.ascii_lower(self._enterprise)
                and len(values) == 1
                and _ENTERPRISE_TRANSFER_TARGET.fullmatch(values[0])
            ):
                targets.append(values[0])
        summary = forms.response_summary(answer)
        if not targets:
            raise InvalidAppChangeError(
                f"GitHub doesn't offer enterprise [{self._enterprise}] as a transfer target for "
                f"app [{self._slug}]: the enterprise doesn't exist, organization [{self._org}] "
                f"isn't part of it, or the signed-in user lacks access to it: {summary}.",
                summary=summary,
            )
        if len(targets) != 1:
            raise _page_shape_error(
                f"GitHub offers {len(targets)} enterprise transfer targets named "
                f"[{self._enterprise}] for app [{self._slug}]",
                answer,
            )
        return targets[0]

    def _complete(self, transfer_path: str, linked: bool) -> bool:
        """Opens the transfer page and submits Complete transfer.

        `linked` tells whether the organization's advanced page linked the
        transfer page, so that the transfer is known to be pending; if not,
        the path is the Location of GitHub's answer to the transfer POST.
        Either way the path names the enterprise, but the page isn't checked
        to name the app: it is the page GitHub itself pointed this call to,
        and the ownership read after the accept POST decides the outcome.
        """
        api = _api()
        pending = "it stays pending" if linked else "the transfer may be pending; call again"
        try:
            # The accept form, and so the accept POST's URL, comes only from
            # the transfer page itself, not from a page a redirect leads to.
            page = self._get_page_at(
                transfer_path, f"the transfer page of app [{self._slug}]"
            )
        except api.LoginChallengeError as e:
            if not self.sent_post:
                raise
            raise self._outcome_unknown_after_post(
                e, f"opening the transfer page {transfer_path}"
            ) from e
        except (requests.RequestException, forms.PageShapeError) as e:
            if not self.sent_post:
                raise
            raise forms.OutcomeUnknownError(
                f"A POST of this call may have taken effect, but opening the transfer page "
                f"{transfer_path} failed: {e}",
                summary=_error_summary(e),
            ) from e
        if page is None:
            raise forms.PageShapeError(
                f"The transfer page {transfer_path} of app [{self._slug}] answered 404, so the "
                f"transfer can't be completed; {pending}",
                summary=_not_found_summary(self._base_url, transfer_path),
            )
        doc = forms.parse_page(page.text)
        accept_forms = forms_with_action(doc, page.url, transfer_path + "/accept", "put")
        if len(accept_forms) != 1:
            raise _page_shape_error(
                f"Expected one Complete transfer form on the transfer page {transfer_path} of app "
                f"[{self._slug}], found {len(accept_forms)}; {pending}",
                page,
            )
        form = accept_forms[0]
        data = forms.browser_form_data(doc, form)
        submit_url = forms.action_url(form, page.url)
        logging.info("Completing the transfer of app %s at %s", self._slug, submit_url)
        self.sent_post = True
        submit_and_verify(
            self._session,
            submit_url,
            data,
            timeout=self._timeout,
            confirm_access=self._confirm_access,
            baseline_errors=forms.page_errors(page.text),
            verify=self._verify(accept_pending=False),
            what=f"completing the transfer of app [{self._slug}] to enterprise [{self._enterprise}]",
        )
        return True
