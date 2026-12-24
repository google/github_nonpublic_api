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

"""Transfers an organization-owned GitHub App to an enterprise (internal).

Provides read helpers (`read_app_ownership`, `resolve_transfer_target`) and
the `AppTransfer` orchestrator backing `Api.transfer_app_to_enterprise`.

Callers import the exceptions from `api`, which re-exports them; this module
is not a public interface.
"""

from __future__ import annotations

import dataclasses
import enum
import re
from typing import Callable, Optional, Tuple
from urllib.parse import urljoin, urlparse

import requests
from absl import logging

from github_nonpublic_api import app_pages
from github_nonpublic_api import forms
from github_nonpublic_api.confirm_access import LoginChallengeError


class OwnershipState(enum.Enum):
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
class Ownership:
    state: OwnershipState
    # The organization's advanced page; None for ENTERPRISE.
    advanced_page: Optional[requests.Response] = None
    # The transfer page's path as rendered, for TRANSFER_PENDING only.
    transfer_path: Optional[str] = None


# The value GitHub's transfer suggestions carry for an enterprise account.
_ENTERPRISE_TRANSFER_TARGET = re.compile(r"Business/[0-9]+", re.ASCII)
# Headers that GitHub's <auto-complete> element sends for suggestions.
_SUGGESTIONS_HEADERS = {"Accept": "text/fragment+html", "X-Requested-With": "XMLHttpRequest"}


def _not_found_summary(base_url: str, path_or_url: str) -> str:
    """The `summary` of an error decided by a GET that answered 404, which
    `app_pages.get_app_page` reports as None, without the response."""
    return f"HTTP 404 for GET {urljoin(base_url.rstrip('/') + '/', path_or_url)}"


def _read_enterprise_ownership(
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
) -> Ownership:
    """Reads the enterprise's app page, after the organization's advanced
    page answered 404.

    The page is recognized by its Basic information form: exactly one form
    that a browser submits as a PUT to the app's enterprise path. The
    enterprise's other app pages (such as its advanced page, which has a
    DELETE to that path), the organization's general page (whose PUT goes to
    the organization's path) and any other page answering 200 there don't
    have it. A confirm access or sign-in page there raises in
    `app_pages.get_app_page`, and a redirect elsewhere in
    `app_pages.get_page_at`.

    Raises:
        app_pages.AppNotFoundError: The page answered 404.
        forms.PageShapeError: The page lacks exactly one such form, or was
            redirected to another page.
        confirm_access.LoginChallengeError, requests.RequestException: See
            `app_pages.get_app_page`.
    """
    enterprise_path = app_pages.enterprise_app_path(enterprise_slug, app_slug)
    page = app_pages.get_page_at(
        session,
        base_url,
        enterprise_path,
        f"the app page of app [{app_slug}]",
        timeout=timeout,
        confirm_access=confirm_access,
        max_retries=max_retries,
        max_delay=max_delay,
    )
    if page is None:
        raise app_pages.AppNotFoundError(
            f"No app [{app_slug}] under organization [{org_name}] or enterprise "
            f"[{enterprise_slug}]: both app pages answered 404 (GitHub answers the same "
            f"for an organization that doesn't exist or that the signed-in user doesn't "
            f"own)",
            summary=_not_found_summary(base_url, enterprise_path),
        )
    doc = forms.parse_page(page.text)
    settings_forms = app_pages.forms_with_action(doc, page.url, enterprise_path, "put")
    if len(settings_forms) != 1:
        raise app_pages.page_shape_error(
            f"Expected the enterprise's app page of app [{app_slug}] to have one Basic "
            f"information form (a PUT to {enterprise_path}), found {len(settings_forms)}",
            page,
        )
    return Ownership(OwnershipState.ENTERPRISE)


