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

"""Detects and answers GitHub's sign-in and confirm access (sudo) pages (internal).

Callers import `LoginChallengeError` from `api`, which re-exports it; this
module is not a public interface.
"""

from __future__ import annotations

import enum
from typing import Optional
from urllib.parse import urljoin, urlparse

import requests
from absl import logging

from github_nonpublic_api import forms


class LoginChallengeError(forms.FormError, RuntimeError):
    """Login did not complete: GitHub rejected the credentials or the
    two-factor code, showed a captcha or device verification page, or asked
    for a two-factor code that no callback can provide. Or GitHub answered a
    request with its sign-in page, or with its confirm access (sudo) page
    that `Api` could not answer, instead of acting on it."""


# GitHub's confirm access page ("sudo mode"): before some sensitive actions
# GitHub asks a signed-in user to authenticate again, with a password or a
# two-factor code, and its form posts to the same path. `is_login_url` also
# matches this path, so callers use `classify_auth_page` (or check
# `_is_confirm_access_url` first).
_CONFIRM_ACCESS_PATH = "/sessions/sudo"
# The name of the input that takes a two-factor code on the confirm access
# form: GitHub's authenticator app (TOTP) input, captured on GitHub Enterprise
# Server 3.21 (tests/confirm_access.html) with autocomplete="off". No other
# code input is recognized: no capture, GitHub documentation or other source
# shows one on this form (GitHub doesn't offer SMS codes there), and an input
# that isn't recognized is never filled in.
_CONFIRM_ACCESS_CODE_FIELD = "sudo_app_otp"
# Every field, other than the password or code input, that the captured
# confirm access forms submit (tests/confirm_access.html and
# tests/confirm_access_enterprise.html, GitHub Enterprise Server 3.21): the
# CSRF token; id with organization_id or slug, which echo the route
# parameters of the page GitHub guarded (slug, the enterprise's, is seen on
# the page in place of an enterprise app page, whose route is
# /enterprises/:slug/settings/apps/:id); sudo_return_to; and the password
# form's credential_type. A form that would submit any other field is not
# answered, and nothing is sent: GitHub may echo the parameters of a guarded
# request in the form, and for a guarded POST those could include its body
# (such as _method or transfer_to), so that submitting the form could
# perform that action again. The page GitHub renders in place of a guarded
# POST does exactly that, and is never answered either (see
# `_resubmitting_confirm_access_forms`).
_CONFIRM_ACCESS_FORM_FIELDS = frozenset(
    {"authenticity_token", "id", "organization_id", "slug", "sudo_return_to", "credential_type"}
)
# Redirects that ask the client to send the same request, POST and body
# included, to the Location.
_REPEAT_REQUEST_REDIRECTS = (307, 308)
# The credential inputs of the confirm access forms, by name.
_CONFIRM_ACCESS_CREDENTIAL_FIELDS = frozenset({"sudo_password", _CONFIRM_ACCESS_CODE_FIELD})


class AuthPage(enum.Enum):
    """Authentication page, if any, that a GitHub response represents."""

    NONE = "none"
    CONFIRM_ACCESS = "confirm_access"
    RESUBMITTING_CONFIRM_ACCESS = "resubmitting_confirm_access"
    LOGIN = "login"


def is_login_url(url: str) -> bool:
    """True for GitHub's sign-in, failed sign-in, two-factor and device
    verification pages (/login..., /session, /sessions/...). Also true for
    the confirm access page's path, /sessions/sudo: callers that answer that
    page use `classify_auth_page` (or check `_is_confirm_access_url` first)."""
    path = forms.ascii_lower(urlparse(url).path.rstrip("/"))
    return path in ("/login", "/session") or path.startswith(("/login/", "/sessions/"))


def _is_confirm_access_url(url: str) -> bool:
    return forms.ascii_lower(urlparse(url).path.rstrip("/")) == _CONFIRM_ACCESS_PATH


def _enabled_inputs(doc, form) -> list:
    return [
        c for c in forms.enabled_controls(doc, form) if c.tag == "input" and c.attrib.get("name")
    ]


