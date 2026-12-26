"""An error left by a previous run of an HPC client must not fail the client that replaces it."""

import json
from unittest.mock import patch

FATAL = json.dumps({"level": "ERROR", "message": "Client error: ActorDiedError: died"})


def test_marked_log_hides_the_errors_of_the_previous_run(tmp_path):
    from y_web.src.hpc import log_metrics

    log = tmp_path / "logs" / "cd_execution.log"
    log.parent.mkdir()
    log.write_text(FATAL)  # no newline: the process was cut while writing

    def fatal():
        lines, _ = log_metrics._read_execution_log_tail(str(log))
        return log_metrics._tail_contains_fatal_client_error(lines)

    assert fatal()
    assert log_metrics.mark_client_log_restarted(None, str(tmp_path), "cd")
    assert not fatal()
    with log.open("a") as handle:
        handle.write(FATAL + "\n")
    assert fatal()  # an error of the new run is still seen
    assert log.read_text().count("ActorDiedError") == 2  # the history is kept


def test_marking_a_client_that_never_ran_creates_nothing(tmp_path):
    from y_web.src.hpc import log_metrics

    with patch.object(
        log_metrics, "resolve_hpc_client_execution_log_path", return_value=None
    ):
        assert not log_metrics.mark_client_log_restarted(None, str(tmp_path), "cd")
    assert not (tmp_path / "logs").exists()