def read_app_ownership(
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
) -> Ownership:
    """Reads who owns the app, or that its transfer to the enterprise is
    pending.

    Raises:
        ValueError: Any of `org_name`, `app_slug`, or `enterprise_slug` is
            not a valid path segment.
        app_pages.AppNotFoundError: Both the organization's advanced page
            and the enterprise's app page answered 404.
        app_pages.InvalidAppChangeError: A transfer to another account is
            pending.
        forms.PageShapeError: The advanced page shows neither state, the
            enterprise's app page lacks its Basic information form, or
            either page was redirected to another page.
        confirm_access.LoginChallengeError, requests.RequestException: See
            `app_pages.get_app_page`.
    """
    app_pages.check_path_segment("org_name", org_name)
    app_pages.check_path_segment("app_slug", app_slug)
    app_pages.check_path_segment("enterprise_slug", enterprise_slug)
    app_path = app_pages.org_app_path(org_name, app_slug)
    page = app_pages.get_page_at(
        session,
        base_url,
        app_path + "/advanced",
        f"the app page of app [{app_slug}]",
        timeout=timeout,
        confirm_access=confirm_access,
        max_retries=max_retries,
        max_delay=max_delay,
    )
    if page is None:
        return _read_enterprise_ownership(
            session,
            base_url,
            org_name,
            app_slug,
            enterprise_slug,
            timeout=timeout,
            confirm_access=confirm_access,
            max_retries=max_retries,
            max_delay=max_delay,
        )
    doc = forms.parse_page(page.text)
    transfer_forms = app_pages.forms_with_action(doc, page.url, app_path + "/transfer", "put")
    links = app_pages.transfer_links(doc, page.url)
    if len(transfer_forms) == 1 and not links:
        return Ownership(OwnershipState.ORGANIZATION, advanced_page=page)
    if not transfer_forms and len(links) == 1:
        transfer_path_pattern = app_pages.enterprise_transfer_path_pattern(enterprise_slug)
        if transfer_path_pattern.fullmatch(links[0]):
            return Ownership(
                OwnershipState.TRANSFER_PENDING, advanced_page=page, transfer_path=links[0]
            )
        summary = forms.response_summary(page)
        raise app_pages.InvalidAppChangeError(
            f"A transfer of app [{app_slug}] to another account is pending ({links[0]}), "
            f"not to enterprise [{enterprise_slug}]; it is never cancelled here: {summary}.",
            summary=summary,
        )
    raise app_pages.page_shape_error(
        f"Expected the advanced page of app [{app_slug}] to have one transfer form or one "
        f"link to a pending transfer, found {len(transfer_forms)} transfer forms and transfer "
        f"links {links}",
        page,
    )


