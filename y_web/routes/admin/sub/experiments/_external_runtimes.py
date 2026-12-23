"""Admin panel for managing external runtime repositories."""

from __future__ import annotations

import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from flask import flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required
from sqlalchemy import select

from y_web import db
from y_web.i18n import N_
from y_web.i18n import gettext as _
from y_web.platforms import registry
from y_web.platforms.discovery import provider_of_repo
from y_web.src.external_runtime import (
    ExternalRuntimeError,
    clone_runtime_repo,
    delete_runtime_repo,
    download_runtime_release,
    fetch_runtime_repo,
    get_grouped_runtime_status,
    get_runtime_status,
    host_git_available,
    install_runtime_branch_archive,
    install_runtime_dependencies,
    is_archive_install,
    load_plugins_index,
    log_external_runtime_action,
    plugin_metadata_for_runtime,
    read_external_runtime_logs,
    resolve_python_executable,
    runtime_spec,
    runtime_visible_to_user,
    supported_repos,
    update_runtime_repo,
    validate_runtime_repo,
)
from y_web.src.external_runtime.frontend_plugins import validate_frontend_suite
from y_web.src.external_runtime.manager import clear_remote_cache, release_is_newer
from y_web.src.models import Admin_users, Exps
from y_web.src.system.miscellanea import check_privileges

from ._blueprint import experiments

_MUTATING_ACTIONS = {
    "acquire",
    "download_release",
    "clone",
    "fetch",
    "update",
    "install",
    "validate",
    "delete",
    "enable",
    "disable",
    "sync",
}


# Plugins shown as ONE entry in the plugin list: a server and a client, each installed/updated/removed independently
# from the entry's page. Acting on the entry key itself (the list's Remove) applies to both (server first).
# A platform asks for it by declaring more than one runtime (``runtime_keys``): the members are those runtimes.
def _paired_entries() -> dict:
    out = {}
    # a catalog group that lists both a server and a client is a pair, even when the repositories are not installed yet
    # (the page is where they get installed); the platform's provider, when present, refines label and description
    groups: dict = {}
    for spec in supported_repos().values():
        groups.setdefault(spec.group, []).append(spec)
    for group, specs in groups.items():
        servers = [s.key for s in specs if s.key.endswith("_server")]
        clients = [s.key for s in specs if s.key.endswith("_client")]
        if servers and clients:
            out[group] = {
                "label": specs[0].group_label,
                "members": tuple(servers + clients),
                "description": "",
            }
    for provider in registry.all_providers():
        members = tuple(
            key for key in provider.runtime_keys if key in supported_repos()
        )
        if len(members) > 1:
            out[provider.key] = {
                "label": provider.label,
                "members": members,
                "description": provider.runtime_pair_description,
            }
    return out


def _pair_of_member() -> dict:
    return {m: k for k, v in _paired_entries().items() for m in v["members"]}


# The sections of the plugin list (presentation only: the groups of the specs keep driving the active-experiment checks).
# A platform goes to "Platforms" (to "Platforms (Legacy)" when it is a server+client pair); the other plugins are
# listed by key. A plugin that is in none (a community plugin, say) goes to "Other plugins", which is shown only when
# it has something in it.
_LIST_SECTIONS = (
    ("platforms", N_("Platforms"), ()),
    ("platforms_legacy", N_("Platforms (Legacy)"), ()),
    (
        "agent_plugins",
        N_("Agent Plugins"),
        ("agent_plugins", "agent_memory", "reactive_agents"),
    ),
    (
        "system_plugins",
        N_("System Plugins"),
        ("frontend_adds_on", "scenario_design", "training_modules"),
    ),
)
_OTHER_SECTION = ("other", N_("Other plugins"))
# actions that fetch or run a community plugin's code (need ``confirm_community=1``)
_COMMUNITY_CONFIRM_ACTIONS = frozenset(
    {"acquire", "download_release", "clone", "update", "install", "sync"}
)
_GITHUB_TOKEN_SESSION_KEY = "external_runtime_github_token"


def _require_admin_user():
    check_privileges(current_user.username)
    admin_user = db.session.scalars(
        select(Admin_users).filter_by(username=current_user.username)
    ).first()
    if admin_user is None or admin_user.role != "admin":
        flash(
            _("Only administrators can manage external runtime repositories."), "error"
        )
        return None
    return admin_user


