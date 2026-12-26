"""
HPC metric persistence and completion monitoring.

Provides wrapper functions for persisting parsed log metrics, checking
HPC client execution completion, and orchestrating the overall monitoring
loop. Parsing helpers are imported from y_web.src.hpc.log_parser.
"""

import json
import logging
import os
import time

from sqlalchemy import select

from y_web import db
from y_web.src.hpc.client import (
    resolve_hpc_client_execution_log_path,
    resolve_hpc_client_log_path,
)
from y_web.src.hpc.log_offset import (
    _commit_with_retry,
    _ensure_session_clean,
    get_log_file_offset,
    reset_hpc_client_metrics,
    reset_hpc_server_metrics,
    update_log_file_offset,
)
from y_web.src.hpc.log_parser import (
    parse_client_log_incremental,
    parse_server_log_incremental,
)
from y_web.src.models import (
    Client,
    Client_Execution,
    ClientLogMetrics,
    Exps,
    ServerLogMetrics,
)

logger = logging.getLogger(__name__)

# Per-process monitor session state.
# Only auto-stop an HPC server after this monitor has observed at least one
# running client for the experiment in the current session.
_HPC_EXP_HAS_SEEN_RUNNING_CLIENT = {}

_NATURAL_COMPLETION_MARKER = "Client natural completion reached"
_SERVER_COMPLETION_MARKERS = {
    "Notified server of completion",
    "Simulation complete. Server notified.",
}
_FATAL_CLIENT_ERROR_MARKERS = {
    "actordiederror",
    "actoralreadyexistserror",
    "the actor died unexpectedly before finishing this task",
    "owner's node has crashed",
    "owner worker exit type: system_error",
}

# Appended to execution logs before a restart: the monitor ignores everything above it.
_RESTART_MARKER = "YSocial restart marker"
# Consecutive restarts allowed without any progress, and the delay before the second one.
_MAX_RESTART_ATTEMPTS = 3
_RESTART_BACKOFF_SECONDS = 60
# Per-process restart state: exp_id -> {"attempts", "progress", "retry_at"}
_HPC_RESTART_STATE = {}


def _elapsed_time_from_hourly_summary(day, slot, slots_per_day=24):
    """
    Convert an hourly summary position into a 1-based elapsed round count.

    Current HPC client logs report days and slots starting at 1, so:
    - day=1, slot=1  -> elapsed round 1
    - day=1, slot=24 -> elapsed round 24
    - day=2, slot=1  -> elapsed round 25

    Legacy logs that still include day=0 or slot=0 are preserved with the
    previous 0-based conversion to avoid breaking older experiments.
    """
    day = int(day)
    slot = int(slot)
    if day <= 0 or slot <= 0:
        return day * slots_per_day + slot + 1
    return (day - 1) * slots_per_day + slot


def _read_raw_execution_log_tail(execution_log_path, tail_bytes: int = 65536):
    """
    Read the tail of an execution log and return the raw lines plus the last line.

    The helper keeps the scan bounded so we can inspect completion markers and
    fatal runtime errors without loading arbitrarily large logs into memory.
    """
    if not os.path.exists(execution_log_path):
        return None, None

    try:
        with open(execution_log_path, "r", encoding="utf-8") as f:
            try:
                f.seek(0, os.SEEK_END)
                file_size = f.tell()

                if file_size == 0:
                    return [], ""

                f.seek(max(0, file_size - min(tail_bytes, file_size)))
                lines = f.read().splitlines()
                if not lines:
                    return [], ""
                return lines, lines[-1].strip()
            except Exception:
                f.seek(0)
                lines = f.readlines()
                if not lines:
                    return [], ""
                return lines, lines[-1].strip()
    except Exception as exc:
        logger.warning(
            f"Unable to read execution log tail from {execution_log_path}: {exc}",
            exc_info=True,
        )
        return None, None


def _read_execution_log_tail(execution_log_path, tail_bytes: int = 65536):
    """Tail of the execution log, limited to what follows the last restart marker."""
    lines, last_line = _read_raw_execution_log_tail(execution_log_path, tail_bytes)
    if not lines:
        return lines, last_line
    for index in range(len(lines) - 1, -1, -1):
        if _RESTART_MARKER in lines[index]:
            lines = lines[index + 1 :]
            return lines, lines[-1].strip() if lines else ""
    return lines, last_line


def _append_restart_marker(log_path: str) -> bool:
    """Append the restart marker to an execution log, if the file is there."""
    if not os.path.isfile(log_path):
        return False
    marker = json.dumps({"level": "INFO", "message": _RESTART_MARKER}) + "\n"
    try:
        with open(log_path, "rb+") as f:
            size = f.seek(0, os.SEEK_END)
            prefix = b""
            if size:
                f.seek(size - 1)
                if f.read(1) != b"\n":
                    prefix = b"\n"
            f.write(prefix + marker.encode("utf-8"))
        return True
    except OSError as exc:
        logger.warning(f"Failed to mark execution log {log_path}: {exc}", exc_info=True)
        return False


def mark_client_log_restarted(exp, exp_folder: str, client_name: str) -> bool:
    """
    Mark the execution log of a client that is about to be started.

    Whatever the previous process wrote (an error left by a stop or a restart of
    YSocial) must not be read as a failure of the new one.
    """
    logs_dir = os.path.join(exp_folder, "logs")
    path = os.path.join(logs_dir, f"{client_name}_execution.log")
    if not os.path.isfile(path):
        path = (
            resolve_hpc_client_execution_log_path(exp, client_name, log_folder=logs_dir)
            or path
        )
    return _append_restart_marker(path)


def _mark_execution_logs_restarted(exp_id: int) -> int:
    """
    Append a restart marker to each execution log of an HPC experiment.

    The monitor only looks at what follows the marker, so an old fatal line is not
    detected again, while the logs keep the history (cause of the failure, and the
    progress records some runtimes resume from).

    Returns:
        int: Number of execution logs that were marked.
    """
    try:
        from y_web.src.hpc.server import _resolve_hpc_experiment_folder

        exp = db.session.scalars(select(Exps).filter_by(idexp=exp_id)).first()
        if not exp:
            return 0

        logs_dir = os.path.join(_resolve_hpc_experiment_folder(exp), "logs")
        if not os.path.isdir(logs_dir):
            return 0

        marked = 0
        for entry_name in os.listdir(logs_dir):
            entry_path = os.path.join(logs_dir, entry_name)
            if entry_name.endswith("_execution.log"):
                marked += _append_restart_marker(entry_path)
        return marked
    except Exception as exc:
        logger.warning(
            f"Unable to mark execution logs for experiment {exp_id}: {exc}",
            exc_info=True,
        )
        return 0


