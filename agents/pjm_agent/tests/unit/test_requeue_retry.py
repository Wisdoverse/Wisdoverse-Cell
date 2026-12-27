import sys
from unittest.mock import AsyncMock

import pytest

from agents.pjm_agent.app import requeue_retry as cli

CONFIRMED = ["requeue-retry", "--wp-id", "42", "--expected-event-id", "evt-1", "--confirm-drained"]


@pytest.mark.parametrize("args", [
    [],
    ["--wp-id", "1", "--expected-event-id", "evt"],
    ["--wp-id", "1", "--expected-event-id", "evt", "--confirm"],
    ["--wp-id", "1", "--confirm-drained"],
    ["--wp-id", "0", "--expected-event-id", "evt", "--confirm-drained"],
    ["--wp-id", "2147483648", "--expected-event-id", "evt", "--confirm-drained"],
    ["--wp-id", "1", "--expected-event-id", "x" * 33, "--confirm-drained"],
    ["--wp-id", "bad", "--expected-event-id", "evt", "--confirm-drained"],
    ["--wp-id", "1", "--expected-event-id", " ", "--confirm-drained"],
])
def test_invalid_arguments_exit_two_without_requeue(args, monkeypatch):
    requeue = AsyncMock()
    monkeypatch.setattr(cli, "_requeue", requeue)
    monkeypatch.setattr(sys, "argv", ["requeue-retry", *args])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2
    requeue.assert_not_awaited()


def test_confirmed_success_prints_only_fresh_id(monkeypatch, capsys):
    requeue = AsyncMock(return_value="fresh-2")
    monkeypatch.setattr(cli, "_requeue", requeue)
    monkeypatch.setattr(sys, "argv", CONFIRMED)
    assert cli.main() == 0
    requeue.assert_awaited_once_with(42, "evt-1")
    assert capsys.readouterr().out == "fresh-2\n"


@pytest.mark.parametrize("failure", [None, RuntimeError("synthetic-marker")])
def test_refusal_and_error_are_nonzero_and_do_not_leak(monkeypatch, capsys, failure):
    requeue = AsyncMock(return_value=None, side_effect=failure)
    monkeypatch.setattr(cli, "_requeue", requeue)
    monkeypatch.setattr(sys, "argv", CONFIRMED)
    assert cli.main() != 0
    requeue.assert_awaited_once_with(42, "evt-1")
    output = capsys.readouterr()
    assert not output.out
    assert output.err and "synthetic-marker" not in output.err
