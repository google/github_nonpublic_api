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

"""Detects GitHub's sign-in and confirm access (sudo) pages (internal).

Callers import `LoginChallengeError` from `api`, which re-exports it; this
module is not a public interface.
"""

from __future__ import annotations

import enum
from urllib.parse import urljoin, urlparse

import requests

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