# Input types that never take a typed two-factor code.
_NON_CODE_INPUT_TYPES = frozenset(
    {"hidden", "password", "checkbox", "radio", "submit", "button", "reset", "image", "file"}
)


def _form_credential_fields(doc, form) -> tuple[list[str], list[str]]:
    """`(password_fields, code_fields)` among `form`'s enabled inputs, computed
    in a single DOM walk."""
    inputs = _enabled_inputs(doc, form)
    passwords = [
        c.attrib["name"] for c in inputs if (c.attrib.get("type") or "").lower() == "password"
    ]
    codes = [
        c.attrib["name"]
        for c in inputs
        if (c.attrib.get("type") or "text").lower() not in _NON_CODE_INPUT_TYPES
        and c.attrib["name"] == _CONFIRM_ACCESS_CODE_FIELD
    ]
    return passwords, codes


def _confirm_access_form_candidates(doc, page_url: str) -> list:
    """Visible POST forms in `doc` (see `forms.visible_elements`) that submit
    to GitHub's confirm access path on `page_url`'s origin and take a password
    or a two-factor code, paired with `(password_fields, code_fields)`."""
    found = []
    for element in forms.visible_elements(doc):
        if element.tag != "form":
            continue
        action = forms.action_url(element, page_url)
        is_post = (element.attrib.get("method") or "get").lower() == "post"
        if is_post and forms.same_origin(action, page_url) and _is_confirm_access_url(action):
            pw_fields, cd_fields = _form_credential_fields(doc, element)
            if pw_fields or cd_fields:
                found.append((element, pw_fields, cd_fields))
    return found


def _confirm_access_forms(doc, page_url: str) -> list:
    """The visible POST forms in `doc` (see `forms.visible_elements`) that
    submit to GitHub's confirm access path on `page_url`'s origin and take a
    password or a two-factor code."""
    return [form for form, _, _ in _confirm_access_form_candidates(doc, page_url)]


def _has_confirm_access_markers(doc) -> bool:
    """True if `doc` has a mark of the confirm access page other than its
    forms: a title that says "Confirm access", or the page's
    <div id="sudo"> or <sudo-credential-options> element."""
    title = doc.find(".//title")
    title_text = " ".join("".join(title.itertext()).split()) if title is not None else ""
    if "confirm access" in forms.ascii_lower(title_text):
        return True
    return any(
        element.tag == "sudo-credential-options"
        or (element.tag == "div" and element.attrib.get("id") == "sudo")
        for element in doc.iter()
    )


def _resubmitting_confirm_access_forms(doc, page_url: str) -> list:
    """The confirm access forms in `doc` that post back to the request
    GitHub guarded, which `page_url` names; empty if there are none.

    GitHub answers a guarded POST that needs access confirmed with its
    confirm access page rendered in place (an HTTP 200 at the POST's URL),
    whose forms post to the POST's own action instead of to the confirm
    access path, carrying the POST's fields (such as _method and
    transfer_to) next to the credential input: submitting one would send
    the guarded request again (captured on GitHub Enterprise Server 3.21,
    tests/confirm_access_post.html). These are the POST forms, shown or
    not, whose action is `page_url`'s path on its origin (ignoring ASCII case
    and the query) and that have a sudo_password or sudo_app_otp input, on a
    page that carries the confirm access page's title, <div id="sudo"> or
    <sudo-credential-options>. The confirm access page itself, at the
    confirm access path, has none: its forms post to that path and are
    answered as usual. GitHub's other pages have none either: their forms
    (such as an app's transfer form) take no sudo_* input.
    """
    if _is_confirm_access_url(page_url) or not _has_confirm_access_markers(doc):
        return []
    page_path = forms.ascii_lower(urlparse(page_url).path.rstrip("/"))
    found = []
    for form in doc.iter("form"):
        if (form.attrib.get("method") or "get").lower() != "post":
            continue
        action = forms.action_url(form, page_url)
        if not forms.same_origin(action, page_url):
            continue
        if forms.ascii_lower(urlparse(action).path.rstrip("/")) != page_path:
            continue
        controls, _ = forms.browser_controls(doc, form)
        if any(
            c.tag == "input" and c.attrib.get("name") in _CONFIRM_ACCESS_CREDENTIAL_FIELDS
            for c in controls
        ):
            found.append(form)
    return found


