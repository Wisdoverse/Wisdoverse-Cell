"""Verify a single-project GitLab MR and read its immutable source."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import AsyncIterator
from pathlib import PurePosixPath

from shared.integrations.gitlab import GitLabClient, GitLabSourceUnavailableError

from ..core.source_ports import (
    SourceUnavailableError,
    SourceVerificationError,
    VerifiedDeliverySource,
)
from ..models.schemas import QARunRequest

_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_SAFE_PYTHON_PATH = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.py")
_REGULAR_MODES = {"100644", "100755"}
_TREE_TYPES = {
    "040000": "tree",
    "100644": "blob",
    "100755": "blob",
    "120000": "blob",
    "160000": "commit",
}


async def _tree_entries(raw_entries: AsyncIterator[dict]) -> dict[str, tuple[str, str]]:
    entries = {}
    async for row in raw_entries:
        path, mode, oid = row.get("path"), row.get("mode"), row.get("id")
        if (
            not isinstance(path, str)
            or not path
            or len(path) > 512
            or not path.isprintable()
            or path.startswith("/")
            or "\\" in path
            or any(part in ("", ".", "..") for part in path.split("/"))
            or path in entries
            or not isinstance(mode, str)
            or _TREE_TYPES.get(mode) is None
            or _TREE_TYPES[mode] != row.get("type")
            or not isinstance(oid, str)
            or not _FULL_SHA.fullmatch(oid)
        ):
            raise SourceVerificationError("GitLab returned an invalid repository tree.")
        entries[path] = (mode, oid)
    if not entries or any(
        entries.get(parent.as_posix(), ("", ""))[0] != "040000"
        for path in entries
        for parent in [PurePosixPath(path).parent]
        if parent != PurePosixPath(".")
    ):
        raise SourceVerificationError("GitLab returned an incomplete repository tree.")
    return entries


def _revision(mr: dict, request: QARunRequest) -> tuple[str, str]:
    if (
        any(
            type(mr.get(key)) is not int or mr[key] != request.gitlab_project_id
            for key in ("project_id", "source_project_id", "target_project_id")
        )
        or type(mr.get("iid")) is not int
        or mr["iid"] != request.mr_iid
        or mr.get("state") != "opened"
        or (request.branch is not None and request.branch != mr.get("source_branch"))
    ):
        raise SourceVerificationError(
            "GitLab could not verify an open merge request in the QA project."
        )

    refs = mr.get("diff_refs")
    if refs is not None and not isinstance(refs, dict):
        raise SourceVerificationError("GitLab returned invalid merge request revisions.")
    refs = refs or {}
    base = refs.get("base_sha")
    diff_head = refs.get("head_sha")
    heads = [sha for sha in (mr.get("sha"), diff_head) if sha not in (None, "")]
    if (
        any(not isinstance(sha, str) or not _FULL_SHA.fullmatch(sha) for sha in heads)
        or (base not in (None, "") and (not isinstance(base, str) or not _FULL_SHA.fullmatch(base)))
    ):
        raise SourceVerificationError("GitLab returned invalid merge request revisions.")
    if heads and (
        len(set(heads)) != 1
        or (request.commit_sha is not None and request.commit_sha != heads[0])
    ):
        raise SourceVerificationError("The requested delivery does not match the GitLab revision.")
    if not base or not diff_head:
        raise SourceUnavailableError("GitLab has not published the merge request revisions yet.")
    return base, diff_head


class GitLabDeliverySource:
    """Adapt the configured GitLab reader to the QA delivery source port."""

    def __init__(self, client: GitLabClient):
        self._client = client

    async def read(self, request: QARunRequest, target: str) -> VerifiedDeliverySource:
        if (
            request.gitlab_project_id is None
            or request.mr_iid is None
            or request.diff_ref is not None
        ):
            raise SourceVerificationError(
                "Delivery acceptance requires a GitLab project and merge request."
            )
        try:
            async with (
                asyncio.timeout(90),
                self._client.source_session(request.gitlab_project_id) as gitlab,
            ):
                base_sha, head_sha = _revision(await gitlab.merge_request(request.mr_iid), request)
                base = await _tree_entries(gitlab.tree(base_sha))
                head = await _tree_entries(gitlab.tree(head_sha))
                base_files = {path: entry for path, entry in base.items() if entry[0] != "040000"}
                head_files = {path: entry for path, entry in head.items() if entry[0] != "040000"}
                changed = sorted(
                    path
                    for path in base_files.keys() | head_files.keys()
                    if base_files.get(path) != head_files.get(path)
                )
                selected = {
                    path: oid
                    for path, (mode, oid) in sorted(head.items())
                    if path.startswith(f"{target}/")
                    and _SAFE_PYTHON_PATH.fullmatch(path)
                    and mode in _REGULAR_MODES
                }
                if (
                    not changed
                    or any(path not in selected for path in changed)
                    or any(
                        path.startswith(f"{target}/")
                        and path.endswith(".py")
                        and path not in selected
                        for path in head
                    )
                    or len(selected) > 256
                    or (request.files_changed and sorted(request.files_changed) != changed)
                ):
                    raise SourceVerificationError(
                        "The merge request contains an unsupported or incomplete QA scope."
                    )

                files = {}
                total = 0
                for path, oid in selected.items():
                    data = await gitlab.blob(oid)
                    object_id = hashlib.sha1(f"blob {len(data)}\0".encode(), usedforsecurity=False)
                    object_id.update(data)
                    total += len(data)
                    if object_id.hexdigest() != oid or total > 8 * 1024 * 1024:
                        raise SourceVerificationError(
                            "GitLab blob content could not be verified within the QA limit."
                        )
                    if b"\0" in data or data.startswith(
                        b"version https://git-lfs.github.com/spec/v1"
                    ):
                        raise SourceVerificationError(
                            "The merge request contains an unsupported Python source blob."
                        )
                    files[path] = data
                if _revision(await gitlab.merge_request(request.mr_iid), request) != (
                    base_sha,
                    head_sha,
                ):
                    raise SourceVerificationError(
                        "The merge request changed during source verification."
                    )
        except SourceVerificationError:
            raise
        except (GitLabSourceUnavailableError, TimeoutError) as exc:
            raise SourceUnavailableError(
                "GitLab source retrieval is temporarily unavailable."
            ) from exc
        except ValueError as exc:
            raise SourceVerificationError("GitLab source verification could not finish.") from exc

        return VerifiedDeliverySource(
            project_id=request.gitlab_project_id,
            mr_iid=request.mr_iid,
            head_sha=head_sha,
            base_sha=base_sha,
            target=target,
            files=files,
            blob_ids=selected,
            inventory=tuple(
                f"{path}/" if mode == "040000" else path
                for path, (mode, _) in head.items()
                if mode in _REGULAR_MODES or mode == "040000"
            ),
            changed_paths=tuple(changed),
        )
