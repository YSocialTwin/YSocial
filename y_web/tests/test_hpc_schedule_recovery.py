"""Recovery of failed HPC experiments that run inside a schedule group."""

import json
import os
import tempfile
from unittest.mock import patch

import pytest
from flask import Flask
from sqlalchemy import select

from y_web.src.hpc import log_metrics

pytestmark = pytest.mark.integration


@pytest.fixture
def app():
    app = Flask(__name__)
    db_fd, db_path = tempfile.mkstemp()
    uri = f"sqlite:///{db_path}"
    app.config.update(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI=uri,
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        SQLALCHEMY_BINDS={"db_admin": uri, "db_exp": uri},
    )
    from y_web import db

    db.init_app(app)
    with app.app_context():
        db.create_all()
        log_metrics._HPC_RESTART_STATE.clear()
        yield app
    log_metrics._HPC_RESTART_STATE.clear()
    os.close(db_fd)
    os.unlink(db_path)


def _scheduled_experiment(elapsed, expected=8640, client_status=0):
    from y_web import db
    from y_web.src import models as m

    exp = m.Exps(
        exp_name="Recovery",
        exp_descr="Test",
        platform_type="microblogging",
        owner="test",
        status=1,
        running=0,
        port=5001,
        db_name="experiments_test_recovery",
        simulator_type="HPC",
        exp_status="stopped",
    )
    pop = m.Population(name="recovery_pop", descr="Test", size=10)
    group = m.ExperimentScheduleGroup(name="Group", order_index=1)
    db.session.add_all([exp, pop, group])
    db.session.commit()
    client = m.Client(
        name="c1",
        descr="Test",
        id_exp=exp.idexp,
        population_id=pop.id,
        status=client_status,
    )
    db.session.add(client)
    db.session.add(m.ExperimentScheduleStatus(is_running=1, current_group_id=group.id))
    db.session.add(
        m.ExperimentScheduleItem(
            group_id=group.id, experiment_id=exp.idexp, order_index=1
        )
    )
    db.session.commit()
    execution = m.Client_Execution(
        client_id=client.id,
        elapsed_time=elapsed,
        expected_duration_rounds=expected,
        last_active_day=1,
        last_active_hour=1,
    )
    db.session.add(execution)
    db.session.commit()
    return exp, client, execution


def _logs():
    from y_web import db
    from y_web.src.models import ExperimentScheduleLog

    return [log.message for log in db.session.scalars(select(ExperimentScheduleLog))]


@pytest.fixture
def backend(tmp_path):
    """Fake server/client start, a controllable clock, and a temporary data folder."""
    clock = {"now": 1000.0}
    with (
        patch(
            "y_web.src.simulation.execution_backend.start_server_for_experiment"
        ) as server,
        patch(
            "y_web.src.simulation.execution_backend.start_client_for_experiment"
        ) as client,
        patch("y_web.src.hpc.server.get_writable_path", return_value=str(tmp_path)),
        patch("y_web.src.hpc.server.stop_hpc_server"),
        patch("y_web.src.hpc.log_metrics.time.sleep"),
        patch(
            "y_web.src.hpc.log_metrics.time.monotonic",
            side_effect=lambda: clock["now"],
        ),
    ):
        yield {"server": server, "client": client, "clock": clock}


def test_finished_experiment_is_completed_not_restarted(app, backend):
    exp, _, _ = _scheduled_experiment(elapsed=8640)

    assert log_metrics._restart_failed_schedule_experiment(exp.idexp, "dead") is True

    assert exp.exp_status == "completed"
    assert exp.running == 0
    backend["server"].assert_not_called()