def resolve_transfer_target(
    session: requests.Session,
    base_url: str,
    org_name: str,
    app_slug: str,
    enterprise_slug: str,
    page: requests.Response,
    form,
    *,
    timeout: int,
    confirm_access: Callable[[requests.Response], None],
    max_retries: int = forms.MAX_RETRIES,
    max_delay: float = forms.MAX_DELAY_SECONDS,
) -> str:
    """The `transfer_to` value for the enterprise: the `Business/<id>` of
    the one suggestion for it."""
    completes = [
        element
        for element in form.iter()
        if element.tag == "auto-complete"
        and any(c.attrib.get("name") == "transfer_to" for c in element.iter("input"))
    ]
    src = (completes[0].attrib.get("src") or "").strip() if len(completes) == 1 else ""
    if not src:
        with_src = sum(1 for c in completes if (c.attrib.get("src") or "").strip())
        raise app_pages.page_shape_error(
            f"Expected one <auto-complete> with a src around transfer_to in the transfer form "
            f"of app [{app_slug}], found {len(completes)} <auto-complete> elements, "
            f"{with_src} with a src",
            page,
        )
    suggestions_url = urljoin(page.url, src)
    if not forms.same_origin(suggestions_url, page.url):
        raise app_pages.page_shape_error(
            f"The transfer suggestions of app [{app_slug}] are on another origin", page
        )
    # Only the suggestions page itself may choose the target, not a page
    # that a redirect leads to.
    answer = app_pages.get_page_at(
        session,
        base_url,
        suggestions_url,
        f"the transfer suggestions of app [{app_slug}]",
        timeout=timeout,
        confirm_access=confirm_access,
        max_retries=max_retries,
        max_delay=max_delay,
        params={"q": enterprise_slug},
        headers=_SUGGESTIONS_HEADERS,
    )
    if answer is None:
        raise forms.PageShapeError(
            f"The transfer suggestions of app [{app_slug}] answered 404 "
            f"({urlparse(suggestions_url).path})",
            summary=_not_found_summary(base_url, suggestions_url),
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
            == forms.ascii_lower(enterprise_slug)
            and len(values) == 1
            and _ENTERPRISE_TRANSFER_TARGET.fullmatch(values[0])
        ):
            targets.append(values[0])
    summary = forms.response_summary(answer)
    if not targets:
        raise app_pages.InvalidAppChangeError(
            f"GitHub doesn't offer enterprise [{enterprise_slug}] as a transfer target for "
            f"app [{app_slug}]: the enterprise doesn't exist, organization [{org_name}] "
            f"isn't part of it, or the signed-in user lacks access to it: {summary}.",
            summary=summary,
        )
    if len(targets) != 1:
        raise app_pages.page_shape_error(
            f"GitHub offers {len(targets)} enterprise transfer targets named "
            f"[{enterprise_slug}] for app [{app_slug}]",
            answer,
        )
    return targets[0]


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
        app_pages.check_path_segment("org_name", org_name)
        app_pages.check_path_segment("app_slug", app_slug)
        app_pages.check_path_segment("enterprise_slug", enterprise_slug)
        self._session = session
        self._base_url = base_url
        self._org = org_name
        self._slug = app_slug
        self._enterprise = enterprise_slug
        self._timeout = timeout
        self._confirm_access = confirm_access
        self._max_retries = max_retries
        self._max_delay = max_delay
        self._app_path = app_pages.org_app_path(org_name, app_slug)
        self._transfer_path_pattern = app_pages.enterprise_transfer_path_pattern(enterprise_slug)
        # Whether this call sent a POST, across a restart after confirming
        # access. From then on, its outcome may depend on that POST.
        self.sent_post = False

    def run(self) -> bool:
        """Runs the call. A `LoginChallengeError` raised before any POST
        says that calling again is safe; one raised after a POST becomes
        `forms.OutcomeUnknownError`, chained to it (the steps that read
        after a POST already raise it, with their context; this covers the
        restart bound and any other)."""
        try:
            return self._run()
        except LoginChallengeError as e:
            if self.sent_post:
                raise forms.OutcomeUnknownError(
                    f"A POST of this call may have taken effect, so whether the transfer of app "
                    f"[{self._slug}] happened is unknown; call again, after signing in if needed: "
                    f"{e}",
                    summary=e.summary,
                    errors=e.errors,
                ) from e
            raise LoginChallengeError(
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
        restart: Optional[app_pages.RestartFromStateRead] = None
        for _ in range(2):
            try:
                return self._attempt(restart)
            except app_pages.RestartFromStateRead as e:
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
        raise LoginChallengeError(
            f"{problem}: {restart.summary}",
            summary=restart.summary,
        )

    def _get_page_at(self, path_or_url: str, what: str, **kwargs) -> Optional[requests.Response]:
        return app_pages.get_page_at(
            self._session,
            self._base_url,
            path_or_url,
            what,
            timeout=self._timeout,
            confirm_access=self._confirm_access,
            max_retries=self._max_retries,
            max_delay=self._max_delay,
            **kwargs,
        )

    def _read_ownership(self) -> Ownership:
        return read_app_ownership(
            self._session,
            self._base_url,
            self._org,
            self._slug,
            self._enterprise,
            timeout=self._timeout,
            confirm_access=self._confirm_access,
            max_retries=self._max_retries,
            max_delay=self._max_delay,
        )

    def _verify(self, accept_pending: bool, found: Optional[list] = None) -> app_pages.Verify:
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
            targets = {OwnershipState.ENTERPRISE}
            if accept_pending:
                targets.add(OwnershipState.TRANSFER_PENDING)
            return ownership.state in targets, f"ownership {ownership.state.value}"

        return verify

    def _attempt(self, restart: Optional[app_pages.RestartFromStateRead] = None) -> bool:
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
            ownership = app_pages.read_after_post(self._read_ownership, what, restart.summary)
        if ownership.state is OwnershipState.ENTERPRISE:
            return self.sent_post
        if ownership.state is OwnershipState.TRANSFER_PENDING:
            assert ownership.transfer_path is not None
            return self._complete(ownership.transfer_path, linked=True)

        page = ownership.advanced_page
        assert page is not None
        doc = forms.parse_page(page.text)
        summary = forms.response_summary(page)
        if not app_pages.forms_with_action(doc, page.url, self._app_path + "/public", "put"):
            raise app_pages.InvalidAppChangeError(
                f"App [{self._slug}] is public (its advanced page offers no \"Make public\" form); "
                f"only private apps can be transferred to an enterprise: {summary}.",
                summary=summary,
            )
        transfer_forms = app_pages.forms_with_action(
            doc, page.url, self._app_path + "/transfer", "put"
        )
        assert len(transfer_forms) == 1
        form = transfer_forms[0]
        baseline_errors = forms.page_errors(page.text)
        try:
            target = resolve_transfer_target(
                self._session,
                self._base_url,
                self._org,
                self._slug,
                self._enterprise,
                page,
                form,
                timeout=self._timeout,
                confirm_access=self._confirm_access,
                max_retries=self._max_retries,
                max_delay=self._max_delay,
            )
        except LoginChallengeError as e:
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
        app_pages.check_post_answer(response, submit_url, self._confirm_access)

        extra_errors = None
        location = (response.headers.get("Location") or "").strip()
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
        app_pages.classify_post_answer(
            response,
            baseline_errors,
            self._verify(accept_pending=True, found=found),
            what,
            extra_errors,
        )
        # The target state holds, so the verification read found it.
        verified = found[-1]
        if verified.state is OwnershipState.TRANSFER_PENDING:
            assert verified.transfer_path is not None
            return self._complete(verified.transfer_path, linked=True)
        return True

    def _outcome_unknown_after_post(
        self, error: LoginChallengeError, step: str
    ) -> forms.OutcomeUnknownError:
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
        must be at `url` itself (see `app_pages.get_page_at`): a page that a
        further redirect leads to, such as one on another host, doesn't supply
        them, and the read then fails as an unknown outcome."""
        page = app_pages.read_after_post(
            lambda: self._get_page_at(url, "the page the transfer redirected to"),
            what,
            forms.response_summary(response),
        )
        return forms.flash_errors(page.text) if page is not None else []

    def _complete(self, transfer_path: str, linked: bool) -> bool:
        """Opens the transfer page and submits Complete transfer.

        `linked` tells whether the organization's advanced page linked the
        transfer page, so that the transfer is known to be pending; if not,
        the path is the Location of GitHub's answer to the transfer POST.
        Either way the path names the enterprise, but the page isn't checked
        to name the app: it is the page GitHub itself pointed this call to,
        and the ownership read after the accept POST decides the outcome.
        """
        pending = "it stays pending" if linked else "the transfer may be pending; call again"
        try:
            # The accept form, and so the accept POST's URL, comes only from
            # the transfer page itself, not from a page a redirect leads to.
            page = self._get_page_at(
                transfer_path, f"the transfer page of app [{self._slug}]"
            )
        except LoginChallengeError as e:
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
        accept_forms = app_pages.forms_with_action(doc, page.url, transfer_path + "/accept", "put")
        if len(accept_forms) != 1:
            raise app_pages.page_shape_error(
                f"Expected one Complete transfer form on the transfer page {transfer_path} of app "
                f"[{self._slug}], found {len(accept_forms)}; {pending}",
                page,
            )
        form = accept_forms[0]
        data = forms.browser_form_data(doc, form)
        submit_url = forms.action_url(form, page.url)
        logging.info("Completing the transfer of app %s at %s", self._slug, submit_url)
        self.sent_post = True
        app_pages.submit_and_verify(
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
