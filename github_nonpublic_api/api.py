# Copyright 2024 The Authors (see AUTHORS file)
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

"""An API to do things that aren't in the official public GitHub REST API."""

import os.path
import functools
from enum import Enum
import re
from urllib.parse import parse_qs, parse_qsl, urlencode, urljoin, urlparse

import html5lib
import pyotp
import requests
from absl import logging
from configobj import ConfigObj
from typing import Optional

from github_nonpublic_api import forms
from github_nonpublic_api import app_pages
# Public exceptions, so that callers can handle every error an operation
# raises with `from github_nonpublic_api import api`.
from github_nonpublic_api.app_pages import AppNotFoundError as AppNotFoundError
from github_nonpublic_api.app_pages import InvalidAppChangeError as InvalidAppChangeError
from github_nonpublic_api.forms import FormError as FormError
from github_nonpublic_api.forms import FormRejectedError as FormRejectedError
from github_nonpublic_api.forms import OutcomeUnknownError as OutcomeUnknownError
from github_nonpublic_api.forms import PageShapeError as PageShapeError
from github_nonpublic_api.forms import VerificationError as VerificationError

__all__ = [
    "GITHUB_URL",
    "Api",
    "AppNotFoundError",
    "FormError",
    "FormRejectedError",
    "InvalidAppChangeError",
    "LoginChallengeError",
    "OrganizationUsage",
    "OutcomeUnknownError",
    "PageShapeError",
    "VerificationError",
    "create_login_session",
]

GITHUB_URL = "https://github.com"


class LoginChallengeError(forms.FormError, RuntimeError):
    """Login did not complete: GitHub rejected the credentials or the
    two-factor code, showed a captcha or device verification page, or asked
    for a two-factor code that no callback can provide. Or GitHub answered a
    request with its sign-in page, or with its confirm access (sudo) page
    that `Api` could not answer, instead of acting on it."""


# Names of form fields whose values are credentials: the sign-in password,
# the two-factor code (otp), CSRF tokens, and anything else named like a
# token, secret, nonce, key or session.
_SECRET_FIELD_NAME = re.compile(r"password|otp|token|secret|csrf|nonce|session|key", re.I)

# A request body that is plainly a URL-encoded form: name=value fields joined
# by "&", made only of percent-escapes and the characters a URL's query may
# have unescaped (RFC 3986), other than the separators "&", "=" and ";".
# Anything else, such as JSON, is not parsed as a form, since a credential
# could end up in what parses as a field name.
_FORM_FIELD_TEXT = r"(?:[A-Za-z0-9\-._~!$'()*+,/:?@]|%[0-9A-Fa-f]{2})*"
_FORM_FIELD = _FORM_FIELD_TEXT + "=" + _FORM_FIELD_TEXT
_URL_ENCODED_FORM = re.compile(_FORM_FIELD + "(?:&" + _FORM_FIELD + ")*")


def _redacted_form_fields(fields) -> list:
    """`fields`, (name, value) pairs of a form, with the value of each
    credential field (see `_SECRET_FIELD_NAME`) replaced by "[REDACTED]", for
    logs and errors."""
    return [
        (name, forms.REDACTED if _SECRET_FIELD_NAME.search(str(name)) else value)
        for name, value in fields
    ]


def _redacted_body(body, content_type):
    """`body`, a request body, without credentials.

    A URL-encoded form, as a str or bytes with no content type or the
    `application/x-www-form-urlencoded` content type, keeps its fields in order
    with the values of credential fields replaced (see `_redacted_form_fields`).
    Any other body, such as multipart, JSON, a file or a generator, is replaced
    by "[REDACTED]" whole.
    """
    placeholder = forms.REDACTED.encode() if isinstance(body, bytes) else forms.REDACTED
    if isinstance(content_type, bytes):
        content_type = content_type.decode("latin-1")
    mime_type = (content_type or "application/x-www-form-urlencoded").split(";")[0]
    if mime_type.strip().lower() != "application/x-www-form-urlencoded":
        return placeholder
    if isinstance(body, bytes):
        text = body.decode("latin-1")
    elif isinstance(body, str):
        text = body
    else:
        return placeholder
    if not _URL_ENCODED_FORM.fullmatch(text):
        return placeholder
    # Latin-1 maps each byte to one character and back, so values other than
    # credentials keep their bytes whatever character set they were encoded in.
    fields = parse_qsl(text, keep_blank_values=True, strict_parsing=True, encoding="latin-1")
    redacted = urlencode(_redacted_form_fields(fields), encoding="latin-1")
    return redacted.encode("ascii") if isinstance(body, bytes) else redacted


def _redact_request_bodies(error: requests.RequestException) -> None:
    """Removes credentials from the body of every request that `error` holds
    (see `_redacted_body`).

    requests keeps the sent request, whose body is the URL-encoded form
    (with the sign-in form's password or two-factor code), on its errors
    (`error.request`) and on responses (`error.response.request`, and
    `.request` of each redirect in `error.response.history`). Each body is
    redacted on its own, since the requests in a redirect chain need not have
    been sent with the same body.
    """
    response = getattr(error, "response", None)
    responses = [response, *response.history] if response is not None else []
    requests_held = [getattr(error, "request", None)]
    requests_held += [getattr(r, "request", None) for r in responses]
    for request in requests_held:
        if not isinstance(request, requests.PreparedRequest) or request.body is None:
            continue
        if isinstance(request.body, (str, bytes)) and not request.body:
            continue
        if not isinstance(request.body, (str, bytes)):
            # A streamed body may have been sent chunked; the placeholder has a length.
            request.headers.pop("Transfer-Encoding", None)
        request.body = _redacted_body(request.body, request.headers.get("Content-Type"))
        request.prepare_content_length(request.body)


def _get_and_submit_form(
    session, url: str, data_callback=None, form_matcher=lambda form: True
):
    logging.info("Fetching URL %s", url)
    response = session.get(url)
    response.raise_for_status()

    logging.info("Fetching URL %s", response.url)
    for redirect_response in response.history:
        logging.info("Redirected from: %s", redirect_response.url)

    doc = html5lib.parse(response.text, namespaceHTMLElements=False)
    page_forms = doc.findall(".//form")

    submit_form = None
    for form in page_forms:
        if form_matcher(form):
            submit_form = form
            break
    if submit_form is None:
        raise ValueError("Unable to find form")

    action_url = submit_form.attrib["action"]
    # Look at all the inputs under the given form.
    inputs = submit_form.findall(".//input")

    data = dict()
    for form_input in inputs:
        value = form_input.attrib.get("value")
        if value and "name" in form_input.attrib:
            data[form_input.attrib["name"]] = value

    # Have the caller provide additional data
    if data_callback:
        data_callback(data)

    logging.debug("Form data: %s", dict(_redacted_form_fields(data.items())))

    submit_url = urljoin(url, action_url)
    logging.info("Posting form to URL %s", submit_url)

    try:
        response = session.post(submit_url, data=data)
        response.raise_for_status()
    except requests.RequestException as e:
        _redact_request_bodies(e)
        raise
    return response


def _get_url_with_session(session, url: str):
    logging.info("Fetching URL %s", url)
    response = session.get(url)
    response.raise_for_status()
    return response