def _providers_of_group(group_key: str) -> list:
    """The platforms whose repositories are in the plugin group ``group_key``."""
    found = []
    for spec in supported_repos().values():
        if spec.group != group_key:
            continue
        provider = provider_of_repo(spec)
        if provider is not None and provider not in found:
            found.append(provider)
    return found


def _group_runs(provider, exp) -> bool:
    """Whether an experiment runs on the runtime of ``provider``: its platform on a runtime it serves. Every
    platform has its own runtime, HPC ones too: being HPC does not make an experiment use another platform's.
    """
    simulator = getattr(exp, "simulator_type", None)
    return provider.key == exp.platform_type and provider.serves(simulator)


def _runtime_group_active_experiments(group_key: str) -> list[Exps]:
    """The running experiments that depend on the runtimes of a plugin group.

    Plugins that are not platforms (agent or frontend plugins) are UI or agent extensions, never tied to a running
    simulation, so mutating actions on them are never blocked by "active experiment" checks.
    """
    providers = _providers_of_group(group_key)
    if not providers:
        return []
    query = Exps.query.filter(Exps.is_remote == 0).filter(
        (Exps.running == 1) | (Exps.exp_status == "active")
    )
    return [e for e in query.all() if any(_group_runs(p, e) for p in providers)]


def _repo_active_experiments(spec, group_active: list | None = None) -> list:
    """The running experiments that use the repository ``spec``: those of its own runtime. A repository that
    registers no platform (a companion such as a client) counts for every running experiment of its group.
    """
    if group_active is None:
        group_active = _runtime_group_active_experiments(spec.group)
    provider = provider_of_repo(spec) if group_active else None
    if provider is None:
        return group_active
    return [e for e in group_active if _group_runs(provider, e)]


def _run_suite_schema_migration(repo_key: str) -> None:
    """After an installation, create the plugin's own tables (best effort)."""
    from flask import current_app

    from y_web.src.external_runtime.backend_plugins import (
        run_backend_plugin_schema_migrations,
    )

    outcome = run_backend_plugin_schema_migrations(current_app, [repo_key]).get(
        repo_key
    )
    if outcome and outcome.get("error"):
        flash(_("Schema migration failed: %(error)s", error=outcome["error"]), "error")


def _toggle_plugin(repo_key: str, spec, admin_user, enabled: bool):
    """Enable/disable an installed backend-settings suite (E6)."""
    from y_web.src.external_runtime.backend_plugins import (
        set_plugin_enabled,
        suite_restart_required,
    )

    if spec.group != "backend_settings" or not spec.path.exists():
        flash(_("Only installed backend plugins can be enabled or disabled."), "error")
        return _external_runtimes_response(
            repo_key=repo_key, status="error", message="Not supported."
        )
    set_plugin_enabled(repo_key, enabled, admin_user.username)
    if enabled and suite_restart_required(repo_key):
        flash(
            _(
                "%(label)s enabled. Restart required: its routes are loaded at startup.",
                label=spec.label,
            ),
            "warning",
        )
    else:
        flash(f"{spec.label} {'enabled' if enabled else 'disabled'}.", "success")
    return _external_runtimes_response(
        repo_key=repo_key,
        message=f"{spec.label} {'enabled' if enabled else 'disabled'}.",
    )


def _session_github_token() -> str | None:
    token = (session.get(_GITHUB_TOKEN_SESSION_KEY) or "").strip()
    return token or None


def _wants_json_response() -> bool:
    accept = (request.headers.get("Accept") or "").lower()
    requested_with = (request.headers.get("X-Requested-With") or "").lower()
    return "application/json" in accept or requested_with == "xmlhttprequest"


def _external_runtimes_response(
    *,
    repo_key: str | None = None,
    status: str = "ok",
    message: str = "",
    preserve_repo_key: bool = True,
):
    refresh_url = "/admin/external_runtimes"
    if repo_key and preserve_repo_key:
        refresh_url = f"{refresh_url}/{_pair_of_member().get(repo_key, repo_key)}"
    if _wants_json_response():
        payload = {
            "status": status,
            "message": message,
            "repo_key": repo_key or "",
            "redirect_url": refresh_url,
        }
        return jsonify(payload)
    return redirect(refresh_url)


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", (value or "").lower()).strip("_")
    return slug or "group"


