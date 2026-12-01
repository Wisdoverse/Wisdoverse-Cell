"""GitLab API client for MR note operations.

Used by QA Agent to post/update acceptance reports on merge requests.
Supports marker-based upsert to avoid duplicate comments.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx

from shared.config import settings
from shared.utils.logger import get_logger

logger = get_logger("integrations.gitlab")


class GitLabClient:
    """Async GitLab API client for MR note management."""

    def __init__(
        self,
        api_url: str | None = None,
        project_id: str | None = None,
        token: str | None = None,
        comment_marker: str | None = None,
    ):
        self._api_url = (api_url or settings.gitlab_api_url).rstrip("/")
        self._project_id = project_id or settings.gitlab_project_id
        self._token = token or settings.gitlab_qa_token.get_secret_value()
        self._marker = comment_marker or settings.gitlab_comment_marker

    @property
    def configured(self) -> bool:
        return bool(self._api_url and self._project_id and self._token)

    @asynccontextmanager
    async def source_session(self, project_id: int) -> AsyncIterator[GitLabSourceSession]:
        """Read source from the configured numeric project through one connection."""
        if not self.configured or self._project_id != str(project_id) or project_id <= 0:
            raise GitLabSourceReadError("The GitLab project is outside the configured QA scope.")
        try:
            url = httpx.URL(self._api_url)
        except httpx.InvalidURL as exc:
            raise GitLabSourceReadError("The configured GitLab API URL is invalid.") from exc
        if (url.scheme not in ("https", "http") or not url.host or url.userinfo
                or url.query or url.fragment):
            raise GitLabSourceReadError("The configured GitLab API URL is invalid.")
        async with httpx.AsyncClient(
            timeout=10,
            follow_redirects=False,
            trust_env=False,
            headers={"PRIVATE-TOKEN": self._token, "Accept-Encoding": "identity"},
        ) as client:
            yield GitLabSourceSession(client, f"{url}/projects/{project_id}")

    async def upsert_mr_note(
        self,
        mr_iid: int,
        body: str,
        *,
        project_id: str | None = None,
    ) -> bool:
        """Create or update a QA report note on an MR.

        Uses the comment marker to find and update existing notes,
        preventing duplicate comments on repeated runs.
        """
        if not self.configured:
            logger.warning(
                "gitlab_not_configured",
                has_url=bool(self._api_url),
                has_project=bool(self._project_id),
                has_token=bool(self._token),
            )
            return False

        pid = project_id or self._project_id
        marked_body = f"{self._marker}\n{body}"
        base = f"{self._api_url}/projects/{pid}/merge_requests/{mr_iid}"
        headers = {"PRIVATE-TOKEN": self._token}

        try:
            async with httpx.AsyncClient(timeout=15) as client:
                # Find existing QA note
                existing_id = await self._find_marker_note(
                    client, base, headers,
                )

                if existing_id:
                    resp = await client.put(
                        f"{base}/notes/{existing_id}",
                        headers=headers,
                        json={"body": marked_body},
                    )
                    resp.raise_for_status()
                    logger.info(
                        "gitlab_note_updated",
                        mr_iid=mr_iid,
                        note_id=existing_id,
                    )
                else:
                    resp = await client.post(
                        f"{base}/notes",
                        headers=headers,
                        json={"body": marked_body},
                    )
                    resp.raise_for_status()
                    logger.info("gitlab_note_created", mr_iid=mr_iid)

                return True

        except Exception as e:
            logger.error(
                "gitlab_note_failed",
                mr_iid=mr_iid,
                error=str(e),
                error_type=type(e).__name__,
            )
            return False

    async def _find_marker_note(
        self,
        client: httpx.AsyncClient,
        base_url: str,
        headers: dict,
    ) -> int | None:
        """Find existing note with QA marker."""
        try:
            resp = await client.get(
                f"{base_url}/notes",
                headers=headers,
                params={"per_page": 50, "sort": "desc"},
            )
            resp.raise_for_status()
            for note in resp.json():
                if self._marker in note.get("body", ""):
                    return note["id"]
        except Exception as e:
            logger.warning("gitlab_find_note_failed", error=str(e))
        return None


class GitLabSourceReadError(ValueError):
    """A bounded GitLab source read could not finish."""


class GitLabSourceUnavailableError(GitLabSourceReadError):
    """A temporary provider failure interrupted source retrieval."""


class GitLabSourceSession:
    """Read fixed GitLab endpoints for one configured project."""

    def __init__(self, client: httpx.AsyncClient, base_url: str):
        self._client = client
        self._base_url = base_url

    async def merge_request(self, mr_iid: int) -> dict:
        if type(mr_iid) is not int or mr_iid <= 0:
            raise GitLabSourceReadError("The merge request identifier is invalid.")
        body, _ = await self._read(f"merge_requests/{mr_iid}", limit=2 * 1024 * 1024)
        value = json.loads(body)
        if not isinstance(value, dict):
            raise GitLabSourceReadError("The merge request response is invalid.")
        return value

    async def tree(self, sha: str) -> AsyncIterator[dict]:
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise GitLabSourceReadError("A full commit SHA is required.")
        per_page = 100
        for page in range(1, 81):
            body, headers = await self._read(
                "repository/tree",
                params={"ref": sha, "recursive": "true", "per_page": per_page, "page": page},
                limit=256 * 1024,
            )
            entries = json.loads(body)
            if not isinstance(entries, list) or len(entries) > per_page:
                raise GitLabSourceReadError("The repository tree response is invalid.")
            for entry in entries:
                if not isinstance(entry, dict):
                    raise GitLabSourceReadError("The repository tree entry is invalid.")
                yield entry
            next_page = headers.get("x-next-page")
            has_next_link = 'rel="next"' in headers.get("link", "")
            if next_page and next_page != str(page + 1):
                raise GitLabSourceReadError("Repository tree pagination is inconsistent.")
            if not next_page and not has_next_link and (next_page == "" or len(entries) < per_page):
                return
        raise GitLabSourceReadError("The repository tree exceeds the QA limit.")

    async def blob(self, sha: str) -> bytes:
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise GitLabSourceReadError("A full blob SHA is required.")
        body, _ = await self._read(f"repository/blobs/{sha}/raw", limit=512 * 1024)
        return body

    async def _read(
        self, path: str, *, limit: int, params: dict | None = None
    ) -> tuple[bytes, httpx.Headers]:
        try:
            async with self._client.stream("GET", f"{self._base_url}/{path}", params=params) as response:
                response.raise_for_status()
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise GitLabSourceReadError("GitLab returned an unsupported content encoding.")
                content = bytearray()
                async for chunk in response.aiter_raw():
                    if len(content) + len(chunk) > limit:
                        raise GitLabSourceReadError("A GitLab source response exceeded the QA limit.")
                    content.extend(chunk)
                return bytes(content), response.headers
        except httpx.TransportError as exc:
            raise GitLabSourceUnavailableError(
                "GitLab source retrieval is temporarily unavailable."
            ) from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status in (408, 429) or 500 <= status < 600:
                raise GitLabSourceUnavailableError(
                    "GitLab source retrieval is temporarily unavailable."
                ) from exc
            raise GitLabSourceReadError("A GitLab source request failed.") from exc