def _is_login_page(url: str) -> bool:
    """True for GitHub's sign-in, failed sign-in, two-factor and device
    verification pages (/login..., /session, /sessions/...). Also true for
    the confirm access page's path, /sessions/sudo: callers that answer that
    page check `_is_confirm_access_page` first."""
    path = urlparse(url).path.rstrip("/")
    return path in ("/login", "/session") or path.startswith(("/login/", "/sessions/"))


# GitHub's confirm access page ("sudo mode"): before some sensitive actions
# GitHub asks a signed-in user to authenticate again, with a password or a
# two-factor code, and its form posts to the same path. `_is_login_page` also
# matches this path, so callers that answer the page check for it first.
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


def _is_confirm_access_url(url: str) -> bool:
    return forms.ascii_lower(urlparse(url).path.rstrip("/")) == _CONFIRM_ACCESS_PATH


def _confirm_access_forms(doc, page_url: str) -> list:
    """The visible POST forms in `doc` (see `forms.visible_elements`) that
    submit to GitHub's confirm access path on `page_url`'s origin and take a
    password or a two-factor code."""
    found = []
    for element in forms.visible_elements(doc):
        if element.tag != "form":
            continue
        action = forms.action_url(element, page_url)
        is_post = (element.attrib.get("method") or "get").lower() == "post"
        if (
            is_post
            and forms.same_origin(action, page_url)
            and _is_confirm_access_url(action)
            and (_password_fields(doc, element) or _code_fields(doc, element))
        ):
            found.append(element)
    return found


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


def _is_resubmitting_confirm_access_page(response: requests.Response) -> bool:
    """True if `response` renders GitHub's confirm access page with forms
    that post back to the request it answers (see
    `_resubmitting_confirm_access_forms`), as GitHub answers a guarded POST
    that needs access confirmed.

    Such a page is never answered. Its forms carry the guarded POST's
    fields, so answering one would resend that POST with the credential
    attached, performing the action in the same request as the
    confirmation, and this library never resends a POST whose outcome it
    doesn't know. The operation instead starts again from its state read,
    whose GET draws the confirm access page that posts to the confirm access
    path; that page is answered once.

    `_is_confirm_access_page` doesn't recognize this page (its forms don't
    post to the confirm access path); callers check this first.
    """
    if 300 <= response.status_code < 400:
        return False
    return bool(_resubmitting_confirm_access_forms(forms.parse_page(response.text), response.url))


def _enabled_inputs(doc, form) -> list:
    return [
        c for c in forms.enabled_controls(doc, form) if c.tag == "input" and c.attrib.get("name")
    ]


def _password_fields(doc, form) -> list:
    """Names of `form`'s enabled password inputs."""
    return [
        c.attrib["name"] for c in _enabled_inputs(doc, form)
        if (c.attrib.get("type") or "").lower() == "password"
    ]


def _code_fields(doc, form) -> list:
    """Names of `form`'s enabled inputs that take a two-factor code (see
    `_CONFIRM_ACCESS_CODE_FIELD`)."""
    return [
        c.attrib["name"] for c in _enabled_inputs(doc, form)
        if (c.attrib.get("type") or "text").lower() not in ("hidden", "password", "checkbox", "radio")
        and c.attrib["name"] == _CONFIRM_ACCESS_CODE_FIELD
    ]


def _same_confirm_access_form(doc, form, other, page_url: str) -> bool:
    """True if `form` and `other` submit the same fields to the same URL
    (their values, such as CSRF tokens, may differ)."""

    def shape(f):
        return forms.action_url(f, page_url), [name for name, _ in forms.browser_form_data(doc, f)]

    return shape(form) == shape(other)


def _is_confirm_access_page(response: requests.Response) -> bool:
    """True if `response` is, redirects to, or renders in place GitHub's
    confirm access page: its final URL has the page's path; or it is an
    unfollowed redirect whose `Location` on the same origin has that path; or
    it carries a visible confirm access form. GitHub can answer a request for
    a guarded page with the confirm access page itself: a 200 at the
    requested URL, without a redirect.

    The page GitHub renders in place of a guarded POST, whose forms post
    back to that POST's action, is not recognized here; see
    `_is_resubmitting_confirm_access_page`, which callers check first.
    Check this before `_is_login_page`, which matches the page's path too.
    """
    if _is_confirm_access_url(response.url):
        return True
    if 300 <= response.status_code < 400:
        location = response.headers.get("Location")
        if not location:
            return False
        target = urljoin(response.url, location)
        return forms.same_origin(target, response.url) and _is_confirm_access_url(target)
    return bool(_confirm_access_forms(forms.parse_page(response.text), response.url))


def _forget_request_bodies(*objects) -> None:
    """Removes the body of the requests behind each of `objects` (a
    response or a `requests` error, or None): after a confirmation it holds
    the password or two-factor code, which must not stay readable from an
    answer or an error that leaves the confirmer. That includes the request
    `requests` prepares to follow an unfollowed redirect (`Response.next`),
    which keeps the body for a 307 or 308.

    Unlike `_redact_request_bodies`, which keeps the harmless fields of a
    sign-in error's form, this drops each body whole: a confirmation's form
    holds little besides the credential and a CSRF token, so nothing in it is
    worth keeping."""
    for obj in objects:
        response = obj if isinstance(obj, requests.Response) else getattr(obj, "response", None)
        for request in (
            getattr(obj, "request", None),
            getattr(response, "request", None),
            getattr(response, "next", None),
        ):
            if request is None:
                continue
            if hasattr(request, "body"):  # A PreparedRequest.
                request.body = None
            if hasattr(request, "data"):  # A Request that wasn't prepared.
                request.data = None