def _named_by_catalog(spec) -> bool:
    """The name and the description of the spec are shown even when the installed repository still carries the old
    ones in its meta/info.json (a platform asks for it with ``catalog_names_win``)."""
    provider = provider_of_repo(spec)
    if provider is None:
        # the repository is not installed yet: no provider to ask, YSocial's own catalog names the built-in ones
        return spec.source == "builtin"
    return bool(provider.catalog_names_win)


def _decorate_repo(repo: dict, spec, plugins_index) -> dict:
    repo = dict(repo)
    plugin_metadata = plugin_metadata_for_runtime(spec, plugins_index)
    if plugin_metadata and _named_by_catalog(spec):
        plugin_metadata = {
            **plugin_metadata,
            "plugin_name": spec.label,
            "description": spec.description or plugin_metadata.get("description"),
        }
    if plugin_metadata:
        repo["label"] = plugin_metadata.get("plugin_name") or repo["label"]
        repo["plugin_metadata"] = plugin_metadata
        repo["plugin_name"] = plugin_metadata.get("plugin_name") or repo["label"]
        repo["plugin_category_label"] = (
            plugin_metadata.get("category") or repo["category_label"]
        )
        repo["plugin_group_label"] = plugin_metadata.get("group") or repo["group_label"]
        repo["plugin_description"] = (
            plugin_metadata.get("description") or repo.get("description") or ""
        )
        repo["plugin_authors"] = plugin_metadata.get("authors") or []
        repo["plugin_repository_url"] = (
            plugin_metadata.get("repository_url") or repo["repo_url"]
        )
    else:
        repo["plugin_name"] = repo["label"]
        repo["plugin_category_label"] = repo["category_label"]
        repo["plugin_group_label"] = repo["group_label"]
        repo["plugin_description"] = repo.get("description") or ""
        repo["plugin_authors"] = list(getattr(spec, "authors", ()) or ())
        repo["plugin_repository_url"] = repo["repo_url"]
    if repo.get("group") == "frontend_plugins" and repo.get("installed"):
        try:
            report = validate_frontend_suite(repo["key"])
            if report and report.get("modules"):
                from y_web.src.external_runtime.plugin_i18n import localize_manifest

                report = {
                    **report,
                    "modules": localize_manifest(repo["key"], report["modules"]),
                }
            repo["frontend_modules_report"] = report
        except Exception:
            repo["frontend_modules_report"] = None
    if repo.get("group") == "backend_settings":
        from y_web.src.external_runtime.backend_plugins import (
            plugin_enabled,
            suite_restart_required,
        )

        repo["plugin_togglable"] = bool(repo.get("installed"))
        repo["plugin_enabled"] = plugin_enabled(repo["key"])
        repo["restart_required"] = suite_restart_required(repo["key"])
    from y_web.platforms.discovery import platform_restart_required

    if platform_restart_required(repo["key"]):
        repo["restart_required"] = True
    return repo


def _visible_runtime_groups(
    admin_user, github_token: str | None, *, include_remote_metadata: bool
):
    plugins_index = load_plugins_index(refresh=True)
    all_groups = get_grouped_runtime_status(
        github_token=github_token,
        include_remote_metadata=include_remote_metadata,
        check_release_update=True,
    )
    visible_groups = []
    for group_info in all_groups:
        repos = []
        for repo in group_info["repos"]:
            spec = runtime_spec(repo["key"])
            if runtime_visible_to_user(spec, admin_user):
                repos.append(_decorate_repo(repo, spec, plugins_index))
        if repos:
            visible_groups.append(
                {
                    "group": group_info["group"],
                    "label": group_info["label"],
                    "repos": repos,
                }
            )
    return visible_groups


