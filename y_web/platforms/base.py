"""Contract between the core and a simulation platform.

The core never compares ``Exps.platform_type`` with a platform name: it asks the provider registered for that
type (:mod:`y_web.platforms.registry`). A provider answers for one platform and every answer has a default here,
so a provider only states what is specific to its platform.

The built-in providers live in :mod:`y_web.platforms.builtin`; the plan is that each platform repository ships
its own (see ``docs/platform-decoupling`` in the project).
"""

from __future__ import annotations

import importlib
import os
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Tuple

from y_web.i18n import N_

DEFAULT_ICON = "layers"
STANDARD = "Standard"
HPC = "HPC"


@dataclass(frozen=True)
class CreationRules:
    """What a new experiment of a platform and simulator type must respect."""

    #: settings the platform fixes whatever the form says (``opinion_dynamics_enabled``, ``redis_enabled``, ...)
    forced: Mapping[str, Any] = field(default_factory=dict)
    #: translated refusal of a remote experiment, ``None`` when remote is allowed
    remote_error: Optional[str] = None
    #: who makes the database of the experiment: ``"server"`` (YSocial prepares it, SQLite or PostgreSQL), ``"own"``
    #: (the runtime creates its own SQLite database on first start) or ``"none"``
    database: str = "none"
    #: whether the empty server database shipped with YSocial is copied into a new experiment
    copies_clean_database: bool = False
    #: log line written when the application uses PostgreSQL but the experiment cannot
    sqlite_only_note: Optional[str] = None


class PlatformConfigError(ValueError):
    """The settings of a new experiment are refused by its platform; the message is translated and shown as is."""


class FormSectionError(ValueError):
    """An optional platform section of a population or agent form holds a value that is not valid.

    The message is shown to the administrator as it is (already translated).
    """


@dataclass(frozen=True)
class ServerConfigRequest:
    """Everything a platform may need to write the server configuration of a new HPC experiment."""

    exp_name: str
    db_type: str
    db_uri: str
    data_path: str
    db_config_dict: Optional[Mapping[str, Any]]
    is_remote: int
    seed: Optional[str]
    topics: List[str]
    toxicity_annotation: bool
    sentiment_annotation: bool
    emotion_annotation: bool
    opinion_dynamics_enabled: bool
    perspective_api: Optional[str]
    redis_enabled: bool
    redis_host: Any
    redis_port: Any
    redis_password: Any
    redis_sliding_window_days: int


class HpcClientForm(SimpleNamespace):
    """The values of the form that creates an HPC client, as the creation route holds them.

    The attributes are the names the route gives them (``days``, ``profiles``, ``hourly_activity``,
    ``memory_enabled``, ``probability_of_follow_back``, ...); ``form_data`` is the submitted form and ``exp`` the
    experiment. A platform reads what it needs and never changes them.
    """


@dataclass(frozen=True)
class FederationTraits:
    """What the World Simulation (federation) needs to know about a platform; a platform that has none cannot be a member.

    The paths and queries are those of the platform's own pages and server database. ``simulators`` lists the runtimes
    the platform can federate on; a provider that does not serve a runtime leaves it out.
    """

    #: name of the icon of the platform in the Material Design Icons set (``mdi-...``)
    mdi_icon: str = "mdi-web"
    #: kind of content in ``federation_ref`` / ``source_ref`` (``post``, ``photo``, ``message``); ``None``: no content card
    local_kind: Optional[str] = None
    #: query ``(id, author name, author id)`` of the contents whose ids replace ``{q}``
    author_sql: Optional[str] = None
    #: page of a content (``{exp}``, ``{id}``, ``{author}``); ``None``: the content has no page of its own
    content_path: Optional[str] = None
    #: page of an account (``{exp}``, ``{account}``)
    profile_path: Optional[str] = None
    #: query ``(id, username)`` of one account (``?`` is its id)
    account_sql: Optional[str] = None
    #: query ``(id)`` of the accounts whose name matches ``LIKE ?`` (``ESCAPE '\\'``, ``LIMIT ?``); ``None``: the usual
    #: ``user_mgmt`` table
    account_search_sql: Optional[str] = None
    #: longest text the platform accepts (characters)
    text_limit: int = 280
    #: a content needs a title: a text written as a single line gets its first sentence as the title line
    title_line: bool = False
    #: events the agent can decide with its LLM when it cross-posts (``publish``, ``interaction``)
    decision_triggers: Tuple[str, ...] = ()
    #: runtimes the platform can federate on
    simulators: Tuple[str, ...] = (STANDARD, HPC)
    #: key of the member section of ``federation.json`` that switches topic migration in this runtime (``None``: the
    #: runtime migrates topics by default and has no switch)
    topic_migration_key: Optional[str] = None
    #: the key is written even when migration is on (the runtime's default is off, or it does not say)
    topic_migration_always: bool = True


