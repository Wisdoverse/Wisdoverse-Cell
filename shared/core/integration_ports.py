"""Port interfaces for external platform integrations.

Application and domain services depend on these protocols. Concrete adapters
live under ``shared.integrations`` and are wired at service entry points.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from shared.core.channels import ChannelCard, ChannelMessage
from shared.core.openproject_records import OpenProjectWorkPackage


@runtime_checkable
class OpenProjectWorkPackagePort(Protocol):
    """OpenProject work-package operations used by agents and capabilities.

    Returns / accepts `OpenProjectWorkPackage` TypedDict records so
    mypy can catch field-name typos at the port boundary (DDD-013 /
    DDD-022 closure). The records are dicts at runtime — existing
    `.get(field, default)` / `wp[field]` call sites keep working.
    """

    async def get_work_packages(
        self,
        project_id: int | None = None,
        filters: str | None = None,
        page_size: int = 100,
    ) -> list[OpenProjectWorkPackage]:
        """Return one page of visible work packages."""

    async def get_work_package(self, wp_id: int) -> OpenProjectWorkPackage:
        """Return one work package by OpenProject ID."""

    async def update_work_package(
        self,
        wp_id: int,
        data: dict[str, Any],
    ) -> OpenProjectWorkPackage:
        """Update one work package and return the updated representation."""

    async def create_work_package(
        self,
        project_id: int,
        data: dict[str, Any],
    ) -> OpenProjectWorkPackage:
        """Create a work package inside an OpenProject project."""

    async def create_work_package_once(
        self,
        project_id: int,
        data: dict[str, Any],
    ) -> OpenProjectWorkPackage:
        """Create a work package with a single request, including on uncertain results."""

    async def close(self) -> None:
        """Release adapter resources."""


@runtime_checkable
class OpenProjectWorkPackageCollectionPort(Protocol):
    """Read complete OpenProject work-package collections."""

    async def get_all_work_packages(
        self,
        *,
        project_id: int | None = None,
        filters: str | None = None,
    ) -> list[OpenProjectWorkPackage]:
        """Return all visible matches after validation or raise on an incomplete read."""


class BitableCreateRejected(RuntimeError):
    """The provider rejected the record before writing it."""


@runtime_checkable
class BitableTablePort(Protocol):
    """Feishu Bitable table operations used through a platform adapter."""

    async def list_records(
        self,
        app_token: str | None = None,
        table_id: str | None = None,
        page_size: int = 100,
        page_token: str | None = None,
        filter_expr: str | None = None,
    ) -> dict[str, Any]:
        """Return one page of records."""

    async def list_all_records(
        self,
        app_token: str | None = None,
        table_id: str | None = None,
        filter_expr: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return all records by following pagination."""

    async def create_record(
        self,
        fields: dict[str, Any],
        app_token: str | None = None,
        table_id: str | None = None,
    ) -> str:
        """Create a record and return its external record ID."""

    async def update_record(
        self,
        record_id: str,
        fields: dict[str, Any],
        app_token: str | None = None,
        table_id: str | None = None,
    ) -> bool:
        """Update a record by external record ID."""

    async def list_fields(
        self,
        app_token: str | None = None,
        table_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return table field metadata."""

    async def create_field(
        self,
        field_name: str,
        field_type: int = 1,
        app_token: str | None = None,
        table_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a table field and return adapter-specific metadata."""


class BitableProjectionPort(BitableTablePort, Protocol):
    """Bitable operations with a durable identity for the configured target."""

    @property
    def projection_target(self) -> str:
        """Return the opaque identity of the target used by default calls."""


@runtime_checkable
class FeishuMessengerPort(Protocol):
    """Messaging operations used by services that notify Feishu."""

    async def send_message(
        self,
        receive_id: str,
        receive_id_type: str,
        msg_type: str,
        content: str,
    ) -> dict[str, Any] | None:
        """Send a message to Feishu."""

    async def send_card(
        self,
        receive_id: str,
        receive_id_type: str,
        card: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Send an interactive card to Feishu."""


@runtime_checkable
class WecomMessengerPort(Protocol):
    """Messaging operations used by services that notify WeCom.

    Mirrors the named-port pattern established by ``FeishuMessengerPort``.
    Adapter implementations live under ``shared.integrations.wecom``; the
    `WecomChannelAdapter` satisfies this Protocol structurally and can be
    consumed via the port instead of the concrete class. Per
    ``ddd-compliance-audit.md`` row DDD-022.
    """

    async def send_message(self, user_id: str, content: ChannelMessage) -> str:
        """Send a typed message to a WeCom user. Returns the message id."""

    async def send_card(self, user_id: str, card: ChannelCard) -> str:
        """Send an interactive card to a WeCom user. Returns the message id."""

    async def update_card(self, message_id: str, card: ChannelCard) -> bool:
        """Update a previously sent card. Returns True on success."""


@runtime_checkable
class FeishuContactLookupPort(Protocol):
    """Feishu contact lookup operations used by user-facing gateways."""

    async def lookup_user_ids(
        self,
        *,
        emails: list[str] | None = None,
        mobiles: list[str] | None = None,
    ) -> list[dict[str, str]]:
        """Resolve emails or mobile numbers into Feishu open IDs."""


@runtime_checkable
class FeishuWebhookPort(Protocol):
    """Feishu webhook operations used by notification fan-out services."""

    async def send_interactive_card(
        self,
        *,
        webhook_url: str,
        card: dict[str, Any],
    ) -> bool:
        """Send an interactive card through a Feishu webhook URL."""


@runtime_checkable
class OpenClawIntegrationPort(Protocol):
    """Messaging operations used by services that notify OpenClaw.

    Adapter implementations live under ``shared.integrations.openclaw``;
    the `OpenClawChannelAdapter` satisfies this Protocol structurally and
    can be consumed via the port instead of the concrete class. Per
    ``ddd-compliance-audit.md`` row DDD-013 / DDD-022, the typed Protocol
    replaces the previous "raw dict params" pattern at the boundary
    between core and OpenClaw.
    """

    async def send_message(self, user_id: str, content: ChannelMessage) -> str:
        """Send a typed message to an OpenClaw user. Returns the message id."""

    async def send_card(self, user_id: str, card: ChannelCard) -> str:
        """Send an interactive card to an OpenClaw user. Returns the message id."""


@runtime_checkable
class GitLabMergeRequestNotePort(Protocol):
    """GitLab merge-request note operations used by QA reporting."""

    async def upsert_mr_note(
        self,
        mr_iid: int,
        body: str,
        *,
        project_id: str | None = None,
    ) -> bool:
        """Create or update an MR note and return whether it succeeded."""


class GitLabMergeRequestUnavailable(Exception):
    """A temporary GitLab failure prevented reading the merge request."""


@runtime_checkable
class GitLabMergeRequestPort(Protocol):
    """GitLab merge-request operations used by development workflows."""

    async def get_merge_request(self, mr_iid: int) -> dict[str, Any]:
        """Read one MR or raise GitLabMergeRequestUnavailable for a temporary failure."""

    async def check_existing_mr(self, source_branch: str) -> dict[str, Any] | None:
        """Return an open MR for the source branch, if one exists."""

    async def create_mr(
        self,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str,
    ) -> dict[str, Any]:
        """Create a merge request and return its external representation."""