def _make_entry(key: str, repos: list[dict]) -> dict:
    """One row of the plugin list: a single repository, or a server+client pair."""
    paired = _paired_entries().get(key)
    installed = [bool(r.get("installed")) for r in repos]
    if all(installed):
        state, state_label = "installed", "Installed"
    elif any(installed):
        state, state_label = "partial", "Partially installed"
    else:
        state, state_label = "missing", "Not installed"
    first = repos[0]
    togglable = [r for r in repos if r.get("plugin_togglable")]
    from y_web.src.external_runtime.plugin_i18n import localize_text

    # the paired texts are declared with N_() above; translate them when shown
    paired_label = paired["label"] if paired else ""
    paired_description = paired["description"] if paired else ""
    description = (
        _(paired_description) if paired else (first.get("plugin_description") or "")
    )
    if not paired:
        description = localize_text(first["key"], description)
    category_text = first.get("plugin_category_label") or first.get("category_label")
    return {
        "key": key,
        "label": (
            _(paired_label) if paired else localize_text(first["key"], first["label"])
        ),
        "description": description,
        "category": _(category_text) if category_text else "",
        "paired": bool(paired),
        "members": repos,
        "state": state,
        "state_label": state_label,
        "any_exists": any(r.get("exists") for r in repos),
        "enabled": bool(togglable) and all(r.get("plugin_enabled") for r in togglable),
        "togglable": bool(togglable),
        "restart_required": any(r.get("restart_required") for r in repos),
        "trust": first.get("trust") or "official",
        "community": all((r.get("trust") or "official") == "community" for r in repos),
        "repo_url": (first.get("repo_url") or "").removesuffix(".git"),
        "versions": [
            {
                "label": r.get("label") if paired else "",
                "installed": r.get("installed_release_tag"),
                "latest": r.get("latest_release_tag"),
                "update": release_is_newer(
                    r.get("latest_release_tag"), r.get("installed_release_tag")
                ),
            }
            for r in repos
            if r.get("release_managed") and r.get("installed_release_tag")
        ],
    }


def _plugin_entries(grouped_status) -> list[dict]:
    """Flatten the grouped status into list entries, merging the paired plugins into one row."""
    by_key = {r["key"]: r for g in grouped_status for r in g["repos"]}
    entries, seen = [], set()
    for group_info in grouped_status:
        for repo in group_info["repos"]:
            pair_key = _pair_of_member().get(repo["key"])
            if pair_key:
                if pair_key in seen:
                    continue
                seen.add(pair_key)
                members = [
                    by_key[m]
                    for m in _paired_entries()[pair_key]["members"]
                    if m in by_key
                ]
                entries.append(_make_entry(pair_key, members))
            else:
                entries.append(_make_entry(repo["key"], [repo]))
    return entries


def _plugin_sections(entries: list[dict]) -> list[dict]:
    """The list entries grouped in the sections of ``_LIST_SECTIONS``; empty sections are left out."""
    by_key = {e["key"]: e for e in entries}
    placed: set[str] = set()
    sections = []
    platform_rows = {"platforms": [], "platforms_legacy": []}
    for entry in entries:
        if entry.get("paired"):
            platform_rows["platforms_legacy"].append(entry["key"])
            continue
        members = entry.get("members") or [{"key": entry["key"]}]
        category = members[0].get("category")
        if category is None:
            try:
                category = runtime_spec(members[0]["key"]).category
            except KeyError:
                continue
        if category == "simulation_runtimes":
            platform_rows["platforms"].append(entry["key"])
    for key, label, members in _LIST_SECTIONS:
        members = tuple(platform_rows.get(key, ())) + tuple(members)
        rows = [by_key[m] for m in members if m in by_key]
        placed.update(e["key"] for e in rows)
        if rows:
            sections.append({"key": key, "label": _(label), "entries": rows})
    rest = [e for e in entries if e["key"] not in placed]
    if rest:
        sections.append(
            {"key": _OTHER_SECTION[0], "label": _(_OTHER_SECTION[1]), "entries": rest}
        )
    return sections


@experiments.route("/admin/external_runtimes")
@login_required
def external_runtimes():
    admin_user = _require_admin_user()
    if admin_user is None:
        return _external_runtimes_response(status="error", message="Unauthorized")

    grouped_status = _visible_runtime_groups(
        admin_user, _session_github_token(), include_remote_metadata=False
    )
    entries = _plugin_entries(grouped_status)
    return render_template(
        "admin/external_runtimes.html",
        plugin_entries=entries,
        plugin_sections=_plugin_sections(entries),
    )