class HumanGatewayError(RuntimeError):
    """A human gateway refused or could not be reached; ``code`` is ``gateway_unavailable`` or ``gateway_refused``."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class GatewayPaths:
    """Where the experiment of a platform keeps what its runtime script needs (offline gateway requests)."""

    folder: Any
    server_config: Any = None
    database: Any = None


@dataclass(frozen=True)
class GatewayLaunch:
    """What a runtime needs to start its human gateway process (``HumanGatewayTraits.start_process``)."""

    folder: Any
    repo_dir: str
    python: str
    token: str
    server_url: str
    token_file: Any
    port: int
    popen_kwargs: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FrontendSetting:
    """One per-experiment setting of the participant frontend that a platform owns.

    The core keeps the settings every platform has (``y_web.src.experiment.frontend_defaults``); a platform declares
    its own here: the key, its default (the type of the default is the type of the value), the values a text setting
    accepts (``choices``: ``{"name", "label"}`` with a translatable label), the range of a number and the length of a
    text. The platform's own boxes of the settings page (the ``frontend_settings_boxes`` and ``frontend_settings_feed``
    slots) show and edit them.
    """

    key: str
    default: Any
    choices: Tuple[Mapping[str, str], ...] = ()
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    max_length: Optional[int] = None
    strip: bool = False


@dataclass(frozen=True)
class FieldGroup:
    """A group of the custom fields of an agent that a platform reads, as the population statistics and the agent page show it.

    ``prefixes`` are the key prefixes of the custom features that belong to the group (the name of the field is the
    rest of the key; the longest prefix wins, across the platforms); ``extension_fields`` maps the names of the
    ``Agent_Ext`` fields of the group to their readable label; ``labels`` names the fields of the group, ``blobs``
    the ones that hold a list of which the count is shown; ``unit`` draws the values in 0..1 as a bar; ``weight``
    orders the groups of the page.
    """

    id: str
    title: Any
    badge: Optional[str] = None
    prefixes: Tuple[str, ...] = ()
    extension_fields: Mapping[str, Any] = field(default_factory=dict)
    labels: Mapping[str, Any] = field(default_factory=dict)
    blobs: Mapping[str, Any] = field(default_factory=dict)
    unit: bool = False
    weight: int = 0


@dataclass(frozen=True)
class HumanRecsysTraits:
    """The recommender systems of the people who use the platform's own frontend (the code lives in the platform).

    ``normalize`` turns what the interface or the database stores into a canonical mode name; ``is_supported`` says
    whether the platform implements it; ``describe`` returns the (translatable) explanation shown to participants, or
    ``None``. ``suggested_posts(uid, mode, page, per_page, follower_ratio, exp_engine, fb_settings)`` ranks the feed
    (``None``: the platform has no content ranking of its own), ``suggested_users(username, pages=False)`` proposes
    people or pages to follow and ``on_interaction(exp_id, exp_user, post_id, interaction_type)`` lets a mode learn
    from what the person does.
    """

    normalize: Callable[[Any], str]
    is_supported: Callable[[Any], bool]
    describe: Callable[[str], Optional[str]]
    suggested_posts: Optional[Callable[..., Any]] = None
    suggested_users: Optional[Callable[..., Any]] = None
    on_interaction: Optional[Callable[..., None]] = None


@dataclass(frozen=True)
class HumanGatewayTraits:
    """How a person of a World Simulation gets an account on a platform and acts there (the runtime's human gateway).

    The core owns the transport (loopback HTTP with a token, the runtime script when no server answers, the gateway
    process); the platform says what its gateway looks like. ``enrol`` replaces all of it for a platform whose
    accounts are made by its own library or by the person later.
    """

    #: repository (under ``external/``) that holds the runtime and its gateway script
    repo: str = ""
    #: header that carries the token, and the routes of the gateway
    token_header: str = ""
    ensure_path: str = ""
    actions_path: str = ""
    #: the runtime's script for a request when no gateway answers
    script: str = "run_offline_gateway.py"
    #: ``False``: the runtime has no HTTP surface, every request goes through ``script``
    http: bool = True
    #: the token lives in the server configuration (the gateway is part of the server) instead of a process of its own
    token_in_server_config: bool = False
    #: the key of the person in the runtime (``{user_id}``)
    key_template: str = "u{user_id}"
    #: ``(key, username, human_id, language) -> body`` of the account request
    ensure_body: Optional[Callable[..., dict]] = None
    #: ``(account_id, username, key, actions) -> (path, body)`` of the request that carries actions
    actions_request: Optional[Callable[..., Any]] = None
    #: ``(GatewayPaths, body) -> (argv, request)`` of the runtime script, for the account and for the actions
    offline_ensure: Optional[Callable[..., Any]] = None
    offline_actions: Optional[Callable[..., Any]] = None
    #: ``(folder, repo_dir, python, token, server_url, token_file) -> (process, state or None)``: starts the gateway
    #: process of a runtime that has one; ``state`` is written to ``human_gateway.json`` when the process does not
    start_process: Optional[Callable[..., Any]] = None
    #: ``(exp, user, human_id, paths, session, offline) -> (account id, created)``: the platform makes the account itself;
    #: raises ``HumanGatewayError``
    enrol: Optional[Callable[..., Any]] = None
    #: ``(text, targets, post_id=None, community=None) -> action`` of a post or share of the person with ``crosspost_to``
    #: (``None``: the platform takes no action from the composer)
    build_action: Optional[Callable[..., Optional[dict]]] = None
    #: ``(exp, slug, session) -> community name or None``: the community the composer chose, as the server knows it
    community_of: Optional[Callable[..., Optional[str]]] = None


@dataclass(frozen=True)
class StandardRuntime:
    """The Flask server/client pair that runs a platform in ``Standard`` mode (outside the HPC runtime)."""

    #: repository of the server and of the client under ``external/``
    server_repo: str
    client_repo: str
    #: module the client's ``FakeAgent`` is imported from
    fake_agent_module: str
    #: whether the client is started with a log file
    client_takes_log_file: bool = False
    #: whether agents have activity profiles (backfilled in old agent files, pages post while their profile is on)
    activity_profiles: bool = False
    #: entry script of the server, in the root of its repository (started with ``-c <configuration>``)
    server_script: str = ""
    #: module of the server that exposes the Flask ``app`` the server process runs
    server_app_module: str = ""
    #: class of the client the client process runs, as ``module:Class``
    client_class_path: str = ""
    #: module of the client that takes part in a World Simulation (``None``: the client has none)
    client_federation_module: Optional[str] = None

    def __post_init__(self) -> None:
        # ``PLATFORM_API`` 1.6: a platform declares these; an empty one keeps the old behaviour for now
        from y_web import legacy_names as legacy

        for name, value in (
            ("server_script", legacy.SERVER_SCRIPT),
            ("server_app_module", legacy.SERVER_APP_MODULE),
            ("client_class_path", legacy.CLIENT_CLASS_PATH),
        ):
            if not getattr(self, name):
                warnings.warn(
                    f"StandardRuntime.{name} is not declared: using {value!r}, which the platform API 2.0 will not do",
                    DeprecationWarning,
                    stacklevel=3,
                )
                object.__setattr__(self, name, value)


#: frontend settings every platform that does not offer all of them honours
COMMON_FRONTEND_CAPABILITIES = frozenset(
    {
        "interaction_post",
        "interaction_comment",
        "interaction_like",
        "show_post_time",
        "posts_per_page",
        # the interface language is resolved for every platform (y_web.i18n)
        "language",
        "language_switch_allowed",
    }
)


class PlatformProvider:
    """One simulation platform, as the core sees it."""

    #: value of ``Exps.platform_type``
    key: str = ""
    #: identity of the repository the provider comes from; empty means the same as ``key``. Several repositories can
    #: provide one platform ``key`` (a Standard and an HPC runtime of microblogging, say), each under its own ``id``
    id: str = ""
    #: World Simulation traits (``None``: the platform does not take part in one)
    federation_traits: Optional[FederationTraits] = None
    #: name of the runtime's server (shown on the settings pages that talk about it), e.g. its repository
    server_label: str = ""
    #: file of the experiment folder that holds the runtime's server configuration (``None``: ``server_config.json`` on
    #: HPC and ``config_server.json`` otherwise)
    server_config_name: Optional[str] = None
    #: name shown for the platform on the memory embedding page when the runtime is HPC (``None``: ``HPC``)
    embedding_label: Optional[str] = None
    #: the clients read the feed assignment when they start: a running experiment must restart them to use a new one
    feeds_read_at_client_start: bool = False
    #: sets of repository keys (``external_runtime``), any one of which makes the platform count as installed on the agent
    #: resources page (``()``: the platform has no tag there)
    #: how the platform is launched on the HPC/Ray path: the fields of ``y_web.src.hpc.platforms.HpcPlatform``
    #: (``runtime_repo`` is required); ``None`` = the platform has no HPC runtime
    hpc_launch: Optional[Dict[str, Any]] = None
    #: the client writes its progress records to ``<client>_execution.log`` (no ``<client>`` log of its own)
    progress_in_execution_log: bool = False
    #: a population may carry dedicated custom fields of this platform (``carries_population_fields``)
    has_population_fields: bool = False
    #: usernames of generated agents are lower-case slugs (``[a-z0-9_]``); the value is the name used when nothing is left
    slug_username_fallback: Optional[str] = None
    #: posts are titled, timed threads: an object with ``display_time(created_at, day, hour)``, ``article(article)``,
    #: ``community(article_preview, topics)``, ``split_title(text)`` and ``origin_community(post_id)`` (see a threaded platform)
    threads: Optional[Any] = None
    tag_runtime_sets: Tuple[Tuple[str, ...], ...] = ()
    #: repository keys (``external_runtime``) that must be installed for the platform to be offered as a new experiment
    runtime_keys: Tuple[str, ...] = ()
    #: name under which ``runtime_keys`` are reported in the ``available`` mapping (default: the platform key)
    availability_key: str = ""
    #: a platform whose runtime is one server and one client lists them as ONE plugin entry (``runtime_keys`` are the
    #: members, in order); this is the text of that entry, declared with N_()
    runtime_pair_description: str = ""
    #: other texts of this platform's plugin catalogue entries (declared with N_()) that the core catalogue translates
    catalog_texts: Tuple[str, ...] = ()
    #: the pages of the agents dashboard (page builder) work with this platform's runtime
    page_resources: bool = False
    #: the plugin list shows the name and description of the catalog entry, not those of the repository's own metadata
    catalog_names_win: bool = False
    #: the experiment page shows the memory embedding settings of the platform
    embedding_in_details: bool = False
    #: the experiment page shows the avatar mode and the threaded-style embedding settings
    avatar_settings_page: bool = False
    #: plugin agents can act on the platform (they write to the Standard server's ``post`` and ``user_mgmt`` tables)
    plugin_agents: bool = False
    #: the platform has the stress/reward settings page, and its experiment form carries the setting
    stress_reward_page: bool = False
    stress_reward_in_form: bool = False
    #: old runs wrote client metrics to a shared ``agent_execution.log``: the log pages fall back to it
    legacy_shared_client_log: bool = False
    #: the recommender catalogue of the platform's clients adds the Standard one to its own
    recsys_includes_standard: bool = False
    #: tags (the ``enabled`` column of the catalogue) the platform's experiments list besides the ones of their
    #: runtime. A recommender tagged with a platform's own tag is offered to that platform only, never to the other
    #: platforms that run on the same runtime
    recsys_extra_modes: Tuple[str, ...] = ()
    #: human gateway of the platform's runtime (``None``: a person cannot be enrolled in it)
    human_gateway: Optional[HumanGatewayTraits] = None
    #: recommender systems of the people who use the platform's frontend (``None``: it has none)
    human_recsys: Optional[HumanRecsysTraits] = None
    #: recommenders the platform adds to the catalogue of the selectors (see ``recsys_catalog.ensure_catalog``)
    recsys_catalog: Tuple[Mapping[str, Any], ...] = ()
    #: the settings of the participant frontend the platform owns (``FrontendSetting``)
    frontend_settings: Tuple[FrontendSetting, ...] = ()
    #: runtimes (``STANDARD``, ``HPC``) the provider serves; ``None`` means every runtime. Providers of one ``key``
    #: must serve disjoint sets
    simulator_types: Optional[Tuple[str, ...]] = None
    #: display name (marked for translation, shown through ``gettext``)
    label: str = N_("Other")
    #: icon name of the feather set used by the menus
    icon: str = DEFAULT_ICON
    #: position in menus; platforms with the same order are sorted by key
    order: int = 1000
    #: whether the clients are created by the generic HPC route (the platform page only posts to it)
    generic_hpc_client_creation: bool = True
    #: text of the platform's entry in the new-experiment menu, declared with N_() (default: ``label``)
    menu_label: str = ""
    #: text of the platform badge where it is not the label (a title-case name, say), declared with N_()
    badge_text: str = ""
    #: CSS modifier of the platform badge (``ys-plat-badge is-<badge>``); default: the platform key
    badge: str = ""
    #: colours of the charts of this platform's custom fields (hex, up to eight)
    badge_palette: Tuple[str, ...] = ()
    #: the HPC runtime of this platform is configured with the Redis settings of the new-experiment form
    hpc_redis: bool = False
    #: the new-experiment form asks for simulation topics (a platform that does not use them says so)
    simulation_topics: bool = True
    #: optional fields the client form of this platform shows: ``image``, ``news``, ``vote``, ``share_link``
    client_form_fields: FrozenSet[str] = frozenset()
    #: texts of the frontend-settings page worded for this platform: ``{setting key: (label, hint)}``, N_() strings
    frontend_labels: Mapping[str, Tuple[str, str]] = {}
    #: description of the annotation box of the frontend-settings page (default: the standard feed wording)
    frontend_annotations_hint: str = ""
    #: the feed is the standard one: pages of posts and the recommenders shared by the standard platforms
    standard_feed: bool = False
    #: the feed can scroll without end (the "infinite scroll" switch applies)
    infinite_scroll: bool = False
    #: event families of the stress/reward table this platform has (``None``: all of them)
    stress_reward_families: Optional[Tuple[str, ...]] = None
    #: how analytics reads the content when the platform keeps it in tables of its own (``None``: the standard
    #: ``post`` tables). Keys: ``requires`` (tables that must exist), ``signals`` (any one of them marks the
    #: platform), ``content_table``, ``topic_table``, ``hashtag_table``, ``emotion_table``, ``content_id_column``,
    #: ``reaction_id_column``, ``recommendation_ids_column``, ``text_column``, ``summary_expression`` (``{p}`` is the
    #: table alias prefix), ``reported_content_type`` and ``wording`` (msgids of the analytics sentences that name
    #: the content: ``annotated``, ``polarity``, ``polarity_by_day``, ``polarized``, ``emotions``, ``volume``)
    content_schema: Optional[Mapping[str, Any]] = None
    #: stylesheets of the platform (paths in its ``static`` folder) that the admin pages load
    admin_css: Tuple[str, ...] = ()
    #: tables the experiment database gets for this platform: ``{"sqlite": {table: DDL}, "postgresql": {...}}``
    experiment_tables: Optional[Mapping[str, Mapping[str, str]]] = None
    #: columns added to existing tables: ``{"sqlite": {table: {column: definition}}, "postgresql": {...}}``
    experiment_columns: Optional[Mapping[str, Mapping[str, Mapping[str, str]]]] = None

    @property
    def provider_id(self) -> str:
        """Identity of the provider: its repository ``id``, the platform ``key`` when it declares none."""
        return self.id or self.key

    def serves(self, simulator_type: Any) -> bool:
        """Whether the provider serves experiments run by ``simulator_type`` (``Standard`` or ``HPC``)."""
        return self.simulator_types is None or simulator_type in self.simulator_types

    def entry_url(self, exp_id: int, user_id: int) -> Optional[str]:
        """Page a participant lands on after logging into the experiment, or ``None`` when the platform has none."""
        return None

    # --- admin: client pages ------------------------------------------------------------------------------------

    def client_mode(self, simulator_type: str) -> str:
        """Route/template family of the clients of an experiment: a family key declared by the platform (``standard`` and ``hpc`` are the shared ones)."""
        return "hpc" if simulator_type == HPC else "standard"

    def opinion_mode(self, simulator_type: str) -> str:
        """Page family of the opinion settings of an experiment (same names as :meth:`client_mode`, plus ``im``)."""
        return self.client_mode(simulator_type)

    def clients_page(self, simulator_type: str) -> str:
        """Endpoint of the page that creates the clients of an experiment of this platform."""
        return (
            "clientsr.clients_hpc"
            if simulator_type == HPC
            else "clientsr.clients_standard"
        )

    def client_details_page(self, simulator_type: str) -> str:
        """Endpoint of the page that shows one client of an experiment of this platform."""
        return (
            "clientsr.client_details_hpc"
            if simulator_type == HPC
            else "clientsr.client_details"
        )

    # --- admin: client files and execution ----------------------------------------------------------------------

    #: whether the client file carries the run length in ``simulation.days`` / ``simulation.num_days`` (a threaded client
    #: file is validated against a strict schema that has neither)
    client_file_has_simulation_days: bool = True
    #: prompt files, besides ``prompts.json``, that a client of this platform owns in the experiment folder
    extra_prompt_files: Tuple[str, ...] = ()
    #: ``(pack, file)``: the prompt pack a reset client restores, and the experiment file it is written to;
    #: ``None`` for a platform whose clients have nothing to restore
    prompt_pack: Optional[Tuple[str, str]] = None

    #: the Standard runtime of the platform, ``None`` when it only runs on the HPC runtime
    standard_runtime: Optional[StandardRuntime] = None
    #: modules the server of an experiment of this platform is configured with
    server_modules: Tuple[str, ...] = ("news", "voting", "image")

    def experiment_prompt_pack(self, simulator_type: str) -> Tuple[str, str]:
        """``(pack, file)``: the prompt pack an experiment starts with and its file in the experiment folder."""
        pack = "prompts_hpc.json" if simulator_type == HPC else "prompts.json"
        return pack, "prompts.json"

    def prompts_page(self, simulator_type: str) -> str:
        """Endpoint of the page where the prompts of an experiment of this platform are edited."""
        return (
            "experiments.prompts_hpc"
            if simulator_type == HPC
            else "experiments.prompts"
        )

    def client_state_files(self, exp_dir: Path, client: Any) -> List[Path]:
        """Files of a client's saved state, removed when the client is reset."""
        return []

    def rounds_per_day(self, exp: Any) -> Optional[int]:
        """Rounds a client plays per simulated day when that is a property of the experiment files, else ``None``."""
        return None

    # --- HPC runtime: starting a client --------------------------------------------------------------------------

    def hpc_client_files(
        self, exp_folder: str, client: Any, population: Any
    ) -> Tuple[str, str, str]:
        """``(client config, agents, prompts)`` files a client of this platform is started with."""
        return (
            os.path.join(exp_folder, f"client_{client.name}-{population.name}.json"),
            os.path.join(exp_folder, f"{population.name}.json"),
            os.path.join(exp_folder, "prompts.json"),
        )

    def prepare_hpc_client_files(
        self, exp_folder: str, client: Any, population: Any, client_config: str
    ) -> None:
        """Bring the files of an older layout up to date, before the start checks that they exist."""

    def prepare_hpc_client_start(self, client_config: str, client: Any) -> None:
        """Last preparation of a client whose files are all there."""

    def sync_hpc_run_length(self, client_config: str, client: Any) -> None:
        """Make the client file say how long the client runs (``Client.days`` is the source of truth)."""
        from y_web.sdk import services

        services.sync_client_duration(client_config, client)

    def normalize_hpc_client_config(
        self, exp_folder: str, client_name: str, population_name: str, client_path: str
    ) -> bool:
        """Align a client file with the runtime before it starts; ``True`` when the platform did it itself."""
        return False

    def hpc_client_sections(
        self, form: HpcClientForm
    ) -> Optional[Tuple[dict, dict, dict]]:
        """``(simulation, agents, logging)`` sections of a new HPC client; ``None``: the core builds them."""
        return None

    def finish_hpc_client_config(
        self, config: dict, form: HpcClientForm, exp_dir: str, population_name: str
    ) -> bool:
        """Complete the client file before it is written; ``True`` when the platform did it, ``False``: the core's way."""
        return False

    def hpc_agent_payload(
        self,
        payload: dict,
        agent: Any,
        ext_map: Mapping[str, Any],
        *,
        is_page: bool = False,
        normalize_recsys: bool = True,
    ) -> None:
        """Add what the runtime of this platform reads to an agent (or page) of a population file.

        ``normalize_recsys`` is false for the callers that never rewrote the recommender id of the agent.
        """

    def form_sections_available(self, admin_user: Any) -> bool:
        """Whether the optional form sections of this platform are offered to ``admin_user``."""
        return False

    def population_form_config(
        self, form: Mapping[str, Any], username_type: str, admin_user: Any
    ) -> Optional[dict]:
        """What the population-creation form says for this platform (``None`` when its section is off).

        ``FormSectionError`` when a value is not valid or the platform is not installed.
        """
        return None

    def population_agent_ext(
        self, agent: Any, config: Optional[dict], population: Any
    ) -> Optional[list]:
        """The ``(feature name, value)`` pairs stored in ``Agent_Ext`` for an agent just generated.

        ``config`` is what ``population_form_config`` returned (``None`` when the section was off); ``None`` means
        this platform adds nothing to the agent.
        """
        return None

    def agent_payload_ext(self, agent_payload: Mapping[str, Any]) -> list:
        """``(feature name, value)`` pairs this platform reads from an agent of a population file (``Agent_Ext``)."""
        return []

    def default_avatar_url(self, user: Any) -> Optional[str]:
        """Picture a user of this platform gets when it has none of its own (``None``: the standard lookup applies)."""
        return None

    #: the platform's own handling of populations in the population administration (see
    #: :mod:`y_web.platforms.population_admin`), or ``None`` when its populations are the standard ones
    population_admin: Optional[Any] = None

    def agent_form_features(
        self, form: Mapping[str, Any], admin_user: Any, entries: List[dict]
    ) -> List[dict]:
        """The structured features of the agent built by hand, with those of this platform's section of the form added.

        ``ValueError`` (shown to the administrator) when the filled fields are not valid.
        """
        return entries

    def agent_form_context(self) -> dict:
        """Variables the agent-form section of this platform needs besides the page's own."""
        return {}

    def agent_resource_cards(self) -> List[dict]:
        """Cards this platform adds to the agent resources page (same shape as the built-in ones); empty by default."""
        return []

    def agent_form_ext(self, form: Mapping[str, Any], admin_user: Any) -> dict:
        """``Agent_Ext`` values of the section of the single-agent form (empty when it is off)."""
        return {}

    def validate_hpc_client(
        self, exp_folder: str, runtime_dir: str, client_config: str
    ) -> bool:
        """Check the folder and the client file before a client starts; ``True`` when the platform did it itself."""
        return False

    def start_hpc_gateway(self, exp_folder: str) -> None:
        """Start what must run between the HPC server and its clients (the human gateway of a platform)."""

    # --- HPC runtime: the server ----------------------------------------------------------------------------------

    def validate_hpc_folder(self, exp_folder: str, runtime_dir: str) -> None:
        """Check the files of an experiment against what the HPC runtime of the platform needs (raise to refuse)."""

    def prepare_hpc_server(self, exp_folder: str) -> None:
        """Fix the settings of the run just before the HPC server starts."""

    def after_hpc_server_started(self, exp: Any) -> None:
        """What starts together with the HPC server (not with its clients)."""

    def stop_hpc_gateway(self, exp_folder: str) -> None:
        """Stop what ``start_hpc_gateway`` / ``after_hpc_server_started`` started, before the server is stopped."""

    # --- admin: creating an experiment -----------------------------------------------------------------------------

    def resolve_simulator(
        self, simulator_type: str, available: Mapping[str, bool]
    ) -> Tuple[str, Optional[str]]:
        """``(simulator type, error)`` for a new experiment of this platform.

        ``available`` says which runtimes are installed (keyed by the runtime key each platform declares). ``error`` is the translated reason the experiment
        cannot be created, or ``None``.
        """
        return (HPC if simulator_type == HPC else STANDARD), None

    def creation_rules(self, simulator_type: str) -> CreationRules:
        """The rules a new experiment of this platform on ``simulator_type`` must respect."""
        return CreationRules()

    def write_new_experiment_files(self, exp_dir: str, prompt_language: str) -> None:
        """Files, besides the server configuration, that a new HPC experiment starts with."""

    def hpc_server_config(self, request: ServerConfigRequest) -> dict:
        """Server configuration of a new experiment on the HPC runtime (raise ``PlatformConfigError`` to refuse)."""
        from y_web.sdk import services

        return services.generate_hpc_server_config(
            exp_name=request.exp_name,
            platform_type=self.key,
            db_type=request.db_type,
            db_uri=request.db_uri,
            redis_enabled=request.redis_enabled,
            redis_host=request.redis_host,
            redis_port=request.redis_port,
            redis_password=request.redis_password,
            redis_sliding_window_days=request.redis_sliding_window_days,
            perspective_api=(
                request.perspective_api if request.perspective_api else None
            ),
            toxicity_annotation=request.toxicity_annotation,
            sentiment_annotation=request.sentiment_annotation,
            emotion_annotation=request.emotion_annotation,
            opinion_dynamics_enabled=request.opinion_dynamics_enabled,
            topics=request.topics,
            data_path=request.data_path,
            db_config_dict=request.db_config_dict,
            is_remote=request.is_remote,
        )

    # --- admin: opening, starting and copying an experiment ----------------------------------------------------------

    #: addresses of the platform's pages that carry no experiment id (they follow the session's current experiment)
    experiment_free_paths: Tuple[str, ...] = ()

    def after_follow_url(self, exp_id: int, referrer: str) -> Optional[str]:
        """Where a follow or unfollow sends the visitor, or ``None`` for the page they came from."""
        return None

    def feed_home_url(self, exp_id: int) -> Optional[str]:
        """Page of the platform the "home" link of the site goes to for this experiment, or ``None`` (the default)."""
        return None

    # --- the pages the participants share (``routes/social``) ----------------------------------------------------
    reads_server_config = False  # its experiments keep a server config file that pages read (memory, stress/reward)
    accepts_account_id_login = False  # a login with no participant row of that name is the participant of the same id

    def profile_redirect(self, exp: Any, user: Any, page: Any) -> Optional[str]:
        """Page the platform shows a profile on when it is not the shared profile page, else ``None``."""
        return None

    def profile_picture_in(self, user: Any, exp_id: int) -> Optional[str]:
        """Picture URL the platform gives a participant of experiment ``exp_id``, or ``None`` for the shared way."""
        return None

    #: what an interviewed participant's persona is told the setting is, when the experiment has no description
    default_persona_vibe: Optional[str] = None
    #: whether the share route also publishes a post through the World Simulation gateway
    crosspost_on_share: bool = False
    #: whether the ids of the follow rows are UUIDs whatever the runtime (the HPC runtime always has them)
    uuid_follow_ids: bool = False

    #: groups of custom fields the platform adds to the statistics of a population and to the agent page
    field_groups: Tuple[FieldGroup, ...] = ()
    #: prefixes of the custom features under which the platform keeps the appearance of an agent (besides ``appearance.``)
    appearance_feature_prefixes: Tuple[str, ...] = ()

    def profile_picture(self, user: Any) -> Optional[str]:
        """Picture URL the platform gives a participant, or ``None`` for the shared way of finding it."""
        return None

    def discussion_community(
        self, article: Any, topics: Any
    ) -> Optional[Mapping[str, Any]]:
        """The community a discussion belongs to (platforms with communities), else ``None``."""
        return None

    def render_profile(self, exp: Any, context: Mapping[str, Any]) -> Any:
        """The platform's own profile page for ``context`` (the shared profile context), or ``None`` for the shared one."""
        return None

    def render_edit_profile(self, exp: Any, context: Mapping[str, Any]) -> Any:
        """The platform's own page to edit a profile (a response, possibly a redirect), or ``None`` for the shared one."""
        return None

    def page_context(
        self, exp: Any, ui: Mapping[str, Any]
    ) -> Optional[Mapping[str, Any]]:
        """Extra template variables for every page of the platform's experiments, or ``None`` for no extra at all.

        ``ui`` is the experiment's frontend settings. The key ``frontend_plugins`` (default ``True``) says whether
        the pages carry the frontend plugin modules.
        """
        return None

    def observer_url(self, exp_id: int) -> Optional[str]:
        """Page an administrator opens an experiment on when the platform has no per-user feed, else ``None``."""
        return None

    def validate_before_start(self, exp: Any) -> Optional[str]:
        """Translated reason the experiment cannot be started because its files are not valid, or ``None``."""
        return None

    def slots_per_day(self, exp_folder: str) -> int:
        """Rounds per simulated day of an experiment kept in ``exp_folder``."""
        return 24

    def folder_clone(self) -> Optional[Tuple[Any, Any]]:
        """``(copy_folder, new_uid)`` for a platform whose experiment is copied as a folder of inputs, else ``None``."""
        return None

    # --- admin: the experiment page -----------------------------------------------------------------------------------

    #: template of the experiment page
    details_template: str = "admin/experiment_details.html"
    #: names of the template variables :meth:`details_context` provides (the page of other platforms sees ``None``)
    details_context_keys: Tuple[str, ...] = ()

    def details_context(self, experiment: Any) -> dict:
        """Template variables, named in ``details_context_keys``, that only the page of this platform uses."""
        return {}

    # --- admin: the frontend settings of an experiment ------------------------------------------------------------------

    #: setting keys the templates of the platform honour; ``None`` when they honour all of them
    frontend_capabilities: Optional[FrozenSet[str]] = None
    #: setting keys only this platform's templates read: the platforms that offer everything hide them
    frontend_exclusive_settings: FrozenSet[str] = frozenset()

    #: whether the LLM defaults of a new client start from the latest client of the experiment
    inherits_client_llm_defaults: bool = False

    # --- extension: what an installed platform adds to the application --------------------------------------------------

    #: folder ``ysocial_platform/`` of the platform repository; ``None`` for a built-in platform. Its ``templates/``
    #: are reachable as ``@<id>/<name>`` and its ``static/`` as ``/platform-static/<id>/<name>`` (``<id>`` is
    #: :attr:`provider_id`; the platform key works too when a single repository provides it)
    package_dir: Optional[Path] = None

    #: dotted name of the package with the platform's own modules (``<package>.population``, ``<package>.human``...);
    #: ``None`` when the platform has none. The core reaches them only through :func:`y_web.platforms.registry.library`
    library_package: Optional[str] = None

    def library(self, name: str) -> Any:
        """A module of the platform's own package (see :attr:`library_package`)."""
        if not self.library_package:
            raise LookupError(f"platform {self.key!r} has no library")
        return importlib.import_module(f"{self.library_package}.{name}")

    #: table the runtime creates in every database of this platform and YSocial does not have: its presence tells the
    #: core never to apply the YSocial experiment schema to that database
    marker_table: Optional[str] = None

    #: whether the platform's participants live in the runtime's own database: YSocial binds no database for the
    #: experiment, adds no participant row to it and sends the participant to :meth:`observer_url`
    owns_database: bool = False

    # --- admin: the files of a run --------------------------------------------------------------------------------------

    def clear_run_artifacts(self, exp_folder: str) -> Optional[Tuple[int, List[str]]]:
        """Remove what a run left in ``exp_folder``; ``(removed, failed paths)``, or ``None`` for the generic clean-up."""
        return None

    def snapshot_for_download(self, folder: str, staging_dir: str) -> bool:
        """Copy ``folder`` consistently into ``staging_dir`` for a download; ``False`` when the platform zips the folder."""
        return False

    def carries_population_fields(self, population: Any) -> bool:
        """Whether the agents of ``population`` carry this platform's dedicated custom fields."""
        return False

    def owns_uploaded_folder(self, exp_dir: str) -> bool:
        """Whether an unpacked uploaded experiment folder is one of this platform's experiments."""
        return False

    def import_uploaded_experiment(
        self, exp_dir: str, uid: str, exp_name_override: str, exp_group: str
    ) -> Any:
        """Register the uploaded experiment unpacked in ``exp_dir``; returns the response to show."""
        raise NotImplementedError

    #: whether the client switches of the experiment page are mapped by the platform's own client forms
    maps_client_switches: bool = False

    def apply_experiment_switches(
        self, config: dict, original: Mapping[str, Any], **switches: Any
    ) -> bool:
        """Write the annotation/behaviour switches of the experiment page into a server ``config``.

        ``original`` is the configuration as it was read, before the core changed it. ``False`` leaves the generic
        write in place; a platform with a strict schema writes its own keys and returns ``True``.
        """
        return False

    # --- admin: settings, analytics and the files of an experiment kept by the platform's runtime --------------------

    #: whether the experiment page offers the memory settings without the Agent Memory plugin (the runtime has its own)
    configures_memory: bool = False
    #: File name of the experiment database inside the experiment folder, when it is not the default one.
    database_file_name: Optional[str] = None
    #: The participant of an experiment is the account id itself (no separate participant id).
    participant_is_account: bool = False
    #: Session keys through which an admin picks the account whose pages they look at.
    admin_view_session_keys: Tuple[str, ...] = ()
    #: Template of the opinion-configuration page, when the platform has its own (None: the core's page for the mode).
    opinion_template: Optional[str] = None

    #: whether the platform's pages read the experiment's feeds as news pages (no direct article URLs)
    news_page_feeds: bool = False

    #: whether the opinion pages read a derived analytics database built from the runtime's own, and the experiment
    #: has no opinion rows for the core to seed
    derived_analytics: bool = False

    #: file of the experiment folder holding the drafts of Scenario Design when the runtime owns its database
    scenario_sidecar_file: Optional[str] = None

    #: the switch, memory and opinion hooks below apply to the HPC runtime of this platform only (its Standard
    #: runtime keeps the generic behaviour); see :func:`registry.resolve_hooks`
    hpc_only_hooks: bool = False

    def extra_runtime_availability(self) -> Mapping[str, bool]:
        """Runtimes of this platform that are checked on disk rather than through the plugin list.

        ``{name: installed}``; the names join the ``available`` mapping :meth:`resolve_simulator` receives.
        """
        return {}

    def register_blueprints(self, app: Any) -> None:
        """Register on ``app`` the blueprints this platform owns (the ones that are not the core's)."""

    def persist_hpc_opinion_dynamics(self, context: dict) -> bool:
        """Write the opinion-dynamics settings of the client page into the client file; ``True`` when done here."""
        return False

    def after_opinion_distribution_saved(self, context: dict) -> None:
        """Called once the opinion distributions of an HPC client are saved (the platform may flash a note)."""

    def apply_client_switches(self, client_config: dict, **switches: Any) -> bool:
        """Write the behaviour switches of the experiment page into a client ``client_config``.

        ``True`` when the platform wrote its own keys (the generic mapping is skipped).
        """
        return False

    def apply_stress_reward_settings(
        self, config: dict, stress_reward_config: Mapping[str, Any]
    ) -> bool:
        """Mirror the stress/reward settings into the server ``config`` keys the runtime reads."""
        return False

    def population_file_name(self, population: Any) -> str:
        """Name of the file a client reads its population from."""
        return f"{population.name.replace(' ', '')}.json"

    #: whether the runtime keeps no per-user row for the experiment: :meth:`participant_without_row` stands for it
    # the page of a participant's profile, when the platform shows one of its own on the shared profile route
    profile_template: Optional[str] = None
    # the platform's page to edit a profile, rendered by the shared route with the shared profile context (none: 404)
    edit_profile_template: Optional[str] = None
    # the platform that answers for a type nobody provides is the one marked default (shared pages fall back on it)
    default_platform: bool = False

    # The interview page (``/<exp_id>/interview``): the shared route checks who may open it and whether the
    # experiment keeps memory, the platform says where to go when it does not and renders the page.
    has_interview: bool = False

    def interview_redirect(self, exp_id: int) -> str:
        """Where to send a visitor when the experiment's memory is disabled."""
        return f"/{exp_id}/feed/all/feed/rf/1"

    def render_interview(self, exp_id: int, context: dict) -> Any:
        """The interview page; ``context`` carries the logged user, mentions and admin flag."""
        raise NotImplementedError

    has_participant_standin: bool = False

    def participant_without_row(
        self, experiment: Any, user_id: Any, username: Any
    ) -> Any:
        """Stand-in for a participant (``id``, ``username``, ``account_id``), or ``None`` when the user is unknown."""
        return None

    def ensure_database_schema(self, engine: Any, uri: Optional[str] = None) -> bool:
        """Create the schema of the experiment database on ``engine``; ``True`` when the platform did it itself."""
        return False

    def bind_database(self, app: Any, exp_id: int, db_name: str) -> bool:
        """Bind (or deliberately leave unbound) the database of an experiment; ``False`` leaves it to the core."""
        return False

    def extend_server_run(self, exp: Any, total_days: int) -> bool:
        """Grow the run length held by the server configuration; ``True`` when the platform keeps one."""
        return False

    def failure_reason(self, log_path: str) -> str:
        """One line on why a client died, from its execution log, or ``''``."""
        return ""

    def opinion_database_name(self, experiment: Any) -> Optional[str]:
        """Database the opinion pages read when it is not the experiment's own, else ``None``."""
        return None

    def annotation_problem(self, experiment: Any, label: str) -> str:
        """Error stored by the annotator of ``label`` (a missing library, say), else ``''``."""
        return ""

    def stress_reward_enabled(
        self, experiment: Any, experiment_dir: str, for_settings: bool
    ) -> Optional[bool]:
        """Whether stress/reward is on for the platform's pages; ``None`` leaves it to the generic setting."""
        return None

    def viewer_user(self, experiment: Any) -> Any:
        """The participant row of the logged-in user in this experiment's own schema, else ``None``.

        Platforms whose users do not live in the core ``User_mgmt`` table (their own schema, admin
        impersonation) resolve the viewer here; extensions that act on behalf of the person looking at a page
        (annotations, say) ask this instead of importing a platform's routes.
        """
        return None

    def prompt_pack_roots(self) -> Tuple[Path, ...]:
        """Folders of the platform that hold its own prompts (``PLATFORM_API`` 1.6).

        Each folder may hold ``prompts_internal.json`` (and ``prompts_internal.<language>.json``): internal prompts
        the platform's own routes ask the prompt store for, by key. The default has none.
        """
        return ()

    def tutorial_scripts(self) -> Tuple[str, ...]:
        """Scripts of the platform (paths in its ``static`` folder) that add the guided-tour steps of its admin pages.

        Each one extends ``window.YS_PAGE_TUTORIALS`` (``{page: [{selector, title, description, position}]}``) before
        the generic tour runs (``PLATFORM_API`` 1.6). The default adds nothing.
        """
        return ()

    def feeds_context(self, experiment: Any, experiment_dir: str) -> Optional[dict]:
        """What the feeds page shows besides the feed collections (platform specific), or ``None``."""
        return None

    def attach_routes(self) -> None:
        """Import the modules that add views to the blueprints of the core (see :mod:`y_web.sdk.routes`).

        Called once at startup, before the blueprints are registered; importing a module twice does nothing, so
        a second application in the same process is fine.
        """

    def blueprints(self) -> List[Any]:
        """Flask blueprints of the platform (participant pages, admin pages, APIs), registered at startup."""
        return []