def classify_auth_page(response: requests.Response) -> AuthPage:
    """Classifies `response` as a confirm access page, a resubmitting confirm
    access page, a sign-in page, or none of them.

    Precedence rules:
    *   On a 3xx redirect, only a same-origin `Location` is checked (never
        `response.url` or the body): `/sessions/sudo` is `CONFIRM_ACCESS`,
        any other sign-in path is `LOGIN`, and anything else is `NONE`.
    *   On a non-3xx response, `404`, `5xx`, and retryable rate-limit
        responses (`forms.is_retryable`, i.e. `429` or rate-limit `403`)
        return `NONE` without parsing HTML; non-rate-limit `403` responses
        still classify so in-place confirm access pages are recognized.
        Otherwise `response.url` is checked first (`/sessions/sudo` before
        other sign-in paths), and if needed the HTML body is parsed at most
        once, checking resubmitting confirm access forms before
        `/sessions/sudo` confirm access forms so a page carrying both is
        never answered as a plain confirm access page.
    """
    if 300 <= response.status_code < 400:
        location = (response.headers.get("Location") or "").strip()
        if not location:
            return AuthPage.NONE
        target = urljoin(response.url, location)
        if not forms.same_origin(target, response.url):
            return AuthPage.NONE
        if _is_confirm_access_url(target):
            return AuthPage.CONFIRM_ACCESS
        if is_login_url(target):
            return AuthPage.LOGIN
        return AuthPage.NONE
    if (
        response.status_code == 404
        or response.status_code >= 500
        or forms.is_retryable(response)
    ):
        return AuthPage.NONE
    if _is_confirm_access_url(response.url):
        return AuthPage.CONFIRM_ACCESS
    if is_login_url(response.url):
        return AuthPage.LOGIN
    doc = forms.parse_page(response.text)
    if _resubmitting_confirm_access_forms(doc, response.url):
        return AuthPage.RESUBMITTING_CONFIRM_ACCESS
    if _confirm_access_forms(doc, response.url):
        return AuthPage.CONFIRM_ACCESS
    return AuthPage.NONE


def _same_confirm_access_form(doc, form, other, page_url: str) -> bool:
    """True if `form` and `other` submit the same fields to the same URL
    (their values, such as CSRF tokens, may differ)."""

    def shape(f):
        return forms.action_url(f, page_url), [name for name, _ in forms.browser_form_data(doc, f)]

    return shape(form) == shape(other)


def _forget_request_bodies(*objects) -> None:
    """Removes the body of the requests behind each of `objects` (a
    response or a `requests` error, or None) and any chained exceptions or
    response redirect history: after a confirmation it holds the password or
    two-factor code, which must not stay readable from an answer or an error
    that leaves the confirmer. That includes the request `requests` prepares
    to follow an unfollowed redirect (`Response.next`), which keeps the body
    for a 307 or 308.

    Unlike `api._redact_request_bodies`, which keeps the harmless fields of a
    sign-in error's form, this drops each body whole: a confirmation's form
    holds little besides the credential and a CSRF token, so nothing in it is
    worth keeping."""
    seen: set[int] = set()
    queue = list(objects)
    while queue:
        obj = queue.pop()
        if obj is None or id(obj) in seen:
            continue
        seen.add(id(obj))
        if isinstance(obj, BaseException):
            queue.append(obj.__cause__)
            queue.append(obj.__context__)
        response = obj if isinstance(obj, requests.Response) else getattr(obj, "response", None)
        requests_to_clear = [getattr(obj, "request", None)]
        if response is not None:
            for resp in (response, *(getattr(response, "history", None) or ())):
                requests_to_clear.append(getattr(resp, "request", None))
                requests_to_clear.append(getattr(resp, "next", None))
        for request in requests_to_clear:
            if request is None:
                continue
            if hasattr(request, "body"):  # A PreparedRequest.
                request.body = None
            if hasattr(request, "data"):  # A Request that wasn't prepared.
                request.data = None


