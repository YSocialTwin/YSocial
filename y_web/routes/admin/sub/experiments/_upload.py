"""Reading an uploaded experiment folder.

An experiment folder holds many JSON files besides its populations (prompts and their
language record, feed lists, run state, ad hoc agents), and Standard and HPC runs
describe agents and clients with different keys.
"""

import json
import os
import shutil

from y_web.i18n import gettext as _
from y_web.platforms import registry

SERVER_CONFIGS = (
    (registry.HPC_SERVER_CONFIG, "HPC"),
    (registry.STANDARD_SERVER_CONFIG, "Standard"),
)


def _server_config(folder):
    """``(path, runtime)`` of the server configuration in ``folder``, or ``None``."""
    for file_name, runtime in SERVER_CONFIGS:
        path = os.path.join(folder, file_name)
        if os.path.isfile(path):
            return path, runtime
    return None


def lift_nested_folder(exp_dir):
    """An archive of the folder itself (not of its content): move the files up."""
    if _server_config(exp_dir):
        return
    for item in sorted(os.listdir(exp_dir)):
        subdir = os.path.join(exp_dir, item)
        if os.path.isdir(subdir) and _server_config(subdir):
            for nested in os.listdir(subdir):
                target = os.path.join(exp_dir, nested)
                if not os.path.exists(target):
                    shutil.move(os.path.join(subdir, nested), target)
            shutil.rmtree(subdir, ignore_errors=True)
            return


def platform_problem(exp_dir):
    """Why the platform of an uploaded experiment cannot be imported here, or ``None``.

    YSocial has no platform of its own: only what installed plugins provide can be
    imported. A folder without a readable server configuration is left to the caller.
    """
    found = _server_config(exp_dir)
    if not found:
        return None
    path, runtime = found
    try:
        with open(path, encoding="utf-8") as handle:
            platform = str(json.load(handle).get("platform_type") or "").strip()
    except (OSError, ValueError, AttributeError):
        return None
    if not platform:
        return _(
            "The experiment does not say which platform it belongs to, or its plugin "
            "is not installed. It cannot be imported."
        )
    if registry.get(platform) is None:
        return _(
            "Unknown platform '%(platform)s': no installed plugin provides it. "
            "Install the plugin, restart YSocial and upload the experiment again.",
            platform=platform,
        )
    provider = registry.for_simulator(platform, runtime)
    if provider is None or not provider.serves(runtime):
        return _(
            "No installed plugin runs %(runtime)s experiments of the platform "
            "'%(platform)s'. Install the plugin, restart YSocial and upload the "
            "experiment again.",
            runtime=runtime,
            platform=platform,
        )
    return None


def experiment_name(config):
    """Name stored in the server configuration (Standard or HPC), or ``None``."""
    for key in ("name", "experiment_name", "server_name", "namespace"):
        if config.get(key):
            return str(config[key])
    return None


def agent_name(agent):
    """Standard populations use ``name``, HPC populations ``username``."""
    return agent.get("name") or agent.get("username")


def _is_population(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("agents"), list):
        return False
    return all(isinstance(a, dict) and agent_name(a) for a in payload["agents"])


def population_files(exp_dir):
    """File names of the populations of a run folder, recognised by their content."""
    found = []
    for name in sorted(os.listdir(exp_dir)):
        # ad hoc agents belong to their own client, not to a population
        if not name.endswith(".json") or name.startswith(("client", "adhoc_")):
            continue
        try:
            with open(os.path.join(exp_dir, name), encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError):
            continue
        if _is_population(payload):
            found.append(name)
    return found


def client_files(exp_dir, population_name):
    """Client configurations of a population (``client_<client>-<population>.json``)."""
    files = sorted(
        f for f in os.listdir(exp_dir) if f.startswith("client") and f.endswith(".json")
    )
    exact = [f for f in files if f.endswith(f"-{population_name}.json")]
    return exact or [f for f in files if population_name in f]


def hpc_client_name(config, file_name, population_name):
    """The client name YSocial needs to find the configuration again at start."""
    if config.get("client_name") or config.get("name"):
        return str(config.get("client_name") or config.get("name"))
    suffix = f"-{population_name}.json"
    if file_name.startswith("client_") and file_name.endswith(suffix):
        return file_name[len("client_") : -len(suffix)]
    return "hpc_client"