@experiments.route("/admin/external_runtimes/<entry_key>")
@login_required
def external_runtime_detail(entry_key: str):
    """Dedicated page to install, update or remove one plugin (or one server+client pair)."""
    admin_user = _require_admin_user()
    if admin_user is None:
        return redirect(url_for("experiments.settings"))

    member_keys = (
        _paired_entries()[entry_key]["members"]
        if entry_key in _paired_entries()
        else (entry_key,)
    )
    github_token = _session_github_token()
    plugins_index = load_plugins_index(refresh=True)
    repos = []
    specs = {}
    for key in member_keys:
        try:
            spec = runtime_spec(key)
        except KeyError:
            flash(_("Unknown external runtime repository."), "error")
            return redirect(url_for("experiments.external_runtimes"))
        if not runtime_visible_to_user(spec, admin_user):
            flash(_("You do not have visibility on this plugin repository."), "error")
            return redirect(url_for("experiments.external_runtimes"))
        specs[key] = spec
    # server and client of a pair are independent: query GitHub for both at once
    with ThreadPoolExecutor(max_workers=max(1, len(specs))) as pool:
        futures = {
            key: pool.submit(
                get_runtime_status,
                key,
                github_token=github_token,
                include_remote_metadata=True,
            )
            for key in specs
        }
        for key, future in futures.items():
            repos.append(
                _decorate_repo(future.result().to_dict(), specs[key], plugins_index)
            )

    entry = _make_entry(entry_key, repos)
    branch_sets = [set(r.get("available_branches") or []) for r in repos]
    common_branches = sorted(set.intersection(*branch_sets)) if branch_sets else []
    default_branch = repos[0].get("current_branch") or repos[0].get("default_branch")
    if repos[0].get("available_releases") and not entry["paired"]:
        releases = repos[0]["available_releases"]
    else:
        releases = []
    from y_web.src.external_runtime.readme_banner import find_banner

    banners = []
    for repo in repos:
        # an installed plugin gives its own file; one that is not installed is asked to GitHub when the image is opened
        path = repo.get("path")
        found = True if not path or not Path(path).exists() else find_banner(path)
        banners.append(
            {
                "label": repo["label"],
                "repo_url": (repo.get("repo_url") or "").removesuffix(".git"),
                "github_repo": repo.get("github_repo") or "",
                "image_url": (
                    url_for("experiments.external_runtime_banner", repo_key=repo["key"])
                    if found
                    else ""
                ),
                "alt": repo["label"],
            }
        )
    logs = []
    for key in member_keys:
        logs.extend(read_external_runtime_logs(limit=30, repo_key=key))
    logs.sort(key=lambda e: str(e.get("timestamp") or ""), reverse=True)
    group_active = _runtime_group_active_experiments(repos[0]["group"])
    active = []
    for repo in repos:
        repo["active_experiments"] = (
            _repo_active_experiments(runtime_spec(repo["key"]), group_active)
            if group_active
            else []
        )
        active += [e for e in repo["active_experiments"] if e not in active]
    return render_template(
        "admin/external_runtime_detail.html",
        entry=entry,
        banners=banners,
        common_branches=common_branches,
        default_branch=default_branch,
        releases=releases,
        latest_release_tag=repos[0].get("latest_release_tag"),
        releases_enabled=all(r.get("releases_enabled") for r in repos),
        release_error=next(
            (r.get("release_error") for r in repos if r.get("release_error")), None
        ),
        runtime_logs=logs[:40],
        active_experiments=active,
        github_session_authenticated=bool(github_token),
        current_python_executable=resolve_python_executable(),
        host_git_available=host_git_available(),
    )