class AccessConfirmer:
    """Answers GitHub's confirm access page at most once.

    Each operation creates one (see `Api._access_confirmer`) and calls it
    with a response that `classify_auth_page` recognized as
    `AuthPage.CONFIRM_ACCESS`. It submits one of the page's forms once,
    without following the redirect GitHub answers with: the password form
    when one is visible (GitHub shows one to clients without script, inside
    <noscript>, next to its authenticator app form; copies of the same form
    count once) and a password was given, so no TOTP step is spent;
    otherwise the two-factor code form, with a code from `tfa_callback`. It
    returns when GitHub answers with a redirect to somewhere on the GitHub
    origin other than the confirm access or sign-in page. That doesn't prove
    GitHub accepted the confirmation: the caller's next request shows
    whether it did, and a second confirm access page then raises
    `LoginChallengeError`. The caller sends a GET once more, but doesn't
    resend a guarded POST: it starts its operation again from the step that
    reads the state, which decides whether to submit a fresh form.

    Credentials are sent only to a confirm access form on `base_url`'s
    origin (scheme, host, and port), never appear in messages or `repr`, and
    are removed from the request objects of the answer and of any error.
    """

    def __init__(
        self,
        session: requests.Session,
        base_url: str,
        password: Optional[str],
        tfa_callback,
        timeout: int,
        max_retries: int = forms.MAX_RETRIES,
        max_delay: float = forms.MAX_DELAY_SECONDS,
    ):
        self._session = session
        self._base_url = base_url
        self._password = password
        self._tfa_callback = tfa_callback
        self._timeout = timeout
        self._max_retries = max_retries
        self._max_delay = max_delay
        self.used = False

    def __repr__(self) -> str:
        return f"<AccessConfirmer base_url={self._base_url!r} used={self.used}>"

    def __call__(self, response: requests.Response) -> None:
        """Confirms access on the confirm access page in `response`.

        Raises:
            LoginChallengeError: The confirmer was already used in this call;
                the page couldn't be opened, isn't on the GitHub origin, has
                forms that post back to the request GitHub guarded (see
                `_resubmitting_confirm_access_forms`), or has no single form
                to answer; the form would submit a field
                outside `_CONFIRM_ACCESS_FORM_FIELDS`; the form needs a
                password and there is none, or a two-factor code and there is
                no `tfa_callback` or it returned None or an empty code
                (nothing is sent); or GitHub didn't accept the confirmation
                (it redirected back to the confirm access page, to the
                sign-in page or off the GitHub origin, or answered with a
                page, a client error, or a 307 or 308 redirect).
            requests.HTTPError: Retries on a rate limit or server error
                opening the page were exhausted, or GitHub rate limited the
                confirmation or answered it with a server error (5xx); its
                `response` tells which.
            requests.ConnectionError, requests.Timeout: The confirmation got
                no answer: the connection failed or broke off, or timed out.
                It is the type of the transport error it is chained to (the
                nearest type `requests` defines), or `requests.ConnectionError`
                if that was neither.
            requests.RequestException: The page couldn't be fetched, or the
                confirmation failed before a connection was attempted.

        Any exception `tfa_callback` raises propagates unchanged, and
        nothing is sent then.

        A confirmation changes no app state, so a server error, a lost
        answer, or a 307/308 redirect is reported directly here rather than
        as `forms.OutcomeUnknownError`: callers that invoke the confirmer
        after a state-changing POST wrap its failures as
        `forms.OutcomeUnknownError` chained to the cause. The confirmation is
        never resent, and the request bodies of the answer and of these
        errors, including a chained one, are removed, since they carry the
        credential.
        """
        if self.used:
            summary = forms.response_summary(response)
            raise LoginChallengeError(
                f"GitHub asked to confirm access again in the same call: {summary}",
                summary=summary,
            )
        self.used = True
        page = self._open_page(response)

        def challenge(problem: str) -> LoginChallengeError:
            summary = forms.response_summary(page)
            return LoginChallengeError(
                f"Could not confirm access: {problem}: {summary}", summary=summary
            )

        if not forms.same_origin(page.url, self._base_url):
            raise challenge("the confirm access page is not on the GitHub origin")
        doc = forms.parse_page(page.text)
        # Answering would resend the guarded POST, credential attached; see
        # `_resubmitting_confirm_access_forms`.
        if _resubmitting_confirm_access_forms(doc, page.url):
            raise challenge(
                "the page's forms post back to the request GitHub guarded, with that request's "
                "fields, instead of to the confirm access path, so answering one would send that "
                "request again; it is not answered"
            )
        form, field, uses_code = self._select_form(doc, page.url, challenge)
        self._check_allowed_fields(doc, form, field, challenge)
        credential = self._resolve_credential(uses_code, challenge)
        data = forms.browser_form_data(doc, form, values={field: credential})
        submit_url = forms.action_url(form, page.url)
        logging.info("Confirming access at %s", submit_url)
        answer = self._submit(submit_url, data)
        self._check_answer(answer, submit_url)

    def _select_form(self, doc, page_url: str, challenge):
        """Selects the single confirm access form to answer and returns
        `(form, field_name, uses_code)`."""
        candidates = _confirm_access_form_candidates(doc, page_url)
        password_forms = [(form, pw_fields) for form, pw_fields, _ in candidates if pw_fields]
        code_forms = [(form, cd_fields) for form, pw_fields, cd_fields in candidates if not pw_fields]
        if password_forms and (self._password or not code_forms):
            # GitHub repeats its password form inside <noscript>, so a page
            # can show the same form twice; copies are answered once.
            form, pw_fields = password_forms[0]
            if len(pw_fields) != 1 or any(
                not _same_confirm_access_form(doc, other, form, page_url)
                for other, _ in password_forms[1:]
            ):
                raise challenge("expected one confirm access form with one password field")
            if not self._password:
                raise challenge("the form asks for a password, but none was given")
            return form, pw_fields[0], False
        if code_forms:
            # Also when the page offers a password form but no password was
            # given: the code form confirms access as well.
            form, cd_fields = code_forms[0]
            if len(code_forms) != 1 or len(cd_fields) != 1:
                raise challenge("expected one confirm access form with one two-factor code field")
            if self._tfa_callback is None:
                raise challenge(
                    "the page asks for a password or a two-factor code, but neither a password nor "
                    "a tfa_callback was given"
                    if password_forms
                    else "the form asks for a two-factor code, but no tfa_callback was given"
                )
            return form, cd_fields[0], True
        raise challenge("the page has no confirm access form with a password or code field")

    def _check_allowed_fields(self, doc, form, field: str, challenge) -> None:
        unexpected = sorted(
            {name for name, _ in forms.browser_form_data(doc, form)}
            - _CONFIRM_ACCESS_FORM_FIELDS
            - {field}
        )
        if unexpected:
            raise challenge(
                f"the confirm access form has fields that the captured page doesn't have "
                f"({', '.join(unexpected)}), which could repeat the request GitHub guarded"
            )

    def _resolve_credential(self, uses_code: bool, challenge) -> str:
        if uses_code:
            code = self._tfa_callback()
            if code is None or not str(code).strip():
                raise challenge("tfa_callback returned no two-factor code")
            return str(code)
        assert self._password is not None
        return self._password

    def _submit(self, submit_url: str, data) -> requests.Response:
        """POSTs the confirmation once, without following redirects, and
        returns any answer, with its request body removed; `_check_answer`
        judges it.

        Unlike `forms.submit_once`, it raises a `requests` error instead of
        `forms.OutcomeUnknownError` when no answer arrives, since a
        confirmation changes no app state. The error keeps its type and cause
        (the transport error, whose request body is removed first), so a
        caller can still tell a timeout from a broken connection.
        """
        try:
            answer = self._session.request(
                method="POST", url=submit_url, data=data, allow_redirects=False, timeout=self._timeout
            )
        except requests.RequestException as e:
            _forget_request_bodies(e)
            if forms.is_pre_send_error(e):
                # Raised while preparing the request, such as an invalid URL.
                raise
            if isinstance(e, (requests.ConnectionError, requests.Timeout)):
                # The nearest type that requests defines: an adapter's own
                # subclass may not take a message alone.
                error_type = next(
                    t for t in type(e).__mro__ if t.__module__ == requests.exceptions.__name__
                )
            else:
                # The answer broke off, such as a ChunkedEncodingError.
                error_type = requests.ConnectionError
            raise error_type(
                f"Could not confirm access: POST {submit_url} got no answer: {e!r}"
            ) from e
        _forget_request_bodies(answer)
        return answer

    def _open_page(self, response: requests.Response) -> requests.Response:
        """The confirm access page: `response` itself, or the page its
        redirect points to."""
        if not 300 <= response.status_code < 400:
            if response.status_code >= 500 or forms.is_retryable(response):
                response.raise_for_status()
            if response.status_code == 404:
                summary = forms.response_summary(response)
                raise LoginChallengeError(
                    f"Could not open the confirm access page: {summary}", summary=summary
                )
            return response
        location = (response.headers.get("Location") or "").strip()
        if not location:
            summary = forms.response_summary(response)
            raise LoginChallengeError(
                f"Could not confirm access: the redirect to the confirm access page has no "
                f"Location: {summary}",
                summary=summary,
            )
        target = urljoin(response.url, location)
        if not forms.same_origin(target, self._base_url):
            summary = forms.response_summary(response)
            raise LoginChallengeError(
                f"Could not confirm access: the redirect to the confirm access page leaves the "
                f"GitHub origin: {summary}",
                summary=summary,
            )
        try:
            page = forms.request_with_retry(
                self._session,
                "GET",
                target,
                max_retries=self._max_retries,
                max_delay=self._max_delay,
                timeout=self._timeout,
            )
        except requests.HTTPError as e:
            if e.response is None or e.response.status_code >= 500 or forms.is_retryable(e.response):
                raise
            error_summary = forms.response_summary(e.response)
            raise LoginChallengeError(
                f"Could not open the confirm access page: {error_summary}", summary=error_summary
            ) from e
        if (
            forms.same_origin(page.url, self._base_url)
            and not _is_confirm_access_url(page.url)
            and is_login_url(page.url)
        ):
            page_summary = forms.response_summary(page)
            raise LoginChallengeError(
                f"GitHub sent the confirm access page's redirect to its sign-in page: {page_summary}",
                summary=page_summary,
            )
        return page

    def _check_answer(self, answer: requests.Response, submit_url: str) -> None:
        """Returns if GitHub answered the confirmation with a redirect that
        doesn't send it back to a confirm access or sign-in page; raises
        otherwise."""

        def rejected(problem: str) -> LoginChallengeError:
            summary = forms.response_summary(answer)
            errors = forms.page_errors(answer.text)
            visible = f" Visible errors: {'; '.join(errors)}." if errors else ""
            return LoginChallengeError(
                f"GitHub did not accept the access confirmation: {problem}: {summary}.{visible}",
                summary=summary,
                errors=errors,
            )

        if 300 <= answer.status_code < 400:
            location = (answer.headers.get("Location") or "").strip()
            if not location:
                raise rejected("it answered with a redirect without a Location")
            if answer.status_code in _REPEAT_REQUEST_REDIRECTS:
                # Following it would send the confirmation's POST again, to
                # wherever it points; it isn't followed.
                raise rejected(
                    f"it answered with a redirect that asks for its POST to be sent again "
                    f"({answer.status_code})"
                )
            target = urljoin(submit_url, location)
            if not forms.same_origin(target, submit_url):
                raise rejected("it redirected off the GitHub origin")
            if _is_confirm_access_url(target):
                raise rejected("it redirected back to its confirm access page")
            if is_login_url(target):
                raise rejected("it redirected to its sign-in page")
            return
        if answer.status_code >= 500:
            summary = forms.response_summary(answer)
            raise requests.HTTPError(
                f"Could not confirm access: GitHub answered the confirmation with a server error: "
                f"{summary}",
                response=answer,
            )
        if forms.is_retryable(answer):
            answer.raise_for_status()
        if not 200 <= answer.status_code < 300:
            raise rejected("it answered with a client error")
        # Redirects aren't followed and the form posts to the confirm access
        # path, so a 2xx answer is a page rendered at that path (the confirm
        # access page again) instead of a redirect that sends the session on.
        raise rejected("it answered with a page at the confirm access URL instead of a redirect")