def test_failed_start_is_retried_with_delay_then_given_up(app, backend):
    exp, _, _ = _scheduled_experiment(elapsed=100)
    backend["server"].side_effect = RuntimeError("Orchestrator actor not ready")

    log_metrics._restart_failed_schedule_experiment(exp.idexp, "dead")
    assert (exp.running, exp.exp_status) == (0, "stopped")
    assert backend["server"].call_count == 1

    log_metrics._process_pending_schedule_restarts()  # not due yet
    assert backend["server"].call_count == 1

    backend["clock"]["now"] += 61
    log_metrics._process_pending_schedule_restarts()
    assert backend["server"].call_count == 2

    backend["clock"]["now"] += 121
    log_metrics._process_pending_schedule_restarts()
    assert backend["server"].call_count == 3

    assert (exp.running, exp.exp_status) == (0, "failed")
    assert log_metrics._HPC_RESTART_STATE == {}
    assert any("Marked as failed" in message for message in _logs())


def test_progress_resets_the_attempt_count(app, backend):
    from y_web import db

    exp, client, execution = _scheduled_experiment(elapsed=100)
    for step in range(5):
        execution.elapsed_time = 100 + step * 24
        client.status = 0
        exp.running, exp.exp_status = 0, "stopped"
        db.session.commit()
        assert log_metrics._restart_failed_schedule_experiment(exp.idexp) is True

    assert backend["client"].call_count == 5
    assert exp.exp_status == "active"


def test_stopping_the_schedule_drops_pending_restarts(app, backend):
    from y_web import db
    from y_web.src.models import ExperimentScheduleStatus

    exp, _, _ = _scheduled_experiment(elapsed=100)
    backend["server"].side_effect = RuntimeError("boom")
    log_metrics._restart_failed_schedule_experiment(exp.idexp)

    db.session.scalars(select(ExperimentScheduleStatus)).first().is_running = 0
    db.session.commit()
    backend["clock"]["now"] += 3600
    log_metrics._process_pending_schedule_restarts()

    assert backend["server"].call_count == 1
    assert log_metrics._HPC_RESTART_STATE == {}


def test_client_that_finished_before_dying_is_not_a_failure(app, tmp_path):
    _, client, execution = _scheduled_experiment(elapsed=8639, client_status=1)
    client_log = tmp_path / "c1_client.log"
    client_log.write_text(
        json.dumps({"summary_type": "hourly", "day": 360, "slot": 24}) + "\n"
    )

    assert log_metrics._client_reached_completion(
        client.id_exp, client.id, str(client_log), str(tmp_path / "missing.log")
    )
    assert execution.elapsed_time == 8640


def test_lines_before_the_restart_marker_are_ignored(tmp_path):
    log = tmp_path / "c1_execution.log"
    log.write_text(
        '{"message": "ActorDiedError"}\n'
        + json.dumps({"message": log_metrics._RESTART_MARKER})
        + "\n"
    )
    lines, last = log_metrics._read_execution_log_tail(str(log))
    assert (lines, last) == ([], "")

    with log.open("a") as handle:
        handle.write('{"message": "Client starting"}\n')
    lines, _ = log_metrics._read_execution_log_tail(str(log))
    assert not log_metrics._tail_contains_fatal_client_error(lines)


@pytest.mark.parametrize("dynamic", [False, True])
def test_schedule_moves_past_finished_and_failed_experiments(app, dynamic):
    from y_web import db
    from y_web.routes.admin.sub.experiments._schedule import (
        _do_check_schedule_progress,
    )
    from y_web.src import models as m

    exp, _, _ = _scheduled_experiment(elapsed=8640)
    failed = m.Exps(
        exp_name="Failed",
        exp_descr="Test",
        platform_type="microblogging",
        owner="test",
        status=1,
        running=0,
        port=5002,
        db_name="experiments_test_failed",
        simulator_type="HPC",
        exp_status="failed",
    )
    db.session.add(failed)
    db.session.commit()
    status = db.session.scalars(select(m.ExperimentScheduleStatus)).first()
    status.dynamic_filling_enabled = 1 if dynamic else 0
    db.session.add(
        m.ExperimentScheduleItem(
            group_id=status.current_group_id,
            experiment_id=failed.idexp,
            order_index=2,
        )
    )
    db.session.commit()

    result = _do_check_schedule_progress()

    assert result["is_running"] is False
    assert exp.exp_status == "completed"
    assert failed.exp_status == "failed"
    assert any("reached its duration" in message for message in _logs())
