"""Stage a new delivery after PJM exhausts a reserved retry."""

import argparse
import asyncio
import os
import sys
from contextlib import redirect_stderr, redirect_stdout
from typing import NoReturn

from shared.core.identifiers import WorkPackageId, is_valid_work_package_id


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        super().error("Invalid arguments. Use --help for usage.")


async def _requeue(wp_id: WorkPackageId, expected_event_id: str) -> str | None:
    from shared.config import settings
    from shared.infra.input_validator import InputValidator

    from ..core.decomposition_recovery_workflow import requeue_reserved_retry
    from ..core.op_writer import openproject_write_target
    from ..db.database import db_manager
    from ..db.decomposition_store import SqlAlchemyPJMDecompositionStore

    try:
        return await requeue_reserved_retry(
            SqlAlchemyPJMDecompositionStore(db_manager),
            wp_id=wp_id,
            expected_event_id=expected_event_id,
            company_id=settings.control_plane_company_id,
            write_target=openproject_write_target(
                settings.openproject_url,
                settings.openproject_user_story_type_id,
                settings.openproject_task_type_id,
            ),
            requires_approval=settings.control_plane_enabled or settings.control_plane_approval_enforced,
            validate_retry_payload=InputValidator(
                max_payload_bytes=settings.max_payload_size_bytes,
            ).validate,
        )
    finally:
        await db_manager.close()


def main() -> int:
    parser = _ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--wp-id", required=True, type=int, help="Work package ID.")
    parser.add_argument("--expected-event-id", required=True, help="Original retry event ID.")
    parser.add_argument(
        "--confirm-drained",
        required=True,
        action="store_true",
        help="Confirm that publishers and workers are drained and uncertain approvals are reconciled.",
    )
    args = parser.parse_args()
    if not is_valid_work_package_id(args.wp_id):
        parser.exit(2, "Invalid work package ID.\n")
    if not args.expected_event_id.strip() or len(args.expected_event_id) > 32:
        parser.exit(2, "The original retry event ID must be nonblank and at most 32 characters.\n")

    try:
        # Runtime logs can include database diagnostics.
        with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
            event_id = asyncio.run(_requeue(WorkPackageId(args.wp_id), args.expected_event_id))
    except (Exception, KeyboardInterrupt):
        print("Retry requeue outcome is uncertain. Check the stored reservation.", file=sys.stderr)
        return 1
    if event_id is None:
        print("Retry requeue refused.", file=sys.stderr)
        return 1
    print(event_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