@experiments.route("/admin/external_runtimes/<repo_key>/banner")
@login_required
def external_runtime_banner(repo_key: str):
    """The header image of the README of an installed plugin (nothing in the address chooses the file)."""
    from flask import abort, current_app, send_file

    from y_web.src.external_runtime.readme_banner import find_banner

    admin_user = _require_admin_user()
    if admin_user is None:
        abort(403)
    try:
        spec = runtime_spec(repo_key)
    except KeyError:
        abort(404)
    if not runtime_visible_to_user(spec, admin_user):
        abort(403)
    if spec.path.exists():
        # installed: the image of the local README, never GitHub
        found = find_banner(spec.path)
        if found is None:
            abort(404)
        response = send_file(found[0], max_age=300)
    else:
        from y_web.src.external_runtime.readme_banner import fetch_remote_banner

        remote = fetch_remote_banner(spec, _session_github_token())
        if remote is None:
            abort(404)
        response = current_app.response_class(remote[0], mimetype=remote[1])
        response.headers["Cache-Control"] = "private, max-age=300"
    # an SVG of a plugin must not run anything, even if it is opened on its own
    response.headers["Content-Security-Policy"] = (
        "sandbox; default-src 'none'; style-src 'unsafe-inline'"
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@experiments.route("/admin/external_runtimes/github_session", methods=["POST"])
@login_required
def external_runtime_github_session():
    admin_user = _require_admin_user()
    if admin_user is None:
        return _external_runtimes_response(status="error", message="Unauthorized")

    action = (request.form.get("github_session_action") or "").strip().lower()
    if action == "connect":
        token = (request.form.get("github_token") or "").strip()
        if not token:
            flash(_("Provide a GitHub token before connecting."), "error")
        else:
            session[_GITHUB_TOKEN_SESSION_KEY] = token
            flash(_("GitHub session enabled for plugin release access."), "success")
    elif action == "disconnect":
        session.pop(_GITHUB_TOKEN_SESSION_KEY, None)
        flash(_("GitHub session cleared."), "success")
    else:
        flash(_("Unsupported GitHub session action."), "error")

    target = (request.form.get("next") or "").strip()
    if target.startswith("/admin/external_runtimes") and not target.startswith("//"):
        return redirect(target)
    return _external_runtimes_response(message="GitHub session updated.")


@experiments.route("/admin/external_runtimes/<repo_key>/<action>", methods=["POST"])
@login_required
def external_runtime_action(repo_key: str, action: str):
    """Run an action on one repository, or on every member of a paired entry (server first)."""
    pair = _paired_entries().get(repo_key)
    if not pair:
        return _external_runtime_action_single(repo_key, action)
    if action in {"enable", "disable"}:
        return _external_runtime_action_single(pair["members"][0], action)
    # removing goes client first, everything else server first
    members = pair["members"][::-1] if action == "delete" else pair["members"]
    response = None
    for member in members:
        before = _flashed_errors()
        response = _external_runtime_action_single(member, action)
        if _flashed_errors() > before:
            break  # do not install a client next to a server that failed
    return response


def _flashed_errors() -> int:
    return sum(1 for category, _ in session.get("_flashes", []) if category == "error")


def _is_archive_runtime(spec) -> bool:
    """True when ``spec`` is installed from a branch archive (never raises)."""
    try:
        return is_archive_install(Path(spec.path))
    except Exception:
        return False


def _external_runtime_action_single(repo_key: str, action: str):
    admin_user = _require_admin_user()
    if admin_user is None:
        return _external_runtimes_response(
            repo_key=repo_key, status="error", message="Unauthorized"
        )

    if action not in _MUTATING_ACTIONS:
        flash(_("Unsupported runtime action."), "error")
        return _external_runtimes_response(
            repo_key=repo_key, status="error", message="Unsupported runtime action."
        )

    try:
        spec = runtime_spec(repo_key)
    except KeyError:
        flash(_("Unknown external runtime repository."), "error")
        return _external_runtimes_response(
            repo_key=repo_key,
            status="error",
            message="Unknown external runtime repository.",
        )

    if not runtime_visible_to_user(spec, admin_user):
        flash(_("You do not have visibility on this plugin repository."), "error")
        return _external_runtimes_response(
            repo_key=repo_key, status="error", message="Not visible."
        )

    if action in {"enable", "disable"}:
        return _toggle_plugin(repo_key, spec, admin_user, action == "enable")

    if (
        getattr(spec, "trust", "official") == "community"
        and action in _COMMUNITY_CONFIRM_ACTIONS
        and request.form.get("confirm_community") != "1"
    ):
        message = _(
            "Plugins from the community registry need an explicit confirmation before they are installed or updated."
        )
        flash(message, "error")
        return _external_runtimes_response(
            repo_key=repo_key, status="error", message=message
        )

    github_token = _session_github_token()
    branch = (request.form.get("branch") or spec.default_branch).strip()
    release_tag = (request.form.get("release_tag") or "").strip() or None
    install_source = (request.form.get("install_source") or "release").strip().lower()
    git_available = host_git_available()
    archive_flow = install_source == "archive" or _is_archive_runtime(spec)
    if action in {
        "acquire",
        "download_release",
        "clone",
        "fetch",
        "update",
        "install",
        "sync",
    }:
        active_experiments = _repo_active_experiments(spec)
        if active_experiments:
            names = ", ".join(exp.exp_name for exp in active_experiments[:3])
            extra = (
                ""
                if len(active_experiments) <= 3
                else f" and {len(active_experiments) - 3} more"
            )
            flash(
                _(
                    "Stop active %(lower)s experiments before modifying %(label)s: %(names)s%(extra)s.",
                    lower=spec.group_label.lower(),
                    label=spec.label,
                    names=names,
                    extra=extra,
                ),
                "error",
            )
            return _external_runtimes_response(
                repo_key=repo_key,
                status="error",
                message=f"Stop active {spec.group_label.lower()} experiments before modifying {spec.label}.",
            )
    sync = action == "sync"
    if sync:
        # "Install / Update" of the detail page: pick the concrete step for this repository.
        wants_git = install_source == "git"
        exists = spec.path.exists() or spec.path.is_symlink()
        if exists and spec.path.is_symlink():
            flash(
                _(
                    "%(label)s is a symlinked development checkout: update it from its own repository.",
                    label=spec.label,
                ),
                "error",
            )
            return _external_runtimes_response(
                repo_key=repo_key, status="error", message="Symlinked checkout."
            )
        is_git = exists and (spec.path / ".git").exists()
        wants_archive = install_source == "archive"
        if not exists:
            action = "acquire"
        elif is_git and wants_git:
            action = "update"
        elif wants_archive and _is_archive_runtime(spec):
            action = "update"  # re-downloads the branch when its head moved
        else:
            action = "reinstall"
        if (
            wants_git or (action == "update" and not wants_archive)
        ) and not git_available:
            flash(
                _(
                    "Git is not available on this host. Use the release source for %(label)s.",
                    label=spec.label,
                ),
                "error",
            )
            return _external_runtimes_response(
                repo_key=repo_key, status="error", message="Git is not available."
            )
    if (
        action in {"clone", "fetch", "update"}
        and not git_available
        and not archive_flow
    ):
        flash(
            _(
                "Git is not available on this host. Use the release install flow for %(label)s.",
                label=spec.label,
            ),
            "error",
        )
        return _external_runtimes_response(
            repo_key=repo_key,
            status="error",
            message=f"Git is not available on this host for {spec.label}.",
        )
    if action == "install" and not git_available and not spec.path.exists():
        flash(
            _(
                "Git is not available on this host. Install %(label)s from a GitHub release first.",
                label=spec.label,
            ),
            "error",
        )
        return _external_runtimes_response(
            repo_key=repo_key,
            status="error",
            message=f"Git is not available on this host for {spec.label}.",
        )

    try:
        installed_now = False
        if action == "reinstall":
            # the installed copy came from another source: replace it (dependencies and validation follow)
            delete_runtime_repo(repo_key, admin_user.username)
            action = "acquire"
        if action == "acquire":
            if install_source == "git":
                clone_runtime_repo(
                    repo_key, branch, admin_user.username, github_token=github_token
                )
                flash(
                    _(
                        "Cloned %(label)s on branch %(branch)s.",
                        label=spec.label,
                        branch=branch,
                    ),
                    "success",
                )
                installed_now = True
            elif install_source == "archive":
                install_runtime_branch_archive(
                    repo_key, branch, admin_user.username, github_token=github_token
                )
                flash(
                    _(
                        "Installed %(label)s from the archive of branch %(branch)s.",
                        label=spec.label,
                        branch=branch,
                    ),
                    "success",
                )
                installed_now = True
            else:
                download_runtime_release(
                    repo_key,
                    release_tag,
                    admin_user.username,
                    github_token=github_token,
                )
                flash(
                    _(
                        "Installed %(label)s from GitHub release %(release_tag)s.",
                        label=spec.label,
                        release_tag=release_tag or "latest available release",
                    ),
                    "success",
                )
                installed_now = True
        elif action == "download_release":
            download_runtime_release(
                repo_key,
                release_tag,
                admin_user.username,
                github_token=github_token,
            )
            flash(
                _(
                    "Installed %(label)s from GitHub release %(release_tag)s.",
                    label=spec.label,
                    release_tag=release_tag or "latest available release",
                ),
                "success",
            )
            installed_now = True
        elif action == "clone":
            clone_runtime_repo(
                repo_key, branch, admin_user.username, github_token=github_token
            )
            flash(
                _(
                    "Cloned %(label)s on branch %(branch)s.",
                    label=spec.label,
                    branch=branch,
                ),
                "success",
            )
            installed_now = True
        elif action == "fetch":
            fetch_runtime_repo(
                repo_key, branch, admin_user.username, github_token=github_token
            )
            flash(
                _(
                    "Fetched %(label)s from branch %(branch)s.",
                    label=spec.label,
                    branch=branch,
                ),
                "success",
            )
        elif action == "update":
            update_runtime_repo(
                repo_key, branch, admin_user.username, github_token=github_token
            )
            flash(
                _(
                    "Updated %(label)s to branch %(branch)s.",
                    label=spec.label,
                    branch=branch,
                ),
                "success",
            )
            if sync:
                installed_now = (
                    True  # an update also refreshes dependencies, validation and schema
                )
        elif action == "install":
            install_runtime_dependencies(repo_key, admin_user.username)
            flash(
                _("Installed dependencies for %(label)s.", label=spec.label), "success"
            )
        elif action == "validate":
            validate_runtime_repo(repo_key, admin_user.username)
            flash(_("Validated %(label)s.", label=spec.label), "success")
        elif action == "delete":
            delete_runtime_repo(repo_key, admin_user.username)
            flash(_("Deleted %(label)s.", label=spec.label), "success")

        if installed_now:
            install_runtime_dependencies(repo_key, admin_user.username)
            flash(
                _("Installed dependencies for %(label)s.", label=spec.label), "success"
            )
            validate_runtime_repo(repo_key, admin_user.username)
            flash(_("Validated %(label)s.", label=spec.label), "success")
            _run_suite_schema_migration(repo_key)
            from y_web.platforms.discovery import platform_restart_required
            from y_web.src.external_runtime.backend_plugins import (
                suite_restart_required,
            )

            if suite_restart_required(repo_key) or platform_restart_required(repo_key):
                flash(
                    _(
                        "Restart required: %(label)s routes are loaded at startup.",
                        label=spec.label,
                    ),
                    "warning",
                )
    except ExternalRuntimeError as exc:
        log_external_runtime_action(
            repo_key,
            action,
            admin_user.username,
            release_tag or branch,
            False,
            str(exc),
        )
        flash(str(exc), "error")

    clear_remote_cache()  # heads/releases may have changed after an install or update
    return _external_runtimes_response(
        repo_key=repo_key,
        message=f"{spec.label} action completed.",
        preserve_repo_key=(action != "delete"),
    )


@experiments.route("/admin/external_runtimes/<repo_key>/logs")
@login_required
def external_runtime_logs(repo_key: str):
    admin_user = _require_admin_user()
    if admin_user is None:
        return redirect(url_for("experiments.settings"))

    try:
        spec = runtime_spec(repo_key)
    except KeyError:
        flash(_("Unknown external runtime repository."), "error")
        return redirect(url_for("experiments.external_runtimes"))

    if not runtime_visible_to_user(spec, admin_user):
        flash(_("You do not have visibility on this plugin repository."), "error")
        return redirect(url_for("experiments.external_runtimes"))

    return render_template(
        "admin/external_runtime_logs.html",
        runtime_repo=spec,
        runtime_logs=read_external_runtime_logs(limit=250, repo_key=repo_key),
    )
