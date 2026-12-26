"""
Tests for HPC client execution log monitoring functionality.

This module tests:
- Checking execution logs for shutdown complete message
- Marking clients as completed
- Terminating HPC experiments when all clients complete
"""

import json
import os
import tempfile
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
from sqlalchemy import select

pytestmark = pytest.mark.integration


@pytest.fixture
def app():
    """Create a test Flask app with database."""
    app = Flask(__name__)

    # Create temporary database
    db_fd, db_path = tempfile.mkstemp()

    app.config.update(
        {
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
            "SQLALCHEMY_TRACK_MODIFICATIONS": False,
            "SQLALCHEMY_BINDS": {
                "db_admin": f"sqlite:///{db_path}",
                "db_exp": f"sqlite:///{db_path}",
            },
        }
    )

    from y_web import db as database

    database.init_app(app)

    with app.app_context():
        # Create all tables
        database.create_all()

    yield app

    # Cleanup
    os.close(db_fd)
    os.unlink(db_path)


@pytest.fixture
def db(app):
    """Get database instance."""
    from y_web import db as database

    return database


class TestHPCExecutionLogMonitoring:
    """Test HPC execution log monitoring functionality."""

    def test_check_shutdown_message_found(self, app, db):
        """Test detecting a natural completion marker in a shutdown log."""
        from y_web.src.hpc.log_metrics import check_hpc_client_execution_completion

        # Create a temporary log file with shutdown message
        with tempfile.NamedTemporaryFile(
            mode="w", suffix="_execution.log", delete=False
        ) as f:
            log_path = f.name
            # Write some log entries
            f.write(
                '{"timestamp": "2026-02-04T14:44:01.000000", "level": "INFO", "message": "Client starting"}\n'
            )
            f.write(
                '{"timestamp": "2026-02-04T14:44:02.000000", "level": "INFO", "message": "Processing round 1"}\n'
            )
            f.write(
                '{"timestamp": "2026-02-04T14:44:03.000000", "level": "INFO", "message": "Client natural completion reached"}\n'
            )
            f.write(
                '{"timestamp": "2026-02-04T14:44:03.082126", "level": "INFO", "message": "Client shutdown complete", "module": "run_client", "function": "<module>", "line": 526}\n'
            )

        try:
            with app.app_context():
                result = check_hpc_client_execution_completion(1, 1, log_path)
                assert result is True
        finally:
            os.unlink(log_path)

    def test_check_shutdown_message_without_completion_marker_is_not_found(
        self, app, db
    ):
        """Manual shutdown without the natural completion marker must not count as completion."""
        from y_web.src.hpc.log_metrics import check_hpc_client_execution_completion

        with tempfile.NamedTemporaryFile(
            mode="w", suffix="_execution.log", delete=False
        ) as f:
            log_path = f.name
            f.write(
                '{"timestamp": "2026-02-04T14:44:01.000000", "level": "INFO", "message": "Client starting"}\n'
            )
            f.write(
                '{"timestamp": "2026-02-04T14:44:03.082126", "level": "INFO", "message": "Client shutdown complete", "module": "run_client", "function": "<module>", "line": 526}\n'
            )

        try:
            with app.app_context():
                result = check_hpc_client_execution_completion(1, 1, log_path)
                assert result is False
        finally:
            os.unlink(log_path)

    def test_check_shutdown_fatal_error_is_not_completed(self, app, db):
        """A fatal Ray actor error in the execution log must not count as completion."""
        from y_web.src.hpc.log_metrics import check_hpc_client_execution_completion

        payload = {
            "timestamp": "2026-02-04T14:44:01.000000",
            "level": "ERROR",
            "message": (
                "Client error: ActorDiedError: The actor died unexpectedly before "
                "finishing this task."
            ),
            "error_type": "ActorDiedError",
            "error_message": (
                "The actor is dead because its owner has died. Owner worker exit type: "
                "SYSTEM_ERROR Worker exit detail: Owner's node has crashed."
            ),
            "traceback": "Traceback (most recent call last): ...",
        }

        with tempfile.NamedTemporaryFile(
            mode="w", suffix="_execution.log", delete=False
        ) as f:
            log_path = f.name
            f.write(json.dumps(payload) + "\n")

        try:
            with app.app_context():
                result = check_hpc_client_execution_completion(1, 1, log_path)
                assert result is False
        finally:
            os.unlink(log_path)

    def test_monitor_marks_unscheduled_fatal_execution_as_failed_without_stopping(
        self, app, db, tmp_path
    ):
        """Fatal errors in unscheduled runs are marked failed without stopping the experiment."""
        from y_web.src.hpc.log_metrics import monitor_hpc_client_execution_logs
        from y_web.src.models import (
            Client,
            Exps,
            Population,
        )

        payload = {
            "timestamp": "2026-02-04T14:44:01.000000",
            "level": "ERROR",
            "message": (
                "Client error: ActorDiedError: The actor died unexpectedly before "
                "finishing this task."
            ),
            "error_type": "ActorDiedError",
            "error_message": (
                "The actor is dead because its owner has died. Owner worker exit type: "
                "SYSTEM_ERROR Worker exit detail: Owner's node has crashed."
            ),
            "traceback": "Traceback (most recent call last): ...",
        }

        with app.app_context():
            exp = Exps(
                exp_name="Fatal HPC",
                exp_descr="Test",
                platform_type="microblogging",
                owner="test",
                status=1,
                running=1,
                port=5000,
                db_name="experiments_test_monitor",
                simulator_type="HPC",
                exp_status="active",
            )
            db.session.add(exp)
            db.session.commit()

            pop = Population(name="monitor_pop", descr="Test population", size=10)
            db.session.add(pop)
            db.session.commit()

            client = Client(
                name="monitor_client",
                descr="Test client",
                id_exp=exp.idexp,
                population_id=pop.id,
                status=1,
            )
            db.session.add(client)
            db.session.commit()

            exp_folder = tmp_path / "y_web" / "experiments" / "test_monitor"
            logs_folder = exp_folder / "logs"
            logs_folder.mkdir(parents=True, exist_ok=True)

            execution_log = logs_folder / f"{client.name}_execution.log"
            execution_log.write_text(json.dumps(payload) + "\n", encoding="utf-8")

            client_log = logs_folder / f"{client.name}_client.log"
            client_log.write_text("", encoding="utf-8")

            with (
                patch(
                    "y_web.src.system.path_utils.get_writable_path",
                    return_value=str(tmp_path),
                ),
                patch(
                    "y_web.src.hpc.log_metrics._mark_hpc_client_as_failed",
                    return_value=True,
                ) as mock_mark_failed,
                patch(
                    "y_web.src.hpc.log_metrics._stop_hpc_experiment_after_client_failure",
                    return_value=True,
                ) as mock_stop_experiment,
            ):
                assert monitor_hpc_client_execution_logs() is False
                mock_mark_failed.assert_called_once()
                mock_stop_experiment.assert_not_called()

    def test_restart_failed_schedule_experiment_logs_and_restarts(
        self, app, db, tmp_path
    ):
        """Scheduled failures should restart the experiment and emit schedule logs."""
        from y_web.src.hpc.log_metrics import _restart_failed_schedule_experiment
        from y_web.src.models import (
            Client,
            ExperimentScheduleGroup,
            ExperimentScheduleItem,
            ExperimentScheduleLog,
            ExperimentScheduleStatus,
            Exps,
            Population,
        )

        with app.app_context():
            exp = Exps(
                exp_name="Restart HPC",
                exp_descr="Test",
                platform_type="microblogging",
                owner="test",
                status=1,
                running=0,
                port=5001,
                db_name="experiments_test_restart",
                simulator_type="HPC",
                exp_status="stopped",
            )
            db.session.add(exp)
            db.session.commit()

            pop = Population(name="restart_pop", descr="Test population", size=10)
            db.session.add(pop)
            db.session.commit()

            client = Client(
                name="restart_client",
                descr="Test client",
                id_exp=exp.idexp,
                population_id=pop.id,
                status=0,
            )
            db.session.add(client)
            db.session.commit()

            group = ExperimentScheduleGroup(name="Restart Group", order_index=1)
            db.session.add(group)
            db.session.commit()

            status = ExperimentScheduleStatus(is_running=1, current_group_id=group.id)
            db.session.add(status)
            db.session.commit()

            item = ExperimentScheduleItem(
                group_id=group.id, experiment_id=exp.idexp, order_index=1
            )
            db.session.add(item)
            db.session.commit()

            exp_folder = tmp_path / "y_web" / "experiments" / "test_restart"
            logs_folder = exp_folder / "logs"
            logs_folder.mkdir(parents=True, exist_ok=True)
            execution_log = logs_folder / f"{client.name}_execution.log"
            execution_log.write_text(
                '{"timestamp":"2026-02-04T14:44:01.000000","level":"ERROR","message":"Client error: ActorDiedError"}\n',
                encoding="utf-8",
            )

            with (
                patch(
                    "y_web.src.simulation.execution_backend.start_server_for_experiment"
                ) as mock_start_server,
                patch(
                    "y_web.src.simulation.execution_backend.start_client_for_experiment"
                ) as mock_start_client,
                patch(
                    "y_web.src.hpc.server.get_writable_path",
                    return_value=str(tmp_path),
                ),
                patch(
                    "y_web.src.system.path_utils.get_writable_path",
                    return_value=str(tmp_path),
                ),
                patch("y_web.src.hpc.log_metrics.time.sleep", return_value=None),
            ):
                result = _restart_failed_schedule_experiment(
                    exp.idexp, reason="fatal runtime error"
                )
                assert result is True
                mock_start_server.assert_called_once_with(exp)
                mock_start_client.assert_called_once()

            execution_log = (
                tmp_path
                / "y_web"
                / "experiments"
                / "test_restart"
                / "logs"
                / f"{client.name}_execution.log"
            )
            content = execution_log.read_text(encoding="utf-8")
            assert "ActorDiedError" in content
            assert "YSocial restart marker" in content

            updated_exp = db.session.scalars(
                select(Exps).filter_by(idexp=exp.idexp)
            ).first()
            assert updated_exp.running == 1
            assert updated_exp.exp_status == "active"

            logs = db.session.scalars(
                select(ExperimentScheduleLog).order_by(
                    ExperimentScheduleLog.created_at.asc()
                )
            ).all()
            assert any("Restarting automatically" in log.message for log in logs)
            assert any("restarted automatically" in log.message for log in logs)

    def test_check_shutdown_message_with_completed_progress_is_found(self, app, db):
        """If execution progress already reached the end, shutdown should still count as completion."""
        from y_web.src.hpc.log_metrics import check_hpc_client_execution_completion
        from y_web.src.models import Client, Client_Execution, Exps, Population

        with app.app_context():
            exp = Exps(
                exp_name="Test HPC",
                exp_descr="Test",
                platform_type="microblogging",
                owner="test",
                status=1,
                running=1,
                port=5000,
                db_name="experiments_test",
                simulator_type="HPC",
                exp_status="active",
            )
            db.session.add(exp)
            db.session.commit()

            pop = Population(name="test_pop", descr="Test population", size=10)
            db.session.add(pop)
            db.session.commit()

            client = Client(
                name="test_client",
                descr="Test client",
                id_exp=exp.idexp,
                population_id=pop.id,
                status=0,
            )
            db.session.add(client)
            db.session.commit()

            client_exec = Client_Execution(
                client_id=client.id,
                elapsed_time=24,
                expected_duration_rounds=24,
                last_active_day=1,
                last_active_hour=24,
            )
            db.session.add(client_exec)
            db.session.commit()

            with tempfile.NamedTemporaryFile(
                mode="w", suffix="_execution.log", delete=False
            ) as f:
                log_path = f.name
                f.write(
                    '{"timestamp": "2026-02-04T14:44:01.000000", "level": "INFO", "message": "Client starting"}\n'
                )
                f.write(
                    '{"timestamp": "2026-02-04T14:44:03.082126", "level": "INFO", "message": "Client shutdown complete", "module": "run_client", "function": "<module>", "line": 526}\n'
                )

            try:
                result = check_hpc_client_execution_completion(
                    exp.idexp, client.id, log_path
                )
                assert result is True
            finally:
                os.unlink(log_path)

    def test_manual_stop_terminal_state_blocks_completion(self, app, db):
        """A manually stopped client must not be reclassified as completed."""
        from y_web.src.hpc.log_metrics import check_hpc_client_execution_completion
        from y_web.src.models import Client, Client_Execution, Exps, Population

        with app.app_context():
            exp = Exps(
                exp_name="Manual Stop HPC",
                exp_descr="Test",
                platform_type="microblogging",
                owner="test",
                status=1,
                running=1,
                port=5000,
                db_name="experiments_test_manual",
                simulator_type="HPC",
                exp_status="stopped",
            )
            db.session.add(exp)
            db.session.commit()

            pop = Population(name="manual_pop", descr="Test population", size=10)
            db.session.add(pop)
            db.session.commit()

            client = Client(
                name="manual_client",
                descr="Test client",
                id_exp=exp.idexp,
                population_id=pop.id,
                status=0,
            )
            db.session.add(client)
            db.session.commit()

            client_exec = Client_Execution(
                client_id=client.id,
                elapsed_time=23,
                expected_duration_rounds=24,
                last_active_day=1,
                last_active_hour=23,
                terminal_state="manual_stop",
            )
            db.session.add(client_exec)
            db.session.commit()

            with tempfile.NamedTemporaryFile(
                mode="w", suffix="_execution.log", delete=False
            ) as f:
                log_path = f.name
                f.write(
                    '{"timestamp": "2026-02-04T14:44:03.082126", "level": "INFO", "message": "Client shutdown complete"}\n'
                )

            try:
                result = check_hpc_client_execution_completion(
                    exp.idexp, client.id, log_path
                )
                assert result is False
            finally:
                os.unlink(log_path)

    def test_check_shutdown_message_not_found(self, app, db):
        """Test when shutdown message is not present."""
        from y_web.src.hpc.log_metrics import check_hpc_client_execution_completion

        # Create a temporary log file without shutdown message
        with tempfile.NamedTemporaryFile(
            mode="w", suffix="_execution.log", delete=False
        ) as f:
            log_path = f.name
            f.write(
                '{"timestamp": "2026-02-04T14:44:01.000000", "level": "INFO", "message": "Client starting"}\n'
            )
            f.write(
                '{"timestamp": "2026-02-04T14:44:02.000000", "level": "INFO", "message": "Processing round 1"}\n'
            )

        try:
            with app.app_context():
                result = check_hpc_client_execution_completion(1, 1, log_path)
                assert result is False
        finally:
            os.unlink(log_path)

    def test_check_shutdown_empty_file(self, app, db):
        """Test handling of empty log file."""
        from y_web.src.hpc.log_metrics import check_hpc_client_execution_completion

        # Create an empty log file
        with tempfile.NamedTemporaryFile(
            mode="w", suffix="_execution.log", delete=False
        ) as f:
            log_path = f.name

        try:
            with app.app_context():
                result = check_hpc_client_execution_completion(1, 1, log_path)
                assert result is False
        finally:
            os.unlink(log_path)

    def test_check_shutdown_invalid_json(self, app, db):
        """Test handling of invalid JSON in log."""
        from y_web.src.hpc.log_metrics import check_hpc_client_execution_completion

        # Create a log file with invalid JSON
        with tempfile.NamedTemporaryFile(
            mode="w", suffix="_execution.log", delete=False
        ) as f:
            log_path = f.name
            f.write(
                '{"timestamp": "2026-02-04T14:44:01.000000", "level": "INFO", "message": "Client starting"}\n'
            )
            f.write("This is not valid JSON\n")

        try:
            with app.app_context():
                result = check_hpc_client_execution_completion(1, 1, log_path)
                assert result is False
        finally:
            os.unlink(log_path)

    def test_check_shutdown_missing_file(self, app, db):
        """Test handling of missing log file."""
        from y_web.src.hpc.log_metrics import check_hpc_client_execution_completion

        with app.app_context():
            result = check_hpc_client_execution_completion(
                1, 1, "/nonexistent/path/log.log"
            )
            assert result is False

    def test_mark_client_as_completed(self, app, db):
        """Test marking a client as completed."""
        from y_web.src.hpc.log_metrics import mark_hpc_client_as_completed
        from y_web.src.models import Client, Client_Execution, Exps, Population

        with app.app_context():
            # Create test data
            exp = Exps(
                exp_name="Test HPC",
                exp_descr="Test",
                platform_type="microblogging",
                owner="test",
                status=1,
                running=1,
                port=5000,
                db_name="experiments_test",
                simulator_type="HPC",
            )
            db.session.add(exp)
            db.session.commit()

            # Create a population for the client (minimal required fields)
            pop = Population(name="test_pop", descr="Test population", size=10)
            db.session.add(pop)
            db.session.commit()

            client = Client(
                name="test_client",
                descr="Test client",
                id_exp=exp.idexp,
                population_id=pop.id,
                status=1,
            )
            db.session.add(client)
            db.session.commit()

            client_exec = Client_Execution(
                client_id=client.id,
                elapsed_time=10,
                expected_duration_rounds=24,
                last_active_day=1,
                last_active_hour=10,
            )
            db.session.add(client_exec)
            db.session.commit()

            # Mark client as completed
            result = mark_hpc_client_as_completed(exp.idexp, client.id)
            assert result is True

            # Verify updates
            updated_exec = db.session.scalars(
                select(Client_Execution).filter_by(client_id=client.id)
            ).first()
            assert updated_exec.elapsed_time == 24
            # With 24 rounds: round 1 = day 1, hour 1; round 24 = day 1, hour 24
            assert updated_exec.last_active_day == 1
            assert updated_exec.last_active_hour == 24

            updated_client = db.session.scalars(
                select(Client).filter_by(id=client.id)
            ).first()
            assert updated_client.status == 0
            updated_exec = db.session.scalars(
                select(Client_Execution).filter_by(client_id=client.id)
            ).first()
            assert updated_exec.terminal_state == "completed"

    def test_parse_client_log_incremental_does_not_complete_infinite_client(self, app):
        """Infinite HPC clients must not be auto-stopped from progress parsing."""
        from y_web.src.hpc.log_parser import parse_client_log_incremental

        with tempfile.NamedTemporaryFile(
            mode="w", suffix="_client.log", delete=False
        ) as f:
            log_path = f.name
            f.write(
                json.dumps(
                    {
                        "time": "2026-04-21 08:18:28",
                        "summary_type": "hourly",
                        "day": 2,
                        "slot": 1,
                        "total_execution_time_seconds": 1.5,
                        "actions_by_method": {"comment": 3},
                    }
                )
                + "\n"
            )

        try:
            with app.app_context():
                mock_exec = MagicMock()
                mock_exec.expected_duration_rounds = -1
                mock_exec.elapsed_time = 0
                mock_exec.last_active_day = None
                mock_exec.last_active_hour = None

                mock_client = MagicMock()
                mock_client.status = 1
                mock_client.id_exp = 99

                with (
                    patch("y_web.src.hpc.log_parser._commit_with_retry") as mock_commit,
                    patch("y_web.src.hpc.log_parser.db") as mock_db,
                ):
                    from unittest.mock import MagicMock as _MM

                    _metrics_r = _MM()
                    _metrics_r.first.return_value = None
                    _exec_r = _MM()
                    _exec_r.first.return_value = mock_exec
                    mock_db.session.scalars.side_effect = [_metrics_r, _exec_r]

                    new_offset, metrics = parse_client_log_incremental(
                        log_path, exp_id=1, client_id=1, start_offset=0, is_hpc=True
                    )
                    assert new_offset > 0
                    assert "hourly" in metrics
                    assert mock_exec.elapsed_time == 25
                    assert mock_exec.last_active_day == 2
                    assert mock_exec.last_active_hour == 1
                    assert mock_client.status == 1
                    mock_commit.assert_called()
        finally:
            os.unlink(log_path)

    def test_parse_client_log_incremental_stops_completed_client_immediately(self, app):
        """Finite HPC clients should be terminated as soon as completion is detected."""
        from y_web.src.hpc.log_parser import parse_client_log_incremental

        with tempfile.NamedTemporaryFile(
            mode="w", suffix="_client.log", delete=False
        ) as f:
            log_path = f.name
            f.write(
                json.dumps(
                    {
                        "time": "2026-04-21 08:18:28",
                        "summary_type": "hourly",
                        "day": 0,
                        "slot": 23,
                        "total_execution_time_seconds": 1.5,
                        "actions_by_method": {"comment": 3},
                    }
                )
                + "\n"
            )

        try:
            with app.app_context():
                mock_exec = MagicMock()
                mock_exec.expected_duration_rounds = 24
                mock_exec.elapsed_time = 0
                mock_exec.last_active_day = None
                mock_exec.last_active_hour = None
                mock_exec.terminal_state = None

                mock_client = MagicMock()
                mock_client.status = 1
                mock_client.id_exp = 99
                mock_client.pid = 12345

                with (
                    patch("y_web.src.hpc.log_parser._commit_with_retry") as mock_commit,
                    patch("y_web.src.hpc.log_parser.db") as mock_db,
                    patch("y_web.src.hpc.client.stop_hpc_client") as mock_stop,
                ):
                    from unittest.mock import MagicMock as _MM

                    _metrics_r = _MM()
                    _metrics_r.first.return_value = None
                    _exec_r = _MM()
                    _exec_r.first.return_value = mock_exec
                    _client_r = _MM()
                    _client_r.first.return_value = mock_client
                    mock_db.session.scalars.side_effect = [
                        _metrics_r,
                        _exec_r,
                        _client_r,
                    ]

                    new_offset, metrics = parse_client_log_incremental(
                        log_path, exp_id=1, client_id=1, start_offset=0, is_hpc=True
                    )
                    assert new_offset > 0
                    assert "hourly" in metrics
                    assert mock_exec.elapsed_time == 24
                    assert mock_exec.last_active_day == 0
                    assert mock_exec.last_active_hour == 23
                    assert mock_exec.terminal_state == "completed"
                    assert mock_client.status == 0
                    mock_stop.assert_called_once_with(
                        mock_client, terminal_state="completed"
                    )
                    mock_commit.assert_called()
        finally:
            os.unlink(log_path)

    @patch("y_web.src.hpc.server.stop_hpc_server")
    def test_check_and_terminate_all_clients_completed(self, mock_stop, app, db):
        """Test terminating experiment when all clients are completed."""
        from y_web.src.hpc.log_metrics import (
            _mark_hpc_experiment_seen_running_client,
            check_and_terminate_hpc_experiment,
        )
        from y_web.src.models import Client, Exps, Population

        with app.app_context():
            # Create test data
            exp = Exps(
                exp_name="Test HPC",
                exp_descr="Test",
                platform_type="microblogging",
                owner="test",
                status=1,
                running=1,
                port=5000,
                db_name="experiments_test",
                simulator_type="HPC",
                exp_status="active",
            )
            db.session.add(exp)
            db.session.commit()

            # Create a population for the clients
            pop = Population(name="test_pop", descr="Test population", size=10)
            db.session.add(pop)
            db.session.commit()

            # Create multiple clients, all completed (status=0)
            clients_created = []
            for i in range(3):
                client = Client(
                    name=f"client_{i}",
                    descr=f"Test client {i}",
                    id_exp=exp.idexp,
                    population_id=pop.id,
                    status=0,  # All completed
                )
                db.session.add(client)
                clients_created.append(client)
            db.session.commit()

            # Create Client_Execution records indicating each client truly completed
            from y_web.src.models import Client_Execution

            for client in clients_created:
                client_exec = Client_Execution(
                    client_id=client.id,
                    elapsed_time=10,
                    expected_duration_rounds=10,
                )
                db.session.add(client_exec)
            db.session.commit()
            _mark_hpc_experiment_seen_running_client(exp.idexp)

            # Check and terminate
            result = check_and_terminate_hpc_experiment(exp.idexp)
            assert result is True

            # Verify experiment was terminated
            updated_exp = db.session.scalars(
                select(Exps).filter_by(idexp=exp.idexp)
            ).first()
            assert updated_exp.running == 0
            assert updated_exp.exp_status == "completed"
            mock_stop.assert_called_once_with(exp.idexp)

    @patch("y_web.src.hpc.server.stop_hpc_server")
    def test_check_and_terminate_some_clients_running(self, mock_stop, app, db):
        """Test that experiment is not terminated when some clients are still running."""
        from y_web.src.hpc.log_metrics import check_and_terminate_hpc_experiment
        from y_web.src.models import Client, Exps, Population

        with app.app_context():
            # Create test data
            exp = Exps(
                exp_name="Test HPC",
                exp_descr="Test",
                platform_type="microblogging",
                owner="test",
                status=1,
                running=1,
                port=5000,
                db_name="experiments_test",
                simulator_type="HPC",
            )
            db.session.add(exp)
            db.session.commit()

            # Create a population for the clients
            pop = Population(name="test_pop", descr="Test population", size=10)
            db.session.add(pop)
            db.session.commit()

            # Create clients with mixed status
            for i in range(3):
                client = Client(
                    name=f"client_{i}",
                    descr=f"Test client {i}",
                    id_exp=exp.idexp,
                    population_id=pop.id,
                    status=0 if i < 2 else 1,  # One still running
                )
                db.session.add(client)
            db.session.commit()

            # Check and terminate
            result = check_and_terminate_hpc_experiment(exp.idexp)
            assert result is False

            # Verify experiment was NOT terminated
            updated_exp = db.session.scalars(
                select(Exps).filter_by(idexp=exp.idexp)
            ).first()
            assert updated_exp.running == 1
            mock_stop.assert_not_called()

    @patch("y_web.src.hpc.server.stop_hpc_server")
    def test_check_and_terminate_does_not_treat_manual_stop_as_completed(
        self, mock_stop, app, db
    ):
        """Manual stops must not satisfy experiment completion."""
        from y_web.src.hpc.log_metrics import check_and_terminate_hpc_experiment
        from y_web.src.models import Client, Client_Execution, Exps, Population

        with app.app_context():
            exp = Exps(
                exp_name="Test HPC Manual Stop",
                exp_descr="Test",
                platform_type="microblogging",
                owner="test",
                status=1,
                running=1,
                port=5002,
                db_name="experiments_test_manual",
                simulator_type="HPC",
                exp_status="active",
            )
            db.session.add(exp)
            db.session.commit()

            pop = Population(name="test_pop_manual", descr="Test population", size=10)
            db.session.add(pop)
            db.session.commit()

            client = Client(
                name="client_manual",
                descr="Test client",
                id_exp=exp.idexp,
                population_id=pop.id,
                status=0,
            )
            db.session.add(client)
            db.session.commit()

            client_exec = Client_Execution(
                client_id=client.id,
                elapsed_time=24,
                expected_duration_rounds=24,
                terminal_state="manual_stop",
            )
            db.session.add(client_exec)
            db.session.commit()

            from y_web.src.hpc.log_metrics import (
                _mark_hpc_experiment_seen_running_client,
            )

            _mark_hpc_experiment_seen_running_client(exp.idexp)

            result = check_and_terminate_hpc_experiment(exp.idexp)
            assert result is False
            updated_exp = db.session.scalars(
                select(Exps).filter_by(idexp=exp.idexp)
            ).first()
            assert updated_exp.running == 1
            mock_stop.assert_not_called()

    def test_recover_stale_running_client_statuses_promotes_client(self, app):
        """Stale stopped clients with live tracked PIDs should be promoted to running."""
        from y_web.src.hpc import log_metrics

        exp = MagicMock()
        exp.idexp = 42

        stale_client = MagicMock()
        stale_client.status = 0
        stale_client.name = "stale"
        stale_client.pid = 1234

        already_running_client = MagicMock()
        already_running_client.status = 1
        already_running_client.name = "running"
        already_running_client.pid = 5678

        with app.app_context():
            with (
                patch.object(log_metrics, "db") as mock_db,
                patch.object(
                    log_metrics, "_is_hpc_client_tracked_process_alive"
                ) as mock_alive,
                patch.object(log_metrics, "_commit_with_retry") as mock_commit,
            ):
                mock_db.session.scalars.return_value.all.return_value = [
                    stale_client,
                    already_running_client,
                ]
                mock_alive.side_effect = (
                    lambda client, exp_folder: client is stale_client
                )

                recovered = log_metrics._recover_stale_running_client_statuses(
                    exp, exp_folder="/tmp/exp"
                )

                assert recovered == 1
                assert stale_client.status == 1
                assert already_running_client.status == 1
                mock_commit.assert_called_once()

    def test_mark_hpc_client_as_failed_updates_db_state(self, app, db):
        """Failed clients must be marked stopped and retain a failed terminal state."""
        from y_web.src.hpc.log_metrics import _mark_hpc_client_as_failed
        from y_web.src.models import Client, Client_Execution, Exps, Population

        with app.app_context():
            exp = Exps(
                exp_name="Test HPC Failure",
                exp_descr="Test",
                platform_type="microblogging",
                owner="test",
                status=1,
                running=1,
                port=5002,
                db_name="experiments_test_failure",
                simulator_type="HPC",
                exp_status="active",
            )
            db.session.add(exp)
            db.session.commit()

            pop = Population(name="test_pop_failure", descr="Test population", size=10)
            db.session.add(pop)
            db.session.commit()

            client = Client(
                name="client_failure",
                descr="Test client failure",
                id_exp=exp.idexp,
                population_id=pop.id,
                status=1,
                pid=4242,
            )
            db.session.add(client)
            db.session.commit()

            client_exec = Client_Execution(
                client_id=client.id,
                elapsed_time=11,
                expected_duration_rounds=24,
                terminal_state=None,
            )
            db.session.add(client_exec)
            db.session.commit()

            assert _mark_hpc_client_as_failed(
                exp.idexp, client.id, reason="unit test failure"
            )

            updated_client = db.session.scalars(
                select(Client).filter_by(id=client.id)
            ).first()
            updated_exec = db.session.scalars(
                select(Client_Execution).filter_by(client_id=client.id)
            ).first()
            assert updated_client.status == 0
            assert updated_client.pid is None
            assert updated_exec.terminal_state == "failed"

    def test_a_client_marked_failed_is_not_left_running(self, app, db):
        from y_web.src.hpc.log_metrics import _mark_hpc_client_as_failed
        from y_web.src.models import Client, Exps, Population

        with app.app_context():
            exp = Exps(
                exp_name="orphan",
                exp_descr="Test",
                platform_type="microblogging",
                owner="test",
                status=1,
                running=1,
                port=5003,
                db_name="experiments_orphan",
                simulator_type="HPC",
                exp_status="active",
            )
            pop = Population(name="pop_orphan", descr="Test population", size=10)
            db.session.add_all([exp, pop])
            db.session.commit()
            client = Client(
                name="cd",
                descr="Test client",
                id_exp=exp.idexp,
                population_id=pop.id,
                status=1,
                pid=4242,
            )
            db.session.add(client)
            db.session.commit()

            with patch("y_web.src.hpc.client.stop_hpc_client") as stop:
                assert _mark_hpc_client_as_failed(exp.idexp, client.id, reason="test")
            stop.assert_called_once()
            assert stop.call_args.kwargs == {"terminal_state": "failed"}

            updated = db.session.scalars(select(Client).filter_by(id=client.id)).first()
            assert (updated.status, updated.pid) == (0, None)

    @patch("y_web.src.hpc.server.stop_hpc_server")
    def test_monitor_marks_unscheduled_dead_client_failed_without_stopping_experiment(
        self, mock_stop, app, db
    ):
        """A dead tracked HPC client in an unscheduled run must not stop the experiment."""
        from y_web.src.hpc import log_metrics
        from y_web.src.models import Client, Exps, Population

        with app.app_context():
            exp = Exps(
                exp_name="Test HPC Dead Client",
                exp_descr="Test",
                platform_type="microblogging",
                owner="test",
                status=1,
                running=1,
                port=5003,
                db_name="experiments_test_dead_client",
                simulator_type="HPC",
                exp_status="active",
            )
            db.session.add(exp)
            db.session.commit()

            pop = Population(name="test_pop_dead", descr="Test population", size=10)
            db.session.add(pop)
            db.session.commit()

            client = Client(
                name="dead_client",
                descr="Test dead client",
                id_exp=exp.idexp,
                population_id=pop.id,
                status=1,
                pid=98765,
            )
            db.session.add(client)
            db.session.commit()

            with tempfile.TemporaryDirectory() as tmpdir:
                with (
                    patch.object(
                        log_metrics,
                        "resolve_hpc_client_log_path",
                        return_value=os.path.join(tmpdir, "client.log"),
                    ),
                    patch.object(
                        log_metrics,
                        "_is_hpc_client_tracked_process_alive",
                        return_value=False,
                    ),
                    patch.object(
                        log_metrics,
                        "_mark_hpc_client_as_failed",
                        return_value=True,
                    ) as mock_mark_failed,
                    patch.object(
                        log_metrics,
                        "_stop_hpc_experiment_after_client_failure",
                        return_value=True,
                    ) as mock_stop_after_failure,
                    patch.object(
                        log_metrics,
                        "check_hpc_client_execution_completion",
                        return_value=False,
                    ),
                    patch.object(log_metrics.os.path, "exists", return_value=False),
                ):
                    result = log_metrics.monitor_hpc_client_execution_logs()

                assert result is False
                mock_mark_failed.assert_called_once_with(
                    exp.idexp,
                    client.id,
                    reason=f"PID {client.pid} no longer alive for client {client.name}",
                )
                mock_stop_after_failure.assert_not_called()
                updated_exp = db.session.scalars(
                    select(Exps).filter_by(idexp=exp.idexp)
                ).first()
                assert updated_exp.running == 1
                assert updated_exp.exp_status == "active"

    @patch("y_web.src.hpc.server.stop_hpc_server")
    def test_check_and_terminate_does_not_stop_without_session_running_marker(
        self, mock_stop, app, db
    ):
        """Completed clients should not auto-stop if no client ran in this session."""
        from y_web.src.hpc.log_metrics import (
            _clear_hpc_experiment_seen_running_client,
            check_and_terminate_hpc_experiment,
        )
        from y_web.src.models import Client, Client_Execution, Exps, Population

        with app.app_context():
            exp = Exps(
                exp_name="Test HPC Session Gate",
                exp_descr="Test",
                platform_type="microblogging",
                owner="test",
                status=1,
                running=1,
                port=5001,
                db_name="experiments_test_gate",
                simulator_type="HPC",
                exp_status="active",
            )
            db.session.add(exp)
            db.session.commit()

            pop = Population(name="test_pop_gate", descr="Test population", size=10)
            db.session.add(pop)
            db.session.commit()

            client = Client(
                name="client_gate",
                descr="Test client gate",
                id_exp=exp.idexp,
                population_id=pop.id,
                status=0,
            )
            db.session.add(client)
            db.session.commit()

            client_exec = Client_Execution(
                client_id=client.id,
                elapsed_time=10,
                expected_duration_rounds=10,
            )
            db.session.add(client_exec)
            db.session.commit()

            _clear_hpc_experiment_seen_running_client(exp.idexp)
            result = check_and_terminate_hpc_experiment(exp.idexp)
            assert result is False

            updated_exp = db.session.scalars(
                select(Exps).filter_by(idexp=exp.idexp)
            ).first()
            assert updated_exp.running == 1
            mock_stop.assert_not_called()
