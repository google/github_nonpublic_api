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

"""Reads ownership and transfer targets for GitHub App enterprise transfer (internal).

Provides read helpers (`read_app_ownership`, `resolve_transfer_target`) for
transferring an organization-owned GitHub App to an enterprise.

Callers import the exceptions from `api`, which re-exports them; this module
is not a public interface.
"""

from __future__ import annotations

import dataclasses
import enum
import re
from typing import Callable, Optional
from urllib.parse import urljoin, urlparse

import requests

from github_nonpublic_api import app_pages
from github_nonpublic_api import forms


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