def _is_hpc_client_tracked_process_alive(client: Client, *, exp_folder: str) -> bool:
    """
    Return True when the tracked PID still belongs to this HPC client process.

    The check validates both process liveness and command-line ownership to avoid
    treating recycled PIDs as active client processes.
    """
    pid = getattr(client, "pid", None)
    if not pid:
        return False

    try:
        from y_web.src.hpc.client import (
            _hpc_process_matches_client,
            _is_hpc_client_process,
            _tracked_process_is_alive,
        )

        pid_int = int(pid)
        if not _tracked_process_is_alive(pid_int):
            return False
        if not _is_hpc_client_process(pid_int):
            return False
        return bool(
            _hpc_process_matches_client(
                pid_int,
                cli_name=getattr(client, "name", None),
                exp_folder=exp_folder,
            )
        )
    except Exception:
        return False


def _recover_stale_running_client_statuses(exp: Exps, *, exp_folder: str) -> int:
    """
    Heal stale client statuses where status=0 but tracked process is still alive.

    Returns:
        int: Number of clients promoted back to running status.
    """
    recovered = 0
    clients = db.session.scalars(select(Client).filter_by(id_exp=exp.idexp)).all()
    for client in clients:
        if int(getattr(client, "status", 0) or 0) == 1:
            continue
        if _is_hpc_client_tracked_process_alive(client, exp_folder=exp_folder):
            client.status = 1
            recovered += 1

    if recovered > 0:
        _commit_with_retry(db.session)
    return recovered


def _mark_hpc_experiment_seen_running_client(exp_id: int) -> None:
    """Record that an experiment has had at least one running client in this session."""
    try:
        _HPC_EXP_HAS_SEEN_RUNNING_CLIENT[int(exp_id)] = True
    except Exception:
        pass


def _has_hpc_experiment_seen_running_client(exp_id: int) -> bool:
    """Return whether this experiment had a running client in this monitor session."""
    try:
        return bool(_HPC_EXP_HAS_SEEN_RUNNING_CLIENT.get(int(exp_id)))
    except Exception:
        return False


def _clear_hpc_experiment_seen_running_client(exp_id: int) -> None:
    """Clear the per-session running-client marker for an experiment."""
    try:
        _HPC_EXP_HAS_SEEN_RUNNING_CLIENT.pop(int(exp_id), None)
    except Exception:
        pass


def _tail_contains_completion_marker(lines) -> bool:
    """Return whether the provided log tail includes a natural-completion marker."""
    for raw_line in lines:
        line = (raw_line or "").strip()
        if not line:
            continue

        if _NATURAL_COMPLETION_MARKER in line:
            return True

        try:
            entry = json.loads(line)
        except Exception:
            continue

        message = entry.get("message", "")
        if message == _NATURAL_COMPLETION_MARKER:
            return True
        if message in _SERVER_COMPLETION_MARKERS:
            return True

    return False


def _tail_contains_fatal_client_error(lines) -> bool:
    """Return whether the execution log tail reports a fatal client runtime error."""
    for raw_line in lines:
        line = (raw_line or "").strip()
        if not line:
            continue

        try:
            entry = json.loads(line)
        except Exception:
            lowered = line.lower()
            if any(marker in lowered for marker in _FATAL_CLIENT_ERROR_MARKERS):
                return True
            continue

        message = str(entry.get("message", "") or "")
        error_message = str(entry.get("error_message", "") or "")
        error_type = str(entry.get("error_type", "") or "")
        combined = " ".join(
            [message, error_message, error_type, str(entry.get("traceback", "") or "")]
        ).lower()
        if any(marker in combined for marker in _FATAL_CLIENT_ERROR_MARKERS):
            return True

        level = str(entry.get("level", "") or "").strip().lower()
        if level == "error" and any(
            marker in combined
            for marker in {"actor died", "worker exit type", "owner's node has crashed"}
        ):
            return True

    return False


def update_server_log_metrics(exp_id, log_file_path, is_hpc=False):
    """
    Update server log metrics by reading new log entries.

    Only processes the main log file (_server.log) for incremental updates.
    Rotated log files (.log.1, .log.2, etc.) are skipped because their content
    was already processed when they were the main log file.

    Args:
        exp_id: Experiment ID
        log_file_path: Full path to the main server log file
        is_hpc: Boolean flag indicating if this is an HPC experiment (uses different log format)

    Returns:
        bool: True if successful, False otherwise
    """
    # Ensure session is in clean state before starting
    _ensure_session_clean(db.session)

    try:
        # Only process the main log file, not rotated ones
        # Rotated logs contain data we already processed when they were the main log
        if not os.path.exists(log_file_path):
            logger.warning(f"Log file not found: {log_file_path}")
            return True

        # For HPC experiments, check if we have old incorrectly parsed data
        # If simulation time is missing/zero, reset and re-parse from beginning
        if is_hpc:
            existing_metric = db.session.scalars(
                select(ServerLogMetrics).filter_by(
                    exp_id=exp_id, aggregation_level="daily"
                )
            ).first()

            if (
                existing_metric
                and existing_metric.min_time
                and existing_metric.max_time
            ):
                # Check if this looks like old data (simulation time near zero)
                sim_time = (
                    existing_metric.max_time - existing_metric.min_time
                ).total_seconds()
                if sim_time < 1.0:  # Less than 1 second suggests old incorrect data
                    logger.info(
                        f"Found old server metrics with near-zero simulation time for exp_id={exp_id}, resetting"
                    )
                    reset_hpc_server_metrics(exp_id)

        # Get relative file name (for storage in database)
        file_name = os.path.basename(log_file_path)

        # Get last offset for this specific file
        last_offset = get_log_file_offset(exp_id, "server", file_name)

        # Check if file has been rotated (size is smaller than offset)
        file_size = os.path.getsize(log_file_path)
        if file_size < last_offset:
            # File was rotated, reset offset to read from beginning
            logger.info(
                f"Log file {file_name} was rotated (size {file_size} < offset {last_offset}), resetting offset"
            )
            last_offset = 0

        # Parse log file incrementally
        new_offset, metrics = parse_server_log_incremental(
            log_file_path, exp_id, last_offset, is_hpc=is_hpc
        )

        # Update offset
        if new_offset > last_offset:
            update_log_file_offset(exp_id, "server", file_name, new_offset)

        return True

    except Exception as e:
        logger.error(f"Error updating server log metrics: {e}", exc_info=True)
        return False