class _AccessConfirmer:
    """Answers GitHub's confirm access page at most once.

    Each operation creates one (see `Api._access_confirmer`) and calls it
    with a response that `_is_confirm_access_page` recognized. It submits
    one of the page's forms once, without following the redirect GitHub
    answers with: the password form when one is visible (GitHub shows one to
    clients without script, inside <noscript>, next to its authenticator app
    form; copies of the same form count once) and a password was given, so
    no TOTP step is spent; otherwise the two-factor code form, with a code
    from `tfa_callback`. It returns when GitHub answers with a redirect to
    somewhere on the GitHub origin other than the confirm access or sign-in
    page. That doesn't prove GitHub accepted the confirmation: the caller's
    next request shows whether it did, and a second confirm access page then
    raises `LoginChallengeError`. The caller sends a GET once more, but
    doesn't resend a guarded POST: it starts its operation again from the
    step that reads the state, which decides whether to submit a fresh form.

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
        return f"<_AccessConfirmer base_url={self._base_url!r} used={self.used}>"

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
                page or a client error instead of a redirect, or with a 307
                or 308 redirect to a GET's confirm access page).
            forms.OutcomeUnknownError: GitHub answered the confirmation with
                a 307 or 308 redirect, which asks for the confirmation's POST
                to be sent again to its Location, and `response` answered a
                POST. The redirect isn't followed, but GitHub may have kept
                the guarded POST to perform it once access is confirmed, so
                whether it took effect is unknown.
            requests.HTTPError: Retries on a rate limit or server error
                opening the page were exhausted, or GitHub rate limited the
                confirmation or answered it with a server error (5xx); its
                `response` tells which.
            requests.ConnectionError, requests.Timeout: The confirmation got
                no answer: the connection failed or broke off, or timed out.
                It is the type of the transport error it is chained to (the
                nearest type `requests` defines), or `requests.ConnectionError`
                if that was neither.
            requests.RequestException: The page couldn't be fetched.

        Any exception `tfa_callback` raises propagates unchanged, and
        nothing is sent then.

        A confirmation changes no app state, so a server error or a lost
        answer is a connection failure, not an unknown outcome
        (`forms.OutcomeUnknownError`): the confirmation is never resent, and
        the operation may be called again. The request bodies of the answer
        and of these errors, including a chained one, are removed, since
        they carry the credential.
        """
        summary = forms.response_summary(response)
        if self.used:
            raise LoginChallengeError(
                f"GitHub asked to confirm access again in the same call: {summary}",
                summary=summary,
            )
        self.used = True
        guarded_request = getattr(response, "request", None)
        guards_post = (getattr(guarded_request, "method", None) or "").upper() == "POST"
        page = self._open_page(response)
        summary = forms.response_summary(page)

        def challenge(problem: str) -> LoginChallengeError:
            return LoginChallengeError(f"Could not confirm access: {problem}: {summary}", summary=summary)

        if not forms.same_origin(page.url, self._base_url):
            raise challenge("the confirm access page is not on the GitHub origin")
        doc = forms.parse_page(page.text)
        # Answering would resend the guarded POST, credential attached; see
        # `_is_resubmitting_confirm_access_page`.
        if _resubmitting_confirm_access_forms(doc, page.url):
            raise challenge(
                "the page's forms post back to the request GitHub guarded, with that request's "
                "fields, instead of to the confirm access path, so answering one would send that "
                "request again; it is not answered"
            )
        candidates = _confirm_access_forms(doc, page.url)
        password_forms = [f for f in candidates if _password_fields(doc, f)]
        code_forms = [f for f in candidates if not _password_fields(doc, f)]
        if password_forms and (self._password or not code_forms):
            # GitHub repeats its password form inside <noscript>, so a page
            # can show the same form twice; copies are answered once.
            form = password_forms[0]
            if len(_password_fields(doc, form)) != 1 or any(
                not _same_confirm_access_form(doc, other, form, page.url)
                for other in password_forms[1:]
            ):
                raise challenge("expected one confirm access form with one password field")
            if not self._password:
                raise challenge("the form asks for a password, but none was given")
            field = _password_fields(doc, form)[0]
        elif code_forms:
            # Also when the page offers a password form but no password was
            # given: the code form confirms access as well.
            if len(code_forms) != 1 or len(_code_fields(doc, code_forms[0])) != 1:
                raise challenge("expected one confirm access form with one two-factor code field")
            form = code_forms[0]
            if self._tfa_callback is None:
                raise challenge(
                    "the page asks for a password or a two-factor code, but neither a password nor "
                    "a tfa_callback was given"
                    if password_forms
                    else "the form asks for a two-factor code, but no tfa_callback was given"
                )
            field = _code_fields(doc, form)[0]
        else:
            raise challenge("the page has no confirm access form with a password or code field")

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
        if field == _CONFIRM_ACCESS_CODE_FIELD:
            code = self._tfa_callback()
            if code is None or not str(code).strip():
                raise challenge("tfa_callback returned no two-factor code")
            credential = str(code)
        else:
            credential = self._password
        data = forms.browser_form_data(doc, form, values={field: credential})
        submit_url = forms.action_url(form, page.url)
        logging.info("Confirming access at %s", submit_url)
        answer = self._submit(submit_url, data)
        self._check_answer(answer, submit_url, guards_post)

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
            if isinstance(e, (requests.ConnectionError, requests.Timeout)):
                # The nearest type that requests defines: an adapter's own
                # subclass may not take a message alone.
                error_type = next(
                    t for t in type(e).__mro__ if t.__module__ == requests.exceptions.__name__
                )
            elif forms._never_sent(e):
                # Raised while preparing the request, such as an invalid URL.
                raise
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
            return response
        target = urljoin(response.url, response.headers.get("Location", ""))
        summary = forms.response_summary(response)
        if not forms.same_origin(target, self._base_url):
            raise LoginChallengeError(
                f"Could not confirm access: the redirect to the confirm access page leaves the "
                f"GitHub origin: {summary}",
                summary=summary,
            )
        try:
            page = forms.request_with_retry(
                self._session, "GET", target, max_retries=self._max_retries,
                max_delay=self._max_delay, timeout=self._timeout,
            )
        except requests.HTTPError as e:
            if e.response is None or forms.is_retryable(e.response):
                raise
            error_summary = forms.response_summary(e.response)
            raise LoginChallengeError(
                f"Could not open the confirm access page: {error_summary}", summary=error_summary
            ) from e
        if not _is_confirm_access_url(page.url) and _is_login_page(page.url):
            page_summary = forms.response_summary(page)
            raise LoginChallengeError(
                f"GitHub sent the confirm access page's redirect to its sign-in page: {page_summary}",
                summary=page_summary,
            )
        return page

    def _check_answer(self, answer: requests.Response, submit_url: str, guards_post: bool) -> None:
        """Returns if GitHub answered the confirmation with a redirect that
        doesn't send it back to a confirm access or sign-in page; raises
        otherwise. `guards_post` tells whether the confirm access page
        answered a POST."""
        summary = forms.response_summary(answer)
        errors = forms.page_errors(answer.text)

        def rejected(problem: str) -> LoginChallengeError:
            visible = f" Visible errors: {'; '.join(errors)}." if errors else ""
            return LoginChallengeError(
                f"GitHub did not accept the access confirmation: {problem}: {summary}.{visible}",
                summary=summary,
                errors=errors,
            )

        if 300 <= answer.status_code < 400:
            location = answer.headers.get("Location")
            if not location:
                raise rejected("it answered with a redirect without a Location")
            if answer.status_code in _REPEAT_REQUEST_REDIRECTS:
                # Following it would send the confirmation's POST again, to
                # wherever it points; it isn't followed.
                if guards_post:
                    raise forms.OutcomeUnknownError(
                        f"GitHub answered the access confirmation with a redirect that asks for "
                        f"its POST to be sent again ({answer.status_code}); it was not, but GitHub "
                        f"answered a POST with its confirm access page and may perform that POST "
                        f"once access is confirmed, so whether it took effect is unknown: {summary}",
                        summary=summary,
                    )
                raise rejected(
                    f"it answered with a redirect that asks for its POST to be sent again "
                    f"({answer.status_code})"
                )
            target = urljoin(submit_url, location)
            if not forms.same_origin(target, submit_url):
                raise rejected("it redirected off the GitHub origin")
            if _is_confirm_access_url(target):
                raise rejected("it redirected back to its confirm access page")
            if _is_login_page(target):
                raise rejected("it redirected to its sign-in page")
            return
        if answer.status_code >= 500:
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


def _normalize_base_url(base_url: str) -> str:
    """`base_url` without a trailing slash.

    Raises:
        ValueError: `base_url` is not the absolute http(s) URL of a web root,
            for example a bare host name such as "github.example.com", or a
            URL with a path, query or fragment such as
            "https://github.example.com/prefix". Page paths are appended to
            `base_url`, and sign-in pages are recognized by their path from
            the host's root, so a path, query or fragment would break both.
    """
    parsed = urlparse(base_url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or parsed.path.strip("/")
        or parsed.params
        # Not parsed.query or parsed.fragment: those are "" for a bare "?" or "#".
        or "?" in base_url
        or "#" in base_url
    ):
        raise ValueError(
            f"base_url must be an absolute http(s) URL of the web root, such as "
            f"'https://github.example.com', with no path, query or fragment, got [{base_url}]"
        )
    return base_url.rstrip("/")


