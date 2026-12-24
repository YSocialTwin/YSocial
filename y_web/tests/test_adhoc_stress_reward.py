"""Plugin agents started by YSocial apply the experiment's stress/reward settings."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from y_web.src.simulation import adhoc_client_runner as runner

pytestmark = pytest.mark.unit


class _Stop(Exception):
    pass


def test_runner_passes_stress_reward_settings_to_the_executor(tmp_path):
    settings = {"enabled": True, "backward_rounds": 12}
    config = MagicMock()
    config.client.stress_reward = settings
    config.database.sqlite_path = None
    app_config = SimpleNamespace(from_file=lambda path: config)
    executor = MagicMock(side_effect=_Stop)

    with (
        patch.multiple(
            runner,
            AppConfig=app_config,
            prompt_store=None,
            ExecutionLogger=MagicMock(),
            ExperimentDatabase=MagicMock(),
            LangChainTextGenerator=MagicMock(),
            build_default_registry=MagicMock(),
            load_agent_type_manifest=MagicMock(),
            ActionExecutor=executor,
            create=True,
        ),
        patch.object(runner, "_load_state", return_value={}),
        patch.object(runner, "_write_state"),
        patch.object(runner, "_apply_config_metadata_to_state", return_value={}),
        pytest.raises(_Stop),
    ):
        runner.run(tmp_path / "adhoc_client_a.json", tmp_path / "state.json")

    assert executor.call_args.kwargs == {"stress_reward_config": settings}