def update_client_log_metrics(exp_id, client_id, log_file_path, is_hpc=False):
    """
    Update client log metrics by reading new log entries.

    Only processes the main log file ({client_name}_client.log) for incremental updates.
    Rotated log files (.log.1, .log.2, etc.) are skipped because their content
    was already processed when they were the main log file.

    Args:
        exp_id: Experiment ID
        client_id: Client ID
        log_file_path: Full path to the client log file
        is_hpc: Boolean flag indicating if this is an HPC experiment (uses different log format)

    Returns:
        bool: True if successful, False otherwise
    """
    logger.info(
        f"update_client_log_metrics called: exp_id={exp_id}, client_id={client_id}, "
        f"is_hpc={is_hpc}, log_file={log_file_path}"
    )

    # Ensure session is in clean state before starting
    _ensure_session_clean(db.session)

    try:
        # Only process the main log file, not rotated ones
        # Rotated logs contain data we already processed when they were the main log
        if not os.path.exists(log_file_path):
            logger.warning(f"Client log file not found: {log_file_path}")
            return True

        # For HPC experiments, check if we have old incorrectly parsed data
        # If we find "unknown" method name, reset and re-parse from beginning
        if is_hpc:
            has_unknown = db.session.scalars(
                select(ClientLogMetrics).filter_by(
                    exp_id=exp_id, client_id=client_id, method_name="unknown"
                )
            ).first()

            if has_unknown:
                logger.info(
                    f"Found 'unknown' method in HPC client metrics, resetting for exp_id={exp_id}, client_id={client_id}"
                )
                reset_hpc_client_metrics(exp_id, client_id)

        # Get relative file path (for storage in database)
        file_name = os.path.basename(log_file_path)

        # Get last offset for this specific file
        last_offset = get_log_file_offset(exp_id, "client", file_name, client_id)

        # Check if file has been rotated (size is smaller than offset)
        file_size = os.path.getsize(log_file_path)
        if file_size < last_offset:
            # File was rotated, reset offset to read from beginning
            logger.info(
                f"Client log file {file_name} was rotated (size {file_size} < offset {last_offset}), resetting offset"
            )
            last_offset = 0

        # Parse log file incrementally
        new_offset, metrics = parse_client_log_incremental(
            log_file_path, exp_id, client_id, last_offset, is_hpc=is_hpc
        )

        # Update offset
        if new_offset > last_offset:
            update_log_file_offset(exp_id, "client", file_name, new_offset, client_id)

        return True

    except Exception as e:
        logger.error(f"Error updating client log metrics: {e}", exc_info=True)
        return False


def check_hpc_client_execution_completion(exp_id, client_id, execution_log_path):
    """
    Check if an HPC client has completed execution by reading the execution log.

    Looks for the "Client shutdown complete" message in the last line of the
    execution log file. If found, updates the client_execution table to mark
    the client as completed.

    Args:
        exp_id: Experiment ID
        client_id: Client ID
        execution_log_path: Full path to the {client_name}_execution.log file

    Returns:
        bool: True if client is completed (shutdown message found), False otherwise
    """
    if not os.path.exists(execution_log_path):
        print(f"[HPC Monitor] Execution log does not exist: {execution_log_path}")
        return False

    try:
        lines, last_line = _read_execution_log_tail(execution_log_path)
        if lines is None:
            return False
        if not lines:
            print(
                f"[HPC Monitor] No lines found in execution log: {execution_log_path}"
            )
            return False

        print(
            f"[HPC Monitor] Last line from {execution_log_path}: {last_line[:200]}..."
        )

        # Parse the last line as JSON
        if not last_line:
            print(f"[HPC Monitor] Last line is empty")
            return False

        try:
            log_entry = json.loads(last_line)
            print(f"[HPC Monitor] Parsed JSON: {log_entry}")
        except json.JSONDecodeError as e:
            print(f"[HPC Monitor] Failed to parse JSON: {e}")
            return False

        # Shutdown alone is not sufficient to declare completion: manual stops
        # also emit a shutdown line. Require either the explicit completion
        # marker emitted by the runtime, or a fully reached expected duration.
        message = log_entry.get("message", "")
        print(f"[HPC Monitor] Message field: '{message}'")

        try:
            client_exec = db.session.scalars(
                select(Client_Execution).filter_by(client_id=client_id)
            ).first()
        except Exception:
            client_exec = None
        terminal_state = (
            getattr(client_exec, "terminal_state", None) if client_exec else None
        )
        if terminal_state in {"manual_stop", "paused"}:
            print(
                f"[HPC Monitor] Client {client_id} is in terminal state '{terminal_state}', not counting as completed"
            )
            return False
        if terminal_state == "completed":
            print(
                f"[HPC Monitor] Client {client_id} already marked completed in database"
            )
            return True

        if message == "Client shutdown complete":
            if _tail_contains_completion_marker(lines):
                print("[HPC Monitor] *** MATCH: natural completion marker found! ***")
                logger.info(
                    f"HPC client {client_id} natural completion detected for experiment {exp_id}"
                )
                return True

            if (
                client_exec
                and client_exec.expected_duration_rounds > 0
                and client_exec.elapsed_time >= client_exec.expected_duration_rounds
            ):
                print(
                    "[HPC Monitor] Shutdown observed with elapsed time already at or beyond expected duration"
                )
                logger.info(
                    f"HPC client {client_id} completed for experiment {exp_id} based on execution progress"
                )
                return True

        if _tail_contains_fatal_client_error(lines):
            print("[HPC Monitor] Fatal client runtime error detected in execution log")
            logger.error(
                f"HPC client {client_id} reported a fatal runtime error for experiment {exp_id}"
            )
            return False

        print(f"[HPC Monitor] Message does not match 'Client shutdown complete'")
        return False

    except Exception as e:
        logger.error(
            f"Error checking execution log for client {client_id}: {e}", exc_info=True
        )
        print(f"[HPC Monitor] Exception checking execution log: {e}")
        return False