def create_login_session(
    username: str,
    password: str,
    tfa_callback=None,
    session: Optional[requests.Session] = None,
    base_url: str = GITHUB_URL,
) -> requests.Session:
    """Create a requests.Session object with logged in GitHub cookies for the user.

    Args:
        username: The account to sign in as.
        password: The account's password.
        tfa_callback: Returns the current TOTP code. If None, the account must
            not require two-factor authentication.
        session: Session to sign in. Its cookies are cleared, but its
            adapters are left as they are, so it has transport retries only
            if the caller mounted them. If None, a new session is created
            with transport retries mounted (see
            `forms.configure_session_adapters`).
        base_url: The GitHub web root, for example "https://github.com" or a
            GitHub Enterprise Server URL such as "https://github.example.com".

    Raises:
        LoginChallengeError: GitHub did not sign the user in: it rejected the
            credentials or the two-factor code, stopped at a captcha or
            device verification page, or asked for a two-factor code without
            a `tfa_callback`.
        ValueError: `base_url` is not the absolute http(s) URL of a web root.
    """
    base_url = _normalize_base_url(base_url)
    base_host = urlparse(base_url).netloc
    if session is None:
        session = requests.Session()
        # A caller-supplied session keeps its own adapters, such as a custom
        # transport.
        forms.configure_session_adapters(session)

    # Clear cookies before re-authentication
    session.cookies.clear()

    def _login_callback(data):
        data.update(dict(login=username, password=password))

    res = _get_and_submit_form(
        session=session, url=f"{base_url}/login", data_callback=_login_callback
    )
    asked_for_code = "two-factor" in res.url
    if tfa_callback is None:
        # Without a TOTP callback the sign-in must be complete now: a sign-in,
        # two-factor or device verification page means it is not.
        if asked_for_code:
            raise LoginChallengeError(
                f"Login requires two-factor authentication, but no tfa_callback was given. "
                f"Stuck at: {res.url}"
            )
        if _is_login_page(res.url):
            message = (
                f"Sign-in did not complete (wrong credentials, captcha or device verification). "
                f"Stuck at: {res.url}"
            )
            logging.error("%s", message)
            raise LoginChallengeError(message)
        return session

    # With a TOTP callback GitHub must ask for the code next; any other page on
    # the same host is a challenge.
    if not asked_for_code and base_host in res.url:
        message = (
            f"Login challenged by GitHub: expected a two-factor prompt after the password "
            f"(wrong credentials, captcha or device verification?). Stuck at: {res.url}"
        )
        logging.error("%s", message)
        raise LoginChallengeError(message)

    def _tfa_callback(data):
        data.update(dict(otp=tfa_callback()))

    res = _get_and_submit_form(
        session=session,
        url=f"{base_url}/sessions/two-factor",
        data_callback=_tfa_callback,
    )
    # GitHub sends a session past the sign-in pages once it accepts the code;
    # still being on one (such as the two-factor page) means it did not.
    if urlparse(res.url).netloc.lower() == base_host.lower() and _is_login_page(res.url):
        message = f"Two-factor code was not accepted. Stuck at: {res.url}"
        logging.error("%s", message)
        raise LoginChallengeError(message)

    return session


_CREATE_ORG_URL = "{base_url}/account/organizations/new?plan=free"
_INSTALL_APP_URL = "{base_url}/apps/{app_name}/installations/new/permissions?target_id={org_id}"
_APP_SUSPEND_URL = "{base_url}/organizations/{org_name}/settings/installations/{app_install_id}"
_REQUEST_USAGE_URL = "{base_url}/enterprises/{enterprise_name}/settings/billing"
_USAGE_REPORT_URL = "{base_url}/enterprises/{enterprise_name}/settings/metered_exports/{report_id}"
_REQUEST_DORMANTUSERS_URL = (
    "{base_url}/enterprises/{enterprise_name}/settings/compliance"
)
_UPDATE_APP_INSTALL_URL = "{base_url}/organizations/{org_name}/settings/installations/{app_install_id}/permissions/update"
_UPDATE_SECURITY_ANALYSIS_URL = (
    "{base_url}/organizations/{org_name}/settings/security_analysis"
)
_UPDATE_GHAS_SETTINGS_URL = (
    "{base_url}/organizations/{org_name}/settings/security_analysis/ghas_settings"
)
# Apps owned by the signed-in user live under _USER_APPS_PATH; apps owned by an
# organization under _ORG_APPS_PATH. Each has a "new" page that accepts a
# manifest.
_USER_APPS_PATH = "/settings/apps"
_ORG_APPS_PATH = "/organizations/{org_name}/settings/apps"
# The manifest confirmation form's field naming the account that will own the
# app. It identifies the form and its owner, not the form's action: GitHub
# answers a manifest posted to an organization's new-app page with a redirect
# to /settings/apps/manifest, whose form posts to /settings/apps as the user's
# own confirmation form does, and answers one posted to an organization whose
# apps the user can't create with the user's form, which would make the app
# owned by the signed-in user instead.
_MANIFEST_OWNER_FIELD = "integration_manifest[owner_login]"


def _signed_in_login(doc) -> str:
    """The login of the signed-in user, from the `user-login` `<meta>` tag
    GitHub puts on every page, or "" if the page has none."""
    meta = doc.find(".//meta[@name='user-login']")
    return (meta.attrib.get("content") or "").strip() if meta is not None else ""


def _offered_owner_logins(doc, form) -> list:
    """The values a browser would submit for `form`'s owner field: the
    account GitHub offers to create the app for."""
    return [value for name, value in forms.browser_form_data(doc, form) if name == _MANIFEST_OWNER_FIELD]


def _manifest_confirmation_candidates(doc, page: requests.Response) -> list:
    """The POST forms on `page` that submit to `page`'s host and have an
    owner field, wherever they submit to on that host."""
    page_host = urlparse(page.url).netloc.lower()
    candidates = []
    for form in doc.findall(".//form"):
        action = urlparse(urljoin(page.url, form.attrib.get("action") or page.url))
        is_post = (form.attrib.get("method") or "get").lower() == "post"
        has_owner_field = any(
            c.attrib.get("name") == _MANIFEST_OWNER_FIELD for c in forms.browser_controls(doc, form)[0]
        )
        if is_post and action.netloc.lower() == page_host and has_owner_field:
            candidates.append(form)
    return candidates


def _unexpected_page_error(message: str, response: requests.Response) -> forms.FormError:
    """`FormRejectedError` if `response` shows visible errors, else
    `PageShapeError` with a redacted excerpt of the body as `body_excerpt`.
    The message carries those errors and the response summary, never the
    body."""
    summary = forms.response_summary(response)
    errors = forms.page_errors(response.text)
    if errors:
        return forms.FormRejectedError(
            f"{message}: {summary}. Visible errors: {'; '.join(errors)}.",
            summary=summary,
            errors=errors,
        )
    return forms.PageShapeError(
        f"{message}: {summary}. Visible errors: none.",
        summary=summary,
        body_excerpt=forms.redacted_body_excerpt(response.text),
    )


def _find_manifest_confirmation_form(doc, page: requests.Response, org_name: Optional[str]):
    """Returns the form on `page` that confirms a posted manifest for
    `org_name`, or for the signed-in user if `org_name` is None.

    GitHub does not document that form, and its action need not be under the
    path the manifest was posted to, so this accepts exactly one POST form to
    `page`'s host with an `integration_manifest[owner_login]` field. A browser
    must submit exactly one value for that field, equal to `org_name` or the
    signed-in user's login (ignoring case: GitHub logins are
    case-insensitive), and the form must have a submit button.

    Raises:
        forms.FormRejectedError: There is no such form and the page shows
            visible errors (for example, an invalid manifest).
        forms.PageShapeError: There is no such form or more than one, it
            offers to create the app for another account (for example the
            signed-in user, who can't create `org_name`'s apps), the
            signed-in user can't be told from the page, or the form has no
            submit button. Its `body_excerpt` is a redacted excerpt of
            `page`.
    """
    summary = forms.response_summary(page)

    def page_shape_error(message: str) -> forms.PageShapeError:
        return forms.PageShapeError(
            f"{message}: {summary}.", summary=summary, body_excerpt=forms.redacted_body_excerpt(page.text)
        )

    candidates = _manifest_confirmation_candidates(doc, page)
    if len(candidates) != 1:
        if not candidates and forms.page_errors(page.text):
            raise _unexpected_page_error("GitHub rejected the manifest", page)
        actions = [urlparse(f.attrib.get("action", "")).path for f in doc.findall(".//form")]
        raise page_shape_error(
            f"Expected one manifest confirmation form with an {_MANIFEST_OWNER_FIELD} field, found "
            f"{len(candidates)}. Form actions on the page: {actions}"
        )

    form = candidates[0]
    offered = _offered_owner_logins(doc, form)
    if len(offered) != 1:
        raise page_shape_error(
            f"The manifest confirmation form submits {len(offered)} values for {_MANIFEST_OWNER_FIELD}, "
            f"not one"
        )
    signed_in = _signed_in_login(doc)
    if org_name:
        if offered[0].lower() != org_name.lower():
            user = f"[{signed_in}]" if signed_in else "the signed-in user"
            raise page_shape_error(
                f"GitHub offered to create the app for [{offered[0]}], not [{org_name}] (is {user} "
                f"an owner of [{org_name}]?)"
            )
    elif not signed_in:
        raise page_shape_error(
            f"GitHub offered to create the app for [{offered[0]}], but the page doesn't say which "
            f"user is signed in (no user-login <meta> tag), so it can't be checked"
        )
    elif offered[0].lower() != signed_in.lower():
        raise page_shape_error(
            f"GitHub offered to create the app for [{offered[0]}], not for the signed-in user "
            f"[{signed_in}]"
        )

    if not any(forms.is_submit_button(c) for c in forms.browser_controls(doc, form)[0]):
        raise page_shape_error(
            "The manifest confirmation form has no submit button, so a browser couldn't submit it either"
        )
    return form


def _has_code(url: str) -> bool:
    """True if `url` has a `code` query parameter that isn't blank."""
    return any(code.strip() for code in parse_qs(urlparse(url).query).get("code", []))


# A non-empty `code` query parameter's name and value in a URL.
_URL_CODE_PARAMETER = re.compile(r"([?&]code=)([^&#]+)", re.I)


def _redact_code(url: str) -> str:
    """`url` with the value of each `code` query parameter replaced by
    "[REDACTED]": the code converts into the app's private key."""
    return _URL_CODE_PARAMETER.sub(lambda m: m.group(1) + forms.REDACTED, url)


def _manifest_redirect_error(response: requests.Response, submit_url: str) -> forms.FormError:
    """The error for a redirect that answered a manifest confirmation. GitHub
    delivers the callback URL on a continue-setup page, not by a redirect
    (see `_manifest_callback_from_page`). The message never carries the
    redirect's `code`, if it has one.

    Returns:
        LoginChallengeError: GitHub redirected to its sign-in or sudo
            confirmation page on `submit_url`'s host, so it did not act on
            the confirmation.
        forms.OutcomeUnknownError: Any other redirect, even to a URL with a
            `code`. GitHub may have accepted the confirmation.
    """
    location = response.headers.get("Location", "")
    target_url = urljoin(submit_url, location)
    summary = forms.response_summary(response)
    if (
        location
        and urlparse(target_url).netloc.lower() == urlparse(submit_url).netloc.lower()
        and _is_login_page(target_url)
    ):
        return LoginChallengeError(
            f"The manifest confirmation was redirected to GitHub's sign-in or sudo confirmation "
            f"page [{_redact_code(location)}], so GitHub did not act on it. {summary}",
            summary=summary,
        )
    return forms.OutcomeUnknownError(
        f"The manifest confirmation was answered with a redirect to [{_redact_code(location)}] "
        f"instead of a page with the callback URL, so whether GitHub accepted it is unknown. "
        f"{summary}",
        summary=summary,
    )


# The id of the link on the page GitHub answers a manifest confirmation with
# ("You are being redirected to continue setup of your GitHub App. If your
# browser does not redirect you automatically, please visit this setup
# page"). Its href is the callback URL with the code.
_MANIFEST_CALLBACK_LINK_ID = "redirect"
# The content of a <meta http-equiv="refresh">, as HTML parses it: a delay,
# then optionally ";" or ",", an optional "url=" and the URL, optionally
# quoted. For example "0; url='/callback?code=...'" or "0;/callback?code=...".
_META_REFRESH_CONTENT = re.compile(
    r"""\s*[\d.]*\s*[;,]?\s*(?:url\s*=\s*)?(?:'([^']*)'?|"([^"]*)"?|(.*))""", re.I | re.S
)


def _meta_refresh_target(content: str) -> str:
    """The URL of a `<meta http-equiv="refresh">` with `content`, or ""."""
    match = _META_REFRESH_CONTENT.match(content)
    return next((group for group in match.groups() if group is not None), "") if match else ""


def _page_callback_urls(response: requests.Response) -> list:
    """The distinct absolute URLs with a `code` that `response`'s page sends
    a browser to: the href of its `a#redirect` link and the target of a
    `<meta http-equiv="refresh">`."""
    doc = forms.parse_page(response.text)
    targets = [
        a.attrib.get("href") or ""
        for a in doc.iter("a")
        if a.attrib.get("id") == _MANIFEST_CALLBACK_LINK_ID
    ]
    targets += [
        _meta_refresh_target(meta.attrib.get("content") or "")
        for meta in doc.iter("meta")
        if (meta.attrib.get("http-equiv") or "").strip().lower() == "refresh"
    ]
    urls = []
    for target in targets:
        url = urljoin(response.url, target.strip())
        if target.strip() and _has_code(url) and url not in urls:
            urls.append(url)
    return urls