def get_latest_hourly_summary_from_client_log(client_log_path):
    """
    Extract the latest hourly summary from a client log file.

    Reads the client log file and finds the most recent entry with
    "summary_type": "hourly" to get the current execution progress.

    Args:
        client_log_path: Full path to the {client_name}_client.log file

    Returns:
        dict or None: Dictionary with keys 'day', 'slot', 'elapsed_time' if found, None otherwise
    """
    if not os.path.exists(client_log_path):
        return None

    try:
        # From the end: the monitor asks every few seconds, and the log holds one line per
        # action of every agent, so reading it all to keep the last summary is wasted time.
        for line in _lines_from_the_end(client_log_path):
            if b'"summary_type"' not in line:
                continue
            try:
                log_entry = json.loads(line.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            if log_entry.get("summary_type") != "hourly":
                continue
            day = log_entry.get("day")
            slot = log_entry.get("slot")
            if day is None or slot is None:
                continue
            return {
                "day": day,
                "slot": slot,
                "elapsed_time": _elapsed_time_from_hourly_summary(
                    day, slot, int(log_entry.get("slots_per_day") or 24)
                ),
            }
        return None

    except Exception as e:
        logger.error(
            f"Error reading client log file {client_log_path}: {e}", exc_info=True
        )
        return None


def _lines_from_the_end(path, block_bytes: int = 65536):
    """The lines of a file as bytes, last first, reading only as far back as asked."""
    with open(path, "rb") as f:
        position = f.seek(0, os.SEEK_END)
        rest = b""
        while position > 0:
            size = min(block_bytes, position)
            position -= size
            f.seek(position)
            lines = (f.read(size) + rest).split(b"\n")
            rest = lines[0]  # may go on in the block before
            yield from reversed(lines[1:])
        yield rest


def update_client_execution_from_log(client_id, client_log_path):
    """
    Update client_execution table with latest progress from client log.

    Reads the latest hourly summary from the client log and updates
    the client_execution record with the current day, hour, and elapsed time.

    Args:
        client_id: Client ID
        client_log_path: Full path to the {client_name}_client.log file

    Returns:
        bool: True if updated successfully, False otherwise
    """
    try:
        # Get the latest hourly summary
        summary = get_latest_hourly_summary_from_client_log(client_log_path)

        if not summary:
            print(f"[HPC Monitor] No hourly summary found in client log")
            return False

        print(
            f"[HPC Monitor] Latest hourly summary: day={summary['day']}, slot={summary['slot']}, elapsed={summary['elapsed_time']}"
        )

        # Get the client_execution record
        client_exec = db.session.scalars(
            select(Client_Execution).filter_by(client_id=client_id)
        ).first()

        if not client_exec:
            print(
                f"[HPC Monitor] No client_execution record found for client {client_id}"
            )
            return False

        # Update the fields
        client_exec.last_active_day = summary["day"]
        client_exec.last_active_hour = summary["slot"]
        client_exec.elapsed_time = summary["elapsed_time"]

        # Commit the changes
        _commit_with_retry(db.session)

        print(
            f"[HPC Monitor] Updated client_execution: day={summary['day']}, hour={summary['slot']}, elapsed={summary['elapsed_time']}"
        )

        return True

    except Exception as e:
        logger.error(
            f"Error updating client_execution from log for client {client_id}: {e}",
            exc_info=True,
        )
        print(f"[HPC Monitor] Error updating client_execution: {e}")
        db.session.rollback()
        return False


def mark_hpc_client_as_completed(exp_id, client_id):
    """
    Mark an HPC client as completed in the client_execution table.

    Updates the client_execution record with:
    - elapsed_time = expected_duration_rounds
    - last_active_day and last_active_hour calculated from expected_duration_rounds
    - client status set to stopped (0)

    Args:
        exp_id: Experiment ID
        client_id: Client ID

    Returns:
        bool: True if successfully marked as completed, False otherwise
    """
    try:
        print(f"[HPC Monitor] Marking client {client_id} as completed...")

        # Get client execution record
        client_exec = db.session.scalars(
            select(Client_Execution).filter_by(client_id=client_id)
        ).first()
        if not client_exec:
            logger.warning(f"No client_execution record found for client {client_id}")
            print(
                f"[HPC Monitor] No client_execution record found for client {client_id}"
            )
            return False

        # Get the client to verify it exists
        client = db.session.scalars(select(Client).filter_by(id=client_id)).first()
        if not client:
            logger.warning(f"Client {client_id} not found")
            print(f"[HPC Monitor] Client {client_id} not found")
            return False

        print(
            f"[HPC Monitor] Client name: {client.name}, current status: {client.status}"
        )
        print(
            f"[HPC Monitor] Expected duration: {client_exec.expected_duration_rounds} rounds"
        )

        # Calculate the final displayed day/hour from expected_duration_rounds.
        # HPC logs use 1-based day/hour labels, so round 24 is day 1, hour 24
        # and round 48 is day 2, hour 24.
        if client_exec.expected_duration_rounds > 0:
            total_rounds = client_exec.expected_duration_rounds
            max_day = (total_rounds - 1) // 24 + 1
            max_hour = (total_rounds - 1) % 24 + 1
        else:
            # Default to the first visible slot if no duration is configured.
            max_day = 1
            max_hour = 1

        # Update client_execution record
        client_exec.elapsed_time = client_exec.expected_duration_rounds
        client_exec.last_active_day = max_day
        client_exec.last_active_hour = max_hour
        client_exec.terminal_state = "completed"

        print(
            f"[HPC Monitor] Setting: elapsed_time={client_exec.elapsed_time}, last_active_day={max_day}, last_active_hour={max_hour}"
        )

        # Mark client as stopped (client is guaranteed to exist from earlier check)
        client.status = 0
        print(f"[HPC Monitor] Setting client status to 0 (stopped)")

        logger.info(
            f"Marked HPC client {client_id} as completed: "
            f"elapsed_time={client_exec.elapsed_time}, "
            f"last_active_day={max_day}, last_active_hour={max_hour}"
        )

        # Commit changes
        print(f"[HPC Monitor] Committing changes to database...")
        _commit_with_retry(db.session)
        print(
            f"[HPC Monitor] *** Client {client.name} successfully marked as completed ***"
        )
        return True

    except Exception as e:
        logger.error(
            f"Error marking client {client_id} as completed: {e}", exc_info=True
        )
        db.session.rollback()
        return False


def _mark_hpc_client_as_failed(exp_id, client_id, *, reason: str = "") -> bool:
    """
    Mark an HPC client as failed and stop the experiment.

    This is used when the tracked subprocess or its Ray runtime disappears
    without a normal completion marker. The function preserves the last known
    execution progress, marks the client as stopped, and records a failed
    terminal state so the experiment can be safely restarted later.
    """
    try:
        print(f"[HPC Monitor] Marking client {client_id} as failed... {reason}")

        client_exec = db.session.scalars(
            select(Client_Execution).filter_by(client_id=client_id)
        ).first()
        client = db.session.scalars(select(Client).filter_by(id=client_id)).first()
        if not client:
            logger.warning(f"Client {client_id} not found while marking failure")
            return False

        if client.pid:
            # A client left alive would outlive the restart of its server and
            # write its death in the log of the client that replaces it.
            from y_web.src.hpc.client import stop_hpc_client

            stop_hpc_client(client, terminal_state="failed")

        if client_exec:
            client_exec.terminal_state = "failed"

        client.status = 0
        client.pid = None

        _commit_with_retry(db.session)
        logger.warning(
            f"HPC client {client_id} marked as failed for experiment {exp_id}"
            + (f" ({reason})" if reason else "")
        )
        return True
    except Exception as e:
        logger.error(f"Error marking client {client_id} as failed: {e}", exc_info=True)
        db.session.rollback()
        return False


def _experiment_is_in_active_schedule_group(exp_id: int) -> bool:
    """Return whether the experiment belongs to the currently running schedule group."""
    try:
        from y_web.src.models import ExperimentScheduleItem, ExperimentScheduleStatus

        schedule_status = db.session.scalars(select(ExperimentScheduleStatus)).first()
        if (
            not schedule_status
            or not schedule_status.is_running
            or not schedule_status.current_group_id
        ):
            return False

        return (
            db.session.scalars(
                select(ExperimentScheduleItem).filter_by(
                    experiment_id=exp_id,
                    group_id=schedule_status.current_group_id,
                )
            ).first()
            is not None
        )
    except Exception as exc:
        logger.warning(
            f"Unable to resolve active schedule group membership for experiment {exp_id}: {exc}",
            exc_info=True,
        )
        db.session.rollback()
        return False


def _stop_hpc_experiment_after_client_failure(exp_id: int, reason: str = "") -> bool:
    """
    Stop a scheduled experiment after an unrecoverable client failure.

    Manual or otherwise unscheduled HPC experiments are monitored for progress and
    normal completion, but failure recovery is schedule-owned. Stopping an
    ungrouped experiment here would leave the user with a surprising shutdown and
    no automatic restart path.
    """
    try:
        from y_web.src.hpc.server import stop_hpc_server
        from y_web.src.models import Exps

        exp = db.session.scalars(select(Exps).filter_by(idexp=exp_id)).first()
        if not exp:
            return False

        if not _experiment_is_in_active_schedule_group(exp_id):
            logger.warning(
                f"HPC client failure detected for unscheduled experiment {exp_id} "
                f"({exp.exp_name}); client was marked failed, leaving experiment running"
                + (f" ({reason})" if reason else "")
            )
            print(
                f"[HPC Monitor] Client failure detected for unscheduled experiment {exp.exp_name}; "
                "leaving experiment running" + (f" ({reason})" if reason else "")
            )
            return False

        print(
            f"[HPC Monitor] Stopping experiment {exp.exp_name} after scheduled client failure"
            + (f" ({reason})" if reason else "")
        )
        stop_hpc_server(exp_id)
        exp.running = 0
        exp.exp_status = "stopped"
        _commit_with_retry(db.session)

        if _restart_failed_schedule_experiment(exp_id, reason=reason):
            return True

        return True
    except Exception as e:
        logger.error(
            f"Error stopping experiment {exp_id} after client failure: {e}",
            exc_info=True,
        )
        db.session.rollback()
        return False


def _active_schedule_group_name(exp_id: int):
    """Name of the running schedule group that holds the experiment, else ``None``."""
    from y_web.src.models import ExperimentScheduleGroup, ExperimentScheduleStatus

    if not _experiment_is_in_active_schedule_group(exp_id):
        return None
    status = db.session.scalars(select(ExperimentScheduleStatus)).first()
    group = db.session.get(ExperimentScheduleGroup, status.current_group_id)
    return group.name if group else "Unknown"


def _add_schedule_log(message: str, log_type: str) -> None:
    from y_web.src.models import ExperimentScheduleLog

    db.session.add(ExperimentScheduleLog(message=message, log_type=log_type))
    db.session.commit()


def _experiment_progress(exp_id: int) -> int:
    """Total rounds played by the clients of an experiment."""
    total = 0
    for client in db.session.scalars(select(Client).filter_by(id_exp=exp_id)).all():
        client_exec = db.session.scalars(
            select(Client_Execution).filter_by(client_id=client.id)
        ).first()
        if client_exec:
            total += max(client_exec.elapsed_time or 0, 0)
    return total


def _client_reached_completion(
    exp_id, client_id, client_log_path, execution_log_path
) -> bool:
    """
    Re-read the logs of a client that looks failed and tell whether it had finished.

    A client can exit between the progress update and the process check, or die
    while shutting down after its last round: neither is a failure.
    """
    if client_log_path and os.path.exists(client_log_path):
        update_client_execution_from_log(client_id, client_log_path)
    client_exec = db.session.scalars(
        select(Client_Execution).filter_by(client_id=client_id)
    ).first()
    if not client_exec or client_exec.terminal_state in {"manual_stop", "paused"}:
        return False
    expected = client_exec.expected_duration_rounds or 0
    if expected > 0 and client_exec.elapsed_time >= expected:
        return True
    if not execution_log_path or not os.path.exists(execution_log_path):
        return False
    lines, _ = _read_execution_log_tail(execution_log_path)
    return bool(lines) and check_hpc_client_execution_completion(
        exp_id, client_id, execution_log_path
    )


def _give_up_on_schedule_experiment(exp, group_name: str) -> None:
    """Flag an experiment that cannot be restarted, so that its group can move on."""
    _HPC_RESTART_STATE.pop(exp.idexp, None)
    exp.running = 0
    exp.exp_status = "failed"
    db.session.commit()
    _add_schedule_log(
        f"Experiment '{exp.exp_name}' in schedule group '{group_name}' failed "
        f"{_MAX_RESTART_ATTEMPTS} restarts without progress. Marked as failed: "
        "the schedule will go on without it.",
        "error",
    )


def _queue_schedule_restart(exp, group_name: str) -> bool:
    """Plan the next restart with a growing delay, or give up after the last one."""
    state = _HPC_RESTART_STATE[exp.idexp]
    if state["attempts"] >= _MAX_RESTART_ATTEMPTS:
        _give_up_on_schedule_experiment(exp, group_name)
        return False
    delay = _RESTART_BACKOFF_SECONDS * 2 ** (state["attempts"] - 1)
    state["retry_at"] = time.monotonic() + delay
    _add_schedule_log(
        f"Experiment '{exp.exp_name}' will be restarted in {delay} seconds "
        f"(attempt {state['attempts'] + 1} of {_MAX_RESTART_ATTEMPTS}).",
        "warning",
    )
    return True


def _abort_partial_start(exp_id: int) -> None:
    """Stop whatever a failed restart left behind."""
    try:
        from y_web.src.hpc.client import stop_hpc_client
        from y_web.src.hpc.server import stop_hpc_server

        for client in db.session.scalars(
            select(Client).filter_by(id_exp=exp_id, status=1)
        ).all():
            stop_hpc_client(client, terminal_state="failed")
            client.status = 0
            client.pid = None
        stop_hpc_server(exp_id)
    except Exception as exc:
        logger.warning(
            f"Unable to clean up after a failed restart of experiment {exp_id}: {exc}",
            exc_info=True,
        )
        db.session.rollback()
    exp = db.session.scalars(select(Exps).filter_by(idexp=exp_id)).first()
    if exp:
        exp.running = 0
        exp.exp_status = "stopped"
        db.session.commit()


def _launch_schedule_restart(exp, clients_to_start, group_name: str) -> bool:
    """Start the server and the unfinished clients of a failed experiment."""
    from y_web.src.models import Population
    from y_web.src.simulation.execution_backend import (
        start_client_for_experiment,
        start_server_for_experiment,
    )

    exp_id = exp.idexp
    state = _HPC_RESTART_STATE[exp_id]
    state["attempts"] += 1
    state["retry_at"] = None
    state["progress"] = _experiment_progress(exp_id)

    restarted_clients = 0
    try:
        _mark_execution_logs_restarted(exp_id)

        exp.running = 1
        exp.exp_status = "active"
        db.session.commit()

        start_server_for_experiment(exp)
        time.sleep(3)

        for client in clients_to_start:
            if client.status != 0:
                continue
            population = db.session.scalars(
                select(Population).filter_by(id=client.population_id)
            ).first()
            if not population:
                continue
            start_client_for_experiment(exp, client, population, resume=True)
            client.status = 1
            restarted_clients += 1
            db.session.commit()
    except Exception as exc:
        logger.error(
            f"Error restarting experiment {exp_id} after failure: {exc}", exc_info=True
        )
        db.session.rollback()
        restarted_clients = 0
        error = str(exc)[:200]
    else:
        error = "no client could be started"

    if restarted_clients == 0:
        _abort_partial_start(exp_id)
        exp = db.session.scalars(select(Exps).filter_by(idexp=exp_id)).first()
        _add_schedule_log(
            f"Restart of experiment '{exp.exp_name}' failed: {error}.", "warning"
        )
        _queue_schedule_restart(exp, group_name)
        return False

    _add_schedule_log(
        f"Experiment '{exp.exp_name}' restarted automatically in "
        f"schedule group '{group_name}' ({restarted_clients} client(s) restarted).",
        "success",
    )
    return True


def _restart_failed_schedule_experiment(exp_id: int, reason: str = "") -> bool:
    """
    Recover a failed HPC experiment that belongs to the active schedule group.

    An experiment whose clients all reached their duration is marked completed.
    Otherwise the first restart is immediate; further failures without progress
    are retried with a growing delay and, after ``_MAX_RESTART_ATTEMPTS``, the
    experiment is marked as failed. Every step is written to the schedule log.
    """
    try:
        from y_web.routes.admin.sub.experiments._blueprint import _schedule_check_lock
        from y_web.routes.admin.sub.experiments._schedule import _get_clients_to_start

        with _schedule_check_lock:
            exp = db.session.scalars(select(Exps).filter_by(idexp=exp_id)).first()
            group_name = _active_schedule_group_name(exp_id) if exp else None
            if group_name is None:
                return False

            all_completed, clients_to_start = _get_clients_to_start(exp)
            if all_completed:
                _HPC_RESTART_STATE.pop(exp_id, None)
                exp.running = 0
                exp.exp_status = "completed"
                db.session.commit()
                _add_schedule_log(
                    f"Experiment '{exp.exp_name}' had already reached its duration: "
                    "marked as completed.",
                    "success",
                )
                return True
            if not clients_to_start:
                return False

            restart_reason = f" ({reason})" if reason else ""
            _add_schedule_log(
                f"Experiment '{exp.exp_name}' failed in running schedule "
                f"group '{group_name}'{restart_reason}. Restarting automatically.",
                "warning",
            )

            progress = _experiment_progress(exp_id)
            state = _HPC_RESTART_STATE.get(exp_id)
            if state is None or progress > state["progress"]:
                state = {"attempts": 0, "progress": progress, "retry_at": None}
                _HPC_RESTART_STATE[exp_id] = state

            if state["attempts"] == 0:
                return _launch_schedule_restart(exp, clients_to_start, group_name)
            return _queue_schedule_restart(exp, group_name)
    except Exception as e:
        logger.error(
            f"Error restarting experiment {exp_id} after failure: {e}", exc_info=True
        )
        db.session.rollback()
        return False


def _process_pending_schedule_restarts() -> None:
    """Run the delayed restarts that are due."""
    if not _HPC_RESTART_STATE:
        return
    try:
        from y_web.routes.admin.sub.experiments._blueprint import _schedule_check_lock
        from y_web.routes.admin.sub.experiments._schedule import _get_clients_to_start
        from y_web.src.models import ExperimentScheduleStatus

        with _schedule_check_lock:
            status = db.session.scalars(select(ExperimentScheduleStatus)).first()
            if not status or not status.is_running:
                _HPC_RESTART_STATE.clear()
                return

            for exp_id, state in list(_HPC_RESTART_STATE.items()):
                if state["retry_at"] is None or time.monotonic() < state["retry_at"]:
                    continue
                exp = db.session.scalars(select(Exps).filter_by(idexp=exp_id)).first()
                group_name = _active_schedule_group_name(exp_id) if exp else None
                # Dropped if somebody else took care of the experiment meanwhile.
                if (
                    group_name is None
                    or exp.running != 0
                    or exp.exp_status != "stopped"
                ):
                    _HPC_RESTART_STATE.pop(exp_id, None)
                    continue
                _, clients_to_start = _get_clients_to_start(exp)
                if not clients_to_start:
                    _HPC_RESTART_STATE.pop(exp_id, None)
                    continue
                _launch_schedule_restart(exp, clients_to_start, group_name)
    except Exception as exc:
        logger.error(f"Error processing delayed restarts: {exc}", exc_info=True)
        db.session.rollback()


def check_and_terminate_hpc_experiment(exp_id):
    """
    Check if all clients of an HPC experiment are completed and terminate the server if so.

    Args:
        exp_id: Experiment ID

    Returns:
        bool: True if experiment was terminated, False otherwise
    """
    try:
        from y_web.src.hpc.server import _resolve_hpc_experiment_folder, stop_hpc_server
        from y_web.src.models import Exps

        # Get the experiment
        exp = db.session.scalars(select(Exps).filter_by(idexp=exp_id)).first()
        if not exp:
            print(f"[HPC Monitor] Experiment {exp_id} not found")
            return False

        # Only process HPC experiments that are running
        if exp.simulator_type != "HPC" or exp.running != 1:
            print(
                f"[HPC Monitor] Experiment {exp.exp_name} is not HPC or not running (type={exp.simulator_type}, running={exp.running})"
            )
            return False

        # Get all clients for this experiment
        clients = db.session.scalars(select(Client).filter_by(id_exp=exp_id)).all()
        if not clients:
            print(f"[HPC Monitor] No clients found for experiment {exp.exp_name}")
            return False

        # Reconcile stale DB flags (status=0) against live tracked PIDs.
        try:
            exp_folder = _resolve_hpc_experiment_folder(exp)
            recovered = _recover_stale_running_client_statuses(
                exp, exp_folder=exp_folder
            )
            if recovered > 0:
                print(
                    f"[HPC Monitor] Recovered {recovered} client(s) with stale stopped status for experiment {exp.exp_name}"
                )
                clients = db.session.scalars(
                    select(Client).filter_by(id_exp=exp_id)
                ).all()
        except Exception:
            pass

        # Check if all clients are properly completed
        # A client is considered completed ONLY if:
        # 1. It has status = 0 (stopped)
        # 2. It has a client_execution record where elapsed_time == expected_duration_rounds
        #    (which indicates it was marked as completed by the monitoring system)
        truly_completed_count = 0
        running_count = 0
        not_started_count = 0
        manually_stopped_count = 0

        for client in clients:
            if client.status == 1:
                running_count += 1
            else:
                # Check if this stopped client was properly completed
                try:
                    client_exec = db.session.scalars(
                        select(Client_Execution).filter_by(client_id=client.id)
                    ).first()
                except Exception:
                    client_exec = None
                if client_exec and client_exec.expected_duration_rounds > 0:
                    terminal_state = getattr(client_exec, "terminal_state", None)
                    if terminal_state in {"manual_stop", "paused"}:
                        manually_stopped_count += 1
                        print(
                            f"[HPC Monitor] Client {client.name} stopped manually (state={terminal_state})"
                        )
                        continue
                    if terminal_state == "completed":
                        truly_completed_count += 1
                        print(
                            f"[HPC Monitor] Client {client.name} is completed via terminal state"
                        )
                        continue

                    # Use >= instead of == to handle cases where client ran slightly longer
                    # This can happen when:
                    # 1. Client was extended and log parsing shows extra time
                    # 2. Last log entry is from after the expected completion time
                    # 3. Client ran one extra iteration before shutdown
                    if client_exec.elapsed_time >= client_exec.expected_duration_rounds:
                        truly_completed_count += 1
                        print(
                            f"[HPC Monitor] Client {client.name} is truly completed (elapsed={client_exec.elapsed_time}, expected={client_exec.expected_duration_rounds})"
                        )
                    else:
                        # Client is stopped but not completed - might not have started yet
                        not_started_count += 1
                        print(
                            f"[HPC Monitor] Client {client.name} is stopped but not completed (elapsed={client_exec.elapsed_time}, expected={client_exec.expected_duration_rounds})"
                        )
                else:
                    # No execution record or no expected duration - not started
                    not_started_count += 1
                    print(
                        f"[HPC Monitor] Client {client.name} has no execution record or expected duration"
                    )

        total_count = len(clients)
        print(
            f"[HPC Monitor] Experiment {exp.exp_name}: {truly_completed_count} completed, {running_count} running, {not_started_count} not started, {manually_stopped_count} manually stopped (total: {total_count})"
        )
        if running_count > 0:
            _mark_hpc_experiment_seen_running_client(exp_id)
        seen_running_this_session = _has_hpc_experiment_seen_running_client(exp_id)

        # Only terminate if:
        # 1. There are no running clients
        # 2. This session has observed at least one running client
        # 3. At least one client was truly completed (to avoid terminating when nothing has started)
        # 4. All non-running clients are truly completed (not just stopped)
        should_terminate = (
            running_count == 0
            and seen_running_this_session
            and truly_completed_count > 0
            and truly_completed_count == (total_count - running_count)
        )

        if should_terminate:
            print(f"[HPC Monitor] *** ALL CLIENTS COMPLETED for {exp.exp_name} ***")
            logger.info(
                f"All clients completed for HPC experiment {exp_id} ({exp.exp_name}). "
                f"Terminating server..."
            )

            # Terminate the server process
            print(f"[HPC Monitor] Calling stop_hpc_server for experiment {exp_id}...")
            stop_hpc_server(exp_id)
            print(f"[HPC Monitor] stop_hpc_server completed")

            # Update experiment status
            print(
                f"[HPC Monitor] Updating experiment status: setting running=0, exp_status='completed'"
            )
            exp.running = 0
            exp.exp_status = "completed"
            _commit_with_retry(db.session)
            print(
                f"[HPC Monitor] *** EXPERIMENT {exp.exp_name} STATUS UPDATED: running={exp.running}, status={exp.exp_status} ***"
            )

            logger.info(f"HPC experiment {exp_id} terminated successfully")
            _HPC_RESTART_STATE.pop(exp_id, None)
            _clear_hpc_experiment_seen_running_client(exp_id)
            return True
        else:
            if running_count > 0:
                print(
                    f"[HPC Monitor] Not terminating: {running_count} client(s) still running"
                )
            elif not seen_running_this_session:
                print(
                    "[HPC Monitor] Not terminating: no running client observed in this server session"
                )
            elif truly_completed_count == 0:
                print(
                    f"[HPC Monitor] Not terminating: no clients have been properly completed yet"
                )
            else:
                print(
                    f"[HPC Monitor] Not terminating: some stopped clients are not properly completed"
                )

        return False

    except Exception as e:
        logger.error(
            f"Error checking/terminating HPC experiment {exp_id}: {e}", exc_info=True
        )
        print(f"[HPC Monitor] Error checking/terminating experiment {exp_id}: {e}")
        db.session.rollback()
        return False


def monitor_hpc_client_execution_logs():
    """
    Monitor execution logs for all active HPC experiments.

    For each running HPC client:
    1. Check if {client_name}_execution.log exists
    2. Check if last line contains "Client shutdown complete"
    3. If yes, mark client as completed and update client_execution table
    4. Check if all clients are completed and terminate server if so

    This function should be called periodically (e.g., every 5 seconds).
    """
    from y_web.src.models import Exps
    from y_web.src.system.path_utils import get_writable_path

    BASE_DIR = get_writable_path()

    try:
        _process_pending_schedule_restarts()

        # Get all running HPC experiments
        hpc_experiments = db.session.scalars(
            select(Exps).filter_by(simulator_type="HPC", running=1)
        ).all()
        active_exp_ids = {int(exp.idexp) for exp in hpc_experiments}
        # Drop session markers for experiments that are no longer running.
        for tracked_exp_id in list(_HPC_EXP_HAS_SEEN_RUNNING_CLIENT.keys()):
            if tracked_exp_id not in active_exp_ids:
                _clear_hpc_experiment_seen_running_client(tracked_exp_id)

        if not hpc_experiments:
            # print("[HPC Monitor] No active HPC experiments found")
            return

        print(
            f"[HPC Monitor] Monitoring {len(hpc_experiments)} active HPC experiment(s)"
        )
        logger.debug(f"Monitoring {len(hpc_experiments)} active HPC experiment(s)")

        for exp in hpc_experiments:
            try:
                print(
                    f"[HPC Monitor] Checking experiment: {exp.exp_name} (ID: {exp.idexp})"
                )

                # Determine experiment folder path
                db_name = exp.db_name
                if db_name.startswith("experiments/") or db_name.startswith(
                    "experiments\\"
                ):
                    parts = db_name.split(os.sep)
                    if len(parts) >= 2:
                        exp_folder = os.path.join(
                            BASE_DIR, f"y_web{os.sep}experiments{os.sep}{parts[1]}"
                        )
                    else:
                        print(f"[HPC Monitor] Invalid db_name format: {db_name}")
                        continue
                elif db_name.startswith("experiments_"):
                    uid = db_name.replace("experiments_", "")
                    exp_folder = os.path.join(
                        BASE_DIR, f"y_web{os.sep}experiments{os.sep}{uid}"
                    )
                else:
                    print(f"[HPC Monitor] Unknown db_name format: {db_name}")
                    continue

                print(f"[HPC Monitor] Experiment folder: {exp_folder}")

                try:
                    recovered = _recover_stale_running_client_statuses(
                        exp, exp_folder=exp_folder
                    )
                    if recovered > 0:
                        print(
                            f"[HPC Monitor] Recovered {recovered} stale stopped client(s) for experiment {exp.exp_name}"
                        )
                except Exception as recovery_exc:
                    print(
                        f"[HPC Monitor] Failed stale status recovery for {exp.exp_name}: {recovery_exc}"
                    )

                # Get all running clients for this experiment
                clients = db.session.scalars(
                    select(Client).filter_by(id_exp=exp.idexp, status=1)
                ).all()
                print(f"[HPC Monitor] Found {len(clients)} running client(s)")
                if clients:
                    _mark_hpc_experiment_seen_running_client(exp.idexp)

                for client in clients:
                    print(
                        f"[HPC Monitor] Checking client: {client.name} (ID: {client.id})"
                    )
                    client_exec = None
                    try:
                        client_exec = db.session.scalars(
                            select(Client_Execution).filter_by(client_id=client.id)
                        ).first()
                    except Exception:
                        client_exec = None

                    # Update client execution progress from client log
                    client_log_path = resolve_hpc_client_log_path(
                        exp, client.name, log_folder=os.path.join(exp_folder, "logs")
                    )

                    print(f"[HPC Monitor] Looking for client log: {client_log_path}")

                    from y_web.platforms import registry as _registry

                    if not (
                        client_log_path and os.path.exists(client_log_path)
                    ) and getattr(
                        _registry.for_experiment(exp),
                        "progress_in_execution_log",
                        False,
                    ):
                        # these clients write their progress records to the execution log
                        client_log_path = os.path.join(
                            exp_folder, "logs", f"{client.name}_execution.log"
                        )

                    if client_log_path and os.path.exists(client_log_path):
                        print(
                            f"[HPC Monitor] Client log found, updating execution progress..."
                        )
                        update_client_execution_from_log(client.id, client_log_path)
                    else:
                        print(f"[HPC Monitor] Client log not found for {client.name}")

                    # Check if execution log exists (in logs/ subdirectory)
                    execution_log_path = os.path.join(
                        exp_folder, "logs", f"{client.name}_execution.log"
                    )
                    if not os.path.exists(execution_log_path):
                        # runtimes that prefix the log names with the client id (some runtimes)
                        execution_log_path = (
                            resolve_hpc_client_execution_log_path(
                                exp,
                                client.name,
                                log_folder=os.path.join(exp_folder, "logs"),
                            )
                            or execution_log_path
                        )

                    print(
                        f"[HPC Monitor] Looking for execution log: {execution_log_path}"
                    )

                    execution_log_exists = os.path.exists(execution_log_path)
                    if execution_log_exists:
                        print(
                            f"[HPC Monitor] Execution log found, checking for shutdown message..."
                        )

                        lines, _ = _read_execution_log_tail(execution_log_path)
                        if lines is None:
                            print(
                                f"[HPC Monitor] Failed to read execution log tail for {client.name}"
                            )
                            lines = []

                        if _tail_contains_fatal_client_error(lines):
                            if _client_reached_completion(
                                exp.idexp,
                                client.id,
                                client_log_path,
                                execution_log_path,
                            ):
                                mark_hpc_client_as_completed(exp.idexp, client.id)
                                continue
                            reason = f"fatal runtime error reported in {client.name} execution log"
                            print(f"[HPC Monitor] {reason}")
                            if _mark_hpc_client_as_failed(
                                exp.idexp, client.id, reason=reason
                            ):
                                if _experiment_is_in_active_schedule_group(exp.idexp):
                                    _stop_hpc_experiment_after_client_failure(
                                        exp.idexp, reason=reason
                                    )
                                    print(
                                        f"[HPC Monitor] *** EXPERIMENT {exp.exp_name} STOPPED AFTER CLIENT FAILURE ***"
                                    )
                                else:
                                    print(
                                        f"[HPC Monitor] *** CLIENT {client.name} MARKED FAILED; "
                                        "UNSCHEDULED EXPERIMENT LEFT RUNNING ***"
                                    )
                            return False

                        # Check if client has completed
                        if check_hpc_client_execution_completion(
                            exp.idexp, client.id, execution_log_path
                        ):
                            print(
                                f"[HPC Monitor] *** SHUTDOWN DETECTED for {client.name} ***"
                            )
                            # Mark client as completed
                            if mark_hpc_client_as_completed(exp.idexp, client.id):
                                print(
                                    f"[HPC Monitor] Successfully marked {client.name} as completed"
                                )
                                logger.info(
                                    f"Successfully marked client {client.name} as completed "
                                    f"for experiment {exp.exp_name}"
                                )
                            else:
                                print(
                                    f"[HPC Monitor] Failed to mark {client.name} as completed"
                                )
                            continue
                    else:
                        print(
                            f"[HPC Monitor] Execution log not found for {client.name}"
                        )

                    # If the tracked process is gone and we still have no completion
                    # evidence, treat this as an unrecoverable failure so the
                    # experiment does not stay stuck in the running state.
                    if not _is_hpc_client_tracked_process_alive(
                        client, exp_folder=exp_folder
                    ):
                        terminal_state = getattr(client_exec, "terminal_state", None)
                        if terminal_state not in {"manual_stop", "paused", "completed"}:
                            if _client_reached_completion(
                                exp.idexp,
                                client.id,
                                client_log_path,
                                execution_log_path,
                            ):
                                mark_hpc_client_as_completed(exp.idexp, client.id)
                                continue
                            reason = (
                                f"PID {getattr(client, 'pid', None)} no longer alive "
                                f"for client {client.name}"
                            )
                            from y_web.platforms import registry

                            logged = registry.resolve(exp).failure_reason(
                                execution_log_path
                            )
                            if logged:
                                reason = f"{reason}; {logged}"
                            print(f"[HPC Monitor] {reason}")
                            if _mark_hpc_client_as_failed(
                                exp.idexp, client.id, reason=reason
                            ):
                                if _experiment_is_in_active_schedule_group(exp.idexp):
                                    _stop_hpc_experiment_after_client_failure(
                                        exp.idexp, reason=reason
                                    )
                                    print(
                                        f"[HPC Monitor] *** EXPERIMENT {exp.exp_name} STOPPED AFTER CLIENT FAILURE ***"
                                    )
                                else:
                                    print(
                                        f"[HPC Monitor] *** CLIENT {client.name} MARKED FAILED; "
                                        "UNSCHEDULED EXPERIMENT LEFT RUNNING ***"
                                    )
                            return False
                    else:
                        print(
                            f"[HPC Monitor] No shutdown message found for {client.name}"
                        )

                # After processing all clients, check if experiment should be terminated
                print(
                    f"[HPC Monitor] Checking if all clients completed for experiment {exp.exp_name}"
                )
                if check_and_terminate_hpc_experiment(exp.idexp):
                    print(f"[HPC Monitor] *** EXPERIMENT {exp.exp_name} TERMINATED ***")

            except Exception as e:
                logger.error(
                    f"Error monitoring HPC experiment {exp.exp_name}: {e}",
                    exc_info=True,
                )
                print(f"[HPC Monitor] Error monitoring experiment {exp.exp_name}: {e}")
                continue

    except Exception as e:
        logger.error(f"Error in HPC execution log monitoring: {e}", exc_info=True)
        print(f"[HPC Monitor] Error in monitoring: {e}")