def _manifest_callback_from_page(response: requests.Response) -> str:
    """The callback URL with the conversion `code` on the page that answered
    a manifest confirmation without a redirect.

    GitHub answers the confirmation with a 200 page that says it is
    redirecting the browser to continue setting up the app, and puts the
    callback URL in a `<meta http-equiv="refresh">` and in its `a#redirect`
    link. A single URL with a code (from either) is returned whatever the
    page's status and visible errors, because the code is the only way to
    the app's credentials.

    Raises:
        forms.FormRejectedError: The page has no URL with a code and shows
            visible errors.
        forms.PageShapeError: The page has no URL with a code or visible
            errors, and a client error status (4xx), which GitHub returns
            when it refuses a request. Its `body_excerpt` holds a redacted
            excerpt of the page.
        forms.OutcomeUnknownError: The page has a 2xx status, no URL with a
            code and no visible errors, or it has several different URLs
            with a code, so whether GitHub accepted the confirmation is
            unknown. Its `body_excerpt` holds a redacted excerpt of the page.
    """
    urls = _page_callback_urls(response)
    if len(urls) == 1:
        return urls[0]
    errors = forms.page_errors(response.text)
    if not urls and (errors or not response.ok):
        raise _unexpected_page_error("GitHub did not accept the manifest confirmation", response)
    summary = forms.response_summary(response)
    if urls:
        problem = f"links to {len(urls)} different URLs with a code"
    else:
        problem = (
            f"has no a#{_MANIFEST_CALLBACK_LINK_ID} link or meta refresh to a URL with a code"
        )
    raise forms.OutcomeUnknownError(
        f"The manifest confirmation was answered without a redirect by a page that {problem}, "
        f"so whether GitHub accepted it is unknown: {summary}. "
        f"Visible errors: {'; '.join(errors) or 'none'}.",
        summary=summary,
        errors=errors,
        body_excerpt=forms.redacted_body_excerpt(response.text),
    )


class OrganizationUsage(Enum):
    """Organization Usage for Organization Creation."""

    PERSONAL = "standard"
    BUSINESS = "corporate"


class Api(object):
    """API Endpoing for doing non-public things to GitHub.

    Ideally these would all exist as REST API endpoints, but instead we get
    to pretend to be a real user.
    """

    def __init__(
        self,
        username: str,
        password: str,
        tfa_callback=None,
        session: Optional[requests.Session] = None,
        base_url: str = GITHUB_URL,
        max_retries: int = forms.MAX_RETRIES,
        max_delay: float = forms.MAX_DELAY_SECONDS,
    ):
        """Signs in, unless a session is given.

        `base_url` is the GitHub web root: "https://github.com" (the default)
        or a GitHub Enterprise Server URL such as "https://github.example.com".

        `password` and `tfa_callback` are kept, in private attributes, also
        when a session is given: operations that GitHub guards with its
        confirm access (sudo) page answer it with them, and never sign in.
        `username` is used only to sign in; the confirm access page doesn't
        ask for it, so it isn't kept.

        `max_retries` and `max_delay` apply to `transfer_app_to_enterprise`,
        including confirming access for it: they bound how often, and for at
        most how many seconds each time before jitter, it retries a
        rate-limited or failed GET (see `forms.request_with_retry`). Each
        wait adds a random 0.1 to 1 second, so `max_delay=0` still waits up
        to a second per retry; `max_retries=0` makes a rate-limited GET fail
        at once, without waiting (with `requests.HTTPError`, or
        `OutcomeUnknownError` for a read that decides a POST's outcome).
        Other methods use their own defaults. They never cause a POST to be
        resent.

        Raises:
            ValueError: `base_url` is not the absolute http(s) URL of a web
                root, or `max_retries` or `max_delay` is negative.
        """
        self._base_url = _normalize_base_url(base_url)
        if max_retries < 0 or max_delay < 0:
            raise ValueError(
                f"max_retries and max_delay must not be negative, got {max_retries} and {max_delay}"
            )
        self._password = password
        self._tfa_callback = tfa_callback
        self._max_retries = max_retries
        self._max_delay = max_delay
        self._session = session or create_login_session(
            username=username,
            password=password,
            tfa_callback=tfa_callback,
            session=session,
            base_url=self._base_url,
        )

    def _access_confirmer(self, timeout: int) -> _AccessConfirmer:
        """A confirmer for one operation: it answers GitHub's confirm access
        page in the response it is given once, with this `Api`'s
        credentials, and raises `LoginChallengeError` if called again (see
        `_AccessConfirmer`).

        Operations that GitHub may guard with that page, such as changes to
        a GitHub App's settings, each create one internally; their callers
        don't opt in or do anything else. Without a password or a
        `tfa_callback` that the page can take, the confirmer raises
        `LoginChallengeError` and submits nothing.
        """
        return _AccessConfirmer(
            self._session, self._base_url, self._password, self._tfa_callback, timeout,
            max_retries=self._max_retries, max_delay=self._max_delay,
        )

    def request_usage(self, enterprise_name: str, days: int = 30) -> requests.Response:
        """Requests a GitHub usage report.

        Github will send an email link when the report is available.
        """

        def _request_usage_callback(data):
            data["days"] = days

        action = f"/enterprises/{enterprise_name}/settings/metered_exports"
        url = _REQUEST_USAGE_URL.format(
            base_url=self._base_url, enterprise_name=enterprise_name
        )
        return _get_and_submit_form(
            session=self._session,
            url=url,
            data_callback=_request_usage_callback,
            form_matcher=lambda form: form.attrib.get("action") == action,
        )

    def create_app_from_manifest(
        self,
        manifest_payload: str,
        state: str,
        org_name: Optional[str] = None,
        timeout: int = forms.DEFAULT_TIMEOUT_SECONDS,
    ) -> str:
        """Confirms a GitHub App manifest; returns the callback URL with its code.

        Follows GitHub's manifest flow
        (https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest)
        the way a browser does:

        1.  POST `manifest_payload` with `state` to the new-app page of the
            signed-in user, or of `org_name` if set. This changes nothing;
            GitHub answers with a redirect to a confirmation page.
        2.  Check that the confirmation form makes `org_name` (or the
            signed-in user) the app's owner, then submit it exactly as a
            browser would, without following any redirect.
        3.  Return the URL GitHub sends the browser to next: the manifest's
            `redirect_url` with the single-use `code` and `state` query
            parameters. GitHub answers the confirmation with a 200 page
            saying it is redirecting to continue setting up the app, whose
            `<meta http-equiv="refresh">` and `a#redirect` link hold it.

        Exchange the code for the app's ID and private key with the REST API
        (`POST /app-manifests/{code}/conversions`), and check that `state`
        matches. The code is delivered only here. The exchange is what
        registers the app: confirming the manifest does not, so if the code is
        lost after the confirmation, no app is left behind.

        Args:
            manifest_payload: The manifest, JSON-encoded.
            state: Opaque value GitHub echoes back in the callback URL.
            org_name: Organization that will own the app; the signed-in user
                if None. The signed-in user must be allowed to create the
                organization's apps (an organization owner).
            timeout: Seconds to wait for each HTTP response.

        Raises:
            LoginChallengeError: GitHub sent the session to its sign-in or
                sudo confirmation page. No app was created.
            forms.FormRejectedError: GitHub rendered visible errors instead of
                the confirmation page, or answered the confirmation with
                visible errors and no URL with a `code`.
            forms.PageShapeError: The manifest was answered with an error
                status or without a single confirmation form with a submit
                button, or the confirmation form would make another account
                the app's owner (as GitHub offers when the signed-in user
                can't create `org_name`'s apps); the confirmation was not
                sent. Or the confirmation was answered with a client error
                status (4xx) and no URL with a `code`. Its `body_excerpt`
                holds a redacted excerpt of the page.
            forms.OutcomeUnknownError: The confirmation may have reached
                GitHub, but no definitive answer came back; GitHub answered
                with a redirect (even to a URL with a `code`) to anywhere
                but its sign-in or sudo confirmation page; or it answered
                with a page that links to several different URLs with a
                `code`, or with a 2xx page that has no URL with a `code` and
                no visible errors (for these pages, `body_excerpt` holds a
                redacted excerpt). Whether GitHub accepted the confirmation
                is unknown; no app was registered either way, since that
                takes exchanging a code and the caller gets none.
            requests.RequestException: Step 1 failed, or the confirmation was
                never sent or was rate limited. No app was created. Step 1 is
                retried on rate limits and server errors. It is not retried
                on read errors (a read timeout or dropped connection), since
                the transport retries don't resend a POST after one. With a
                session passed to `Api(session=...)` or
                `create_login_session(session=...)` it has no transport
                retries at all, not even for connection failures, unless the
                caller mounted them (see `forms.configure_session_adapters`).
        """
        apps_path = _ORG_APPS_PATH.format(org_name=org_name) if org_name else _USER_APPS_PATH
        try:
            preview = forms.request_with_retry(
                self._session,
                "POST",
                f"{self._base_url}{apps_path}/new",
                params={"state": state},
                data={"manifest": manifest_payload},
                # Posting a manifest only renders the confirmation page.
                retry_unsafe_methods=True,
                timeout=timeout,
            )
        except requests.HTTPError as e:
            if e.response is None or forms.is_retryable(e.response):
                raise
            # For example a 404 for an organization the user doesn't own:
            # retrying cannot help.
            raise _unexpected_page_error(
                "GitHub did not render the manifest confirmation page", e.response
            ) from e
        if _is_login_page(preview.url):
            raise LoginChallengeError(
                f"The manifest was answered with GitHub's sign-in or sudo confirmation page. "
                f"{forms.response_summary(preview)}",
                summary=forms.response_summary(preview),
            )

        doc = forms.parse_page(preview.text)
        form = _find_manifest_confirmation_form(doc, preview, org_name)
        data = forms.browser_form_data(doc, form)
        submit_url = urljoin(preview.url, form.attrib.get("action") or preview.url)
        logging.info("Confirming GitHub App manifest at %s", submit_url)
        response = forms.submit_once(
            self._session, submit_url, data=data, allow_redirects=False, timeout=timeout
        )

        if 300 <= response.status_code < 400:
            raise _manifest_redirect_error(response, submit_url)
        if forms.is_retryable(response):
            # Rate limited before GitHub acted on the confirmation.
            response.raise_for_status()
        return _manifest_callback_from_page(response)

    def transfer_app_to_enterprise(
        self,
        org_name: str,
        app_slug: str,
        enterprise_slug: str,
        timeout: int = forms.DEFAULT_TIMEOUT_SECONDS,
    ) -> bool:
        """Transfers a private organization-owned GitHub App to an enterprise.

        GitHub has no REST API for this, so it follows the web UI's flow,
        as the same user both starting and completing the transfer, which
        requires an owner of the organization who is also an owner of the
        enterprise:

        1.  Read the ownership from the organization's advanced settings
            page of the app, or from the enterprise's app page if that is
            404. If the enterprise owns the app, return False. If the
            advanced page links a pending transfer to the enterprise, go to
            step 4.
        2.  Check that the app is private and has the transfer form, and
            find the enterprise among the form's transfer suggestions (its
            `Business/<id>` value; an organization or user with the same
            name is never chosen).
        3.  Submit the transfer. GitHub redirects to the new transfer's page,
            or to a page whose flash message says why it refused.
        4.  Open the transfer page and submit Complete transfer. The page
            comes from the advanced page's link or from the Location of
            GitHub's answer to the transfer, whose path must name the
            enterprise; that page isn't checked to name the app (by design:
            it is the page GitHub sent this call to, and the ownership read
            in step 5 decides the outcome).
        5.  Read the ownership again: if the enterprise owns the app, return
            True.

        GET requests are retried (see `Api(max_retries=..., max_delay=...)`)
        but form POSTs never are. The method never signs in: if GitHub
        answers with its sign-in page before any POST of the call, it
        raises `LoginChallengeError`, and the caller signs in again and
        calls it again. If GitHub answers with its confirm access (sudo)
        page, it is answered at most once per call with this `Api`'s
        password or `tfa_callback`. If that page
        answered a POST, the POST isn't resent: the method starts again from
        step 1, at most once, and submits a fresh transfer or Complete
        transfer form only if that read shows the earlier POST didn't take
        effect. GitHub can answer a POST with that page rendered in place,
        with forms that post back to the POST's own action with its fields;
        that page is never answered (it would send the POST again, with the
        credential): the method starts again from step 1 the same way, and
        access is confirmed on the page GitHub answers that read with.
        Once a POST of the call may have taken effect, a sign-in page or an
        access confirmation that fails, or a POST answered with the confirm
        access page after that restart, raises `OutcomeUnknownError`
        instead, and no further POST is sent.
        Calling the method again after any exception, with the same
        arguments, is safe: step 1 sees whatever an earlier call did, and a
        transfer left pending is completed without submitting another.
        Concurrent calls on the same session are not supported.

        Args:
            org_name: The organization that owns the app.
            app_slug: The app's slug, as in its settings URL.
            enterprise_slug: The enterprise to transfer it to.
            timeout: Seconds to wait for each HTTP response.

        Returns:
            True if this call changed the app's owner (it submitted the
            transfer, completed a pending one, or both); False if the
            enterprise already owned the app and nothing was submitted. A
            call that raised after its POST took effect leaves the app
            enterprise-owned, so calling again then returns False although
            the earlier call transferred it.

        Raises:
            ValueError: `org_name`, `app_slug` or `enterprise_slug` is empty,
                "." or "..", or contains a slash, backslash, "?", "#", "%",
                whitespace or a control character. Nothing was sent.
            AppNotFoundError: The organization's advanced page and the
                enterprise's app page both answered 404: no such app under
                either owner, or the organization doesn't exist or the
                signed-in user doesn't own it (GitHub answers all of these
                the same). Raised only before any POST that GitHub may have
                acted on; after one, an app that is gone raises
                OutcomeUnknownError.
            InvalidAppChangeError: The app is public; a transfer of it to
                another account is pending (it is never cancelled); or GitHub
                doesn't offer the enterprise as a transfer target (it
                doesn't exist, the organization isn't part of it, or the
                signed-in user lacks access to it). Raised before any POST
                that GitHub may have acted on, except for a transfer pending
                to another account that the ownership read after a POST
                finds; the message then says that the POST may have taken
                effect.
            FormRejectedError: GitHub refused a submission and showed why;
                for the transfer, the flash message of the page it
                redirected to (for example "This GitHub App cannot be
                transferred."). The ownership read afterwards shows that the
                submission did not take effect.
            PageShapeError: An expected form, link or suggestion is missing
                or ambiguous; the transfer page answered 404 or lacks exactly
                one Complete transfer form (the transfer is or may be
                pending, and a later call completes it once the cause is
                fixed); a GET answered an unexpected status; or a POST
                answered a client error without new visible errors and the
                ownership read afterwards shows it did not take effect.
            VerificationError: A submission was answered without an error,
                but the ownership read afterwards shows it did not take
                effect.
            OutcomeUnknownError: A POST of the call may have taken effect,
                and what followed doesn't show whether it did: a POST got
                no answer or a 5xx; a read that decides the outcome of a
                POST failed (the ownership read after it, including the one
                that starts again after confirming access; the page its
                redirect points to; or the transfer page), including a GET
                whose retries on a rate limit were exhausted (its
                `__cause__` is then the `requests.HTTPError`) and an
                ownership read that found no app; GitHub answered a POST
                with its confirm access page, and confirming access failed
                (its `__cause__` is the `requests` error, including for a
                rate limit) or was answered with a 307 or 308 redirect; or,
                after a POST, GitHub answered with its sign-in page, access
                couldn't be confirmed (a rejected confirmation, a second
                confirm access page in the call, or one whose forms post
                back to the page asked for), or a POST after the restart was
                answered with the confirm access page again; its
                `__cause__` is then the `LoginChallengeError`. Call again:
                step 1 decides, and raises `LoginChallengeError` before any
                POST if signing in or confirming access still fails.
            LoginChallengeError: GitHub answered a request with its sign-in
                page, or access couldn't be confirmed (including a second
                confirm access page in the call, or one whose forms post
                back to the page asked for), before any POST of the call;
                the message says that no POST was sent, so calling again is
                safe. Call again after signing in or fixing the cause.
            requests.HTTPError: A GET's retries on a rate limit or server
                error were exhausted in a read that doesn't decide the
                outcome of a POST (one that does raises OutcomeUnknownError);
                or GitHub rate limited a POST, so it didn't act on it; or
                confirming access for such a read was rate limited or
                answered with a server error. Its `response` tells which.
            requests.RequestException: A GET that doesn't decide the outcome
                of a POST failed, or confirming access for it got no answer;
                or a POST was never sent.
        """
        return app_pages.AppTransfer(
            self._session,
            self._base_url,
            org_name,
            app_slug,
            enterprise_slug,
            timeout=timeout,
            confirm_access=self._access_confirmer(timeout),
            max_retries=self._max_retries,
            max_delay=self._max_delay,
        ).run()

    def create_organization(
        self,
        org_name: str,
        contact_email: str,
        org_usage: OrganizationUsage,
        business_name: Optional[str] = None,
    ) -> requests.Response:
        """Create the specified GitHub organization.

        Right now, only creates free tier organizations.
        """

        def _create_org_callback(data):
            data["organization[profile_name]"] = org_name
            data["organization[login]"] = org_name
            data["organization[billing_email]"] = contact_email
            data["terms_of_service_type"] = org_usage.value
            data["agreed_to_terms"] = "yes"
            if org_usage == OrganizationUsage.BUSINESS:
                data["organization[company_name]"] = business_name

        return _get_and_submit_form(
            session=self._session,
            url=_CREATE_ORG_URL.format(base_url=self._base_url),
            data_callback=_create_org_callback,
            form_matcher=lambda f: f.attrib.get("id") == "org-new-form",
        )

    def install_application_in_organization(
        self, app_name: str, org_id: int
    ) -> requests.Response:
        """Installs the specified app on the given organization."""
        url = _INSTALL_APP_URL.format(base_url=self._base_url, app_name=app_name, org_id=org_id)

        def _install_app_callback(data):
            data["install_target"] = "all"

        return _get_and_submit_form(
            session=self._session,
            url=url,
            data_callback=_install_app_callback,
            form_matcher=lambda form: app_name in form.attrib.get("action"),
        )

    def toggle_app_suspended(
        self, org_name: str, app_install_id: int
    ) -> requests.Response:
        """Set this applicaiton install to be suspended or not."""
        url = _APP_SUSPEND_URL.format(
            base_url=self._base_url, org_name=org_name, app_install_id=app_install_id
        )

        return _get_and_submit_form(
            session=self._session,
            url=url,
            form_matcher=lambda f: "suspended" in f.attrib.get("action"),
        )

    def download_usage_report(
        self, enterprise_name: str, report_id: int
    ) -> requests.Response:
        """Download a usage report based on an id recieved in an email"""
        url = _USAGE_REPORT_URL.format(
            base_url=self._base_url, enterprise_name=enterprise_name, report_id=report_id
        )
        return _get_url_with_session(session=self._session, url=url)

    def request_dormant_users_report(self, enterprise_name: str) -> requests.Response:
        """Requests a GitHub dormant users report.

        Github will send an email link when the report is available.
        """

        action = f"/enterprises/{enterprise_name}/settings/dormant-users/exports"
        url = _REQUEST_DORMANTUSERS_URL.format(
            base_url=self._base_url, enterprise_name=enterprise_name
        )
        return _get_and_submit_form(
            session=self._session,
            url=url,
            form_matcher=lambda form: form.attrib.get("action") == action,
        )

    def download_dormant_users_report(self, enterprise_name: str) -> requests.Response:
        """Download a usage report based on an id received in an email"""
        url = _REQUEST_DORMANTUSERS_URL.format(
            base_url=self._base_url, enterprise_name=enterprise_name
        )
        page = _get_url_with_session(session=self._session, url=url)
        try:
            page_content = page.content.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("Unable to decode page content as UTF-8.")
        link = re.search(
            re.escape(self._base_url)
            + "/enterprises/"
            + re.escape(enterprise_name)
            + r"/settings/dormant-users/exports/[0-9A-Fa-f]{8}\-[0-9A-Fa-f]{4}\-[0-9A-Fa-f]{4}\-[0-9A-Fa-f]{4}\-[0-9A-Fa-f]{12}",
            page_content,
        )
        if link is None:
            raise ValueError("Unable to find dormant users report link in content.")
        return _get_url_with_session(session=self._session, url=link.group(0))

    def approve_updated_app_permissions(
        self,
        org_name: str,
        app_install_id: str,
    ) -> requests.Response:
        """Approve a request for updated permissions for a GitHub app installation in an org"""

        return _get_and_submit_form(
            session=self._session,
            url=_UPDATE_APP_INSTALL_URL.format(
                base_url=self._base_url,
                org_name=org_name,
                app_install_id=app_install_id,
            ),
            form_matcher=lambda f: f.attrib.get("class")
            == "js-integrations-install-form",
        )

    def update_security_analysis_settings(
        self,
        org_name: str,
        code_scanning_autofix_third_party_tools: Optional[bool] = None,
        code_scanning_autofix: Optional[bool] = None,
    ):
        def _form_matcher(doc, name):
            return doc.findall(".//input[@name='%s']" % name)
        
        if code_scanning_autofix is not None:
            def _data_callback(data):
                data['code_scanning_autofix'] = 'enabled' if code_scanning_autofix else 'disabled'
            _get_and_submit_form(
                session=self._session,
                url=_UPDATE_GHAS_SETTINGS_URL.format(
                    base_url=self._base_url,
                    org_name=org_name,
                ),
                form_matcher=functools.partial(_form_matcher, name='code_scanning_autofix'),
                data_callback=_data_callback
            )
        if code_scanning_autofix_third_party_tools is not None:
            def _data_callback(data):
                data['code_scanning_autofix_third_party_tools'] = 'enabled' if code_scanning_autofix_third_party_tools else 'disabled'
            _get_and_submit_form(
                session=self._session,
                url=_UPDATE_GHAS_SETTINGS_URL.format(
                    base_url=self._base_url,
                    org_name=org_name,
                ),
                form_matcher=functools.partial(_form_matcher, name='code_scanning_autofix_third_party_tools'),
                data_callback=_data_callback
            )

if __name__ == "__main__":
    config = ConfigObj(os.path.expanduser("~/github.ini"), _inspec=True)  # type: ignore[not-callable]
    api = Api(
        username=config["username"],
        password=config["password"],
        tfa_callback=lambda: pyotp.TOTP(config["otp_seed"]).now(),
    )
