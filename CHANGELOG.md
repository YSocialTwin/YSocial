# Changelog

All notable changes to YSocial (YWeb) are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Experiment matrix: *Copies per configuration* (1–100) generates that many experiments of every configuration, named `name_1` … `name_N` (`name_v2_1` … when a name is already taken).
- Extension API 1.1: `y_web.sdk.extensions.notifications` lets an extension add to the header bell and to `/admin/notifications` a complete notification or work followed by progress until it ends, with an optional *Open* link to a page of the application (see `docs/extension-api.md`).

### Changed

- HPC client logs are cheaper to read: the latest progress is taken from the end of the file, and only the summary lines are decoded.

### Fixed

- Likes and dislikes are counted whatever their case, and the other reactions of the agents are grouped with them (`LOVE` and `LAUGH` as likes, `ANGRY` and `SAD` as dislikes): they now appear in the feeds, in the profiles and in the interview facts. The stored data is unchanged.
- A connection that is opened but sends no request (browser preconnect, dropped VPN link) no longer freezes the web interface when the server handles one request at a time: it is closed after 5 seconds.

## [4.1.0] - 2026-11-28

### Changed

- Decoupling to zero (platform API 1.6): `y_web` names no platform. New hooks `tutorial_scripts()` and `prompt_pack_roots()`; the platform tours, the forum and Photo Sharing prompt packs and the forum chat prompts moved to the platform repositories; runtime names (`server_script`, `server_app_module`, `client_class_path`) are declared by the providers (legacy defaults with a `DeprecationWarning`, `y_web/legacy_names.py`); the feed libraries, image-feed assignment and feed limits are core pages with neutral addresses (`/admin/rss_resources`, `/admin/image_resources`; the old forum addresses redirect); `split_title_and_body` replaces `process_reddit_post` (deprecated alias kept); neutral process flag `Y_SOCIAL_SUBPROCESS`. The metric v2 (`scripts/metrics/decoupling.py`, ceiling 0, `decoupling_allowlist.json`) and a canary-platform test guard it. Physical `forum_*` table names are unchanged. See `docs/upgrade-4.1.md`.

### Added

- YCreator (creator-economy simulations: creators, fans, subscriptions, tips and a double-entry ledger of virtual credits) is a built-in simulation runtime (`builtin.json` of the plugin registry, requires YSocial 4.1.0). It is a platform like the others: it imports the core only from `y_web.sdk` (`api_version` 1.3) and declares no Scenario Design driver, so the scenario editor does not offer it.
- Platform SDK 1.5 (`y_web.sdk`): fixed-order recommenders (`fixed_recsys`, 1.4) and the `PlatformProvider.viewer_user(experiment)` hook (1.5), by which a platform says who the logged-in viewer is in its own experiment database; `y_web/tests/data/sdk_api.json` records the surface. A platform repository declares the API it was written for in `meta/registry.json` (`api_version`) and any lower minor still loads.
- Extension API 1.0 (`y_web.sdk.extensions`, `docs/extension-api.md`): the one place Scenario Design, Training Modules, frontend add-ons and reactive agents import the core from, with a contract test (`sdk_extensions_api.json`). An extension declares `min_core_version` and `extension_api` in `meta/info.json`; the core refuses to load one that needs more than it offers and says which versions it found. Built-in plugin entries can carry `min_ysocial_version` (`plugin-registry`, `builtin.json`).
- Scenario Design: each platform provides its own driver (`scenario_design_driver`, driver contract 1.3, which hands the platform its helper kits), and the Standard and HPC publishing adapters live in `YServer` and `YSimulator`; the plugin keeps its own copies until Scenario Design 2.0 and a test compares them.
- Decoupling gate (`y_web/tests/test_decoupling_gate.py`, `scripts/metrics/decoupling.py`): platforms import the core only through `y_web.sdk`, extensions only through `y_web.sdk.extensions`, and the count of platform names in the core cannot grow.
- Experiment pages: what the experiment administration asked of a platform name is now a provider attribute (`runtime_keys`, `embedding_in_details`, `avatar_settings_page`, `plugin_agents`, `stress_reward_page`, `stress_reward_in_form`, `legacy_shared_client_log`, `recsys_includes_standard`) and the default platform comes from `registry.default_key()`; two Italian messages reworded without a platform name
- Feeds administration: the pages only the forum has (subreddit image feeds, reusable forum RSS resources, avatar mode, feed limits) live in `experiments/_forum_feeds.py`, a module of the forum platform (ready to move to its repository); Reddit as a feed source is isolated in `y_web/src/commons/reddit_feeds.py`; the shared feed pages read what a platform needs from its provider (`server_label`, `server_config_name`, `embedding_label`, `feeds_read_at_client_start`). Three Italian messages were reworded to name no platform (`messages.po`, `messages.pot`, `messages.mo` and the i18n baseline updated)
- Federation: the human gateway of each platform (how a person gets an account and acts there: routes and token, the shape of the requests, the gateway process, the composer's actions and community lookup) is declared by the provider as `human_gateway` (`HumanGatewayTraits`, `GatewayPaths`, `GatewayLaunch`, `HumanGatewayError`, `PLATFORM_API` 1.3); topic migration and account search are `FederationTraits` fields; `y_web/src/federation` no longer names a platform. The composer builders moved from `human_outbox` to each platform's `gateway.py`
- Federation: what the world-simulation federation needs to know about a platform (label and icons, kind and SQL of its local content and authors, content and profile paths, text limit, decision triggers, supported simulators) is declared by the provider as `federation_traits` (`FederationTraits`, `PLATFORM_API` 1.2; providers written for 1.0 and 1.1 keep working) and read by the core through `y_web/src/federation/traits.py`; the core no longer carries per-platform tables for it
- Platform repositories: several repositories can provide one platform (for example a Standard and an HPC runtime of the same platform) as independent variants with their own `id` and `simulator_types`; the experiment picks the variant of its runtime, addresses served by more than one variant are dispatched by the core, and templates and static files are namespaced by repository id (`PLATFORM_API` 1.1; repositories written for 1.0 keep working unchanged) (`y_web/platforms/dispatch.py`, `docs/platform-repositories.md`)
- Forum clients (Standard and HPC): a *Communities* section of the creation form lets the agents found new thematic communities (a topic, with a probability and an optional cap) and cross-post a post to related communities (probability, posts per cross-post); both are off by default and written as `communities` in the client configuration, which YClientReddit and YForum read (`y_web/src/forum/communities.py`)
- Populations: *Appearance* is its own optional, advanced, collapsed section of the creation form (hair, eyes, skin, build, height, glasses...), no longer part of the Dating fields: the traits are drawn with the chosen weights and stored as `appearance.*` custom features of the agents of any population (a Dating population keeps them as `dating.appearance.*`). A switch inside the section, off by default, generates a profile picture for each agent with a Stable Diffusion model (style, generator, model and denoising steps as in the YDating client): the pictures are written in the media folder (`<home>/media/agents`, served at `/media/agents/`), linked to the agent (`profile_pic`) and deleted with it; the generation runs in the background and its progress (bar and count) is shown in the notifications menu. A population whose agents have a generated profile picture shows it on every platform: microblogging, Photo Sharing, Forum (whatever the avatar mode) and the Instant Messaging avatars use it, and agents without one keep the current logic. In Dating the agents that already have a picture use it as their photo (copied into the experiment's media folder) and the runtime does not generate it again; the others are generated as usual. A generation interrupted by a server restart resumes at startup with the agents that still have no picture (a job file per generation in `<home>/media/jobs`). The client creation pages of every platform no longer hide populations for other platforms (the leftover filter and the "populations for other platforms are hidden" notes are gone). A failed population creation no longer errors while discarding the partial population (IR-D-05, IR-D-06).
- Populations: the details page (`admin/population_details`) has KPI tiles, a sticky page index and a *Custom fields* section with the statistics of the fields stored with the agents (appearance, Dating profile, latent variables, affective traits, other Dating fields, Photo Sharing and any other custom field), in ordered collapsible groups of Chart.js cards (coverage, distribution, mean/median for numbers); the section is absent when the agents have no custom field. Forum experiments get a *Force placeholders* switch (off by default): a picture generated for an agent is used on the forum unless the placeholders are forced (`force_placeholder_avatars` in `config_server.json`); microblogging keeps the server-assigned pictures when the agent has no generated one (IR-D-05, IR-D-06).
- Agent details (`admin/agent_details`): a header with the agent's profile picture (when it has one) and its main traits, and a *Custom attributes* section of cards in ordered groups (interests and opinions, appearance, Dating profile, latent variables with bars, affective traits, other Dating fields, Photo Sharing, other custom fields, plugin extensions) with flags, chips and bars instead of the single unstructured list (IR-D-05, IR-D-06).
- Agents: the creation form (`admin/agents`) follows the structure of the population form. *Appearance* is an optional, collapsed section (same traits, one value each, stored as `appearance.*`) with a switch, off by default, that generates the agent's profile picture with a Stable Diffusion model in the background (progress in the notifications menu); the platform fields are in a *Platform-specific fields* group with one optional section per platform, tagged with its badge and offered only when the simulator is installed: *Photo Sharing Configuration* (bio, private and verified account, attention budget, favourite filters, story visibility, creator tier; stored as agent extensions) and *Dating fields* (no longer always open; its own appearance fields are replaced by the Appearance section, which also feeds `dating.appearance.*`). Sections that are off are not submitted (IR-D-05, IR-D-06).
- Populations: the platform menus of the upload, empty population and merge forms are gone too (an uploaded file is recognised as a YSocial export or a YDating document by its content); when a population is deployed on a Dating experiment the agents under 18 are skipped with a notice instead of making the deployment fail.
- Populations: a population is no longer tied to a platform and can be deployed on any simulation (the platform select of the creation form and the compatibility checks of the clients, the merge and the upload of other platforms are gone). The fields only one platform reads are optional, advanced sections of the creation form, tagged with the badge of the platform and offered only when its simulator is installed: *Photo Sharing Configuration* (stored as agent extensions) and *Dating fields* (Dating profile, appearance, latent variables and affective traits, activity; stored as `dating.*` custom features of the same agents, which keep their own demographics, paired by gender and age with the YDating generator). A population deployed on a Dating experiment without dating fields gets them with the generator defaults; the populations table shows the platform fields each one carries (IR-D-05, IR-D-06).
- Forum clients can use the Reddit-style content recommenders `HotRanking`, `TopRanking` and `MostCommented`
  (new `content_recsys` rows reserved to forums: template database, PostgreSQL seed and Alembic `0011`).

### Changed

- Scenario Design 1.2.0, Training Modules 1.34.0, frontend add-ons 0.3.0 and reactive agents 0.12.0 require YSocial 4.1.0 (`min_core_version`); the previous releases stay for 4.0.0 (Scenario Design 1.1.0, Training Modules 1.33.0, frontend add-ons 0.2.0, reactive agents 0.11.0). `VERSION` is 4.1.0.
- The platform repositories `YServer`, `YSimulator`, `YServerReddit` and `YForum` declare `api_version` 1.4.
- Microblogging and forum: each runtime repository (`YServer`, `YServerReddit`, `YSimulator`, `YForum`) provides its own platform pages, administration and templates, so any subset of them can be installed; the Standard client pages left the core for `YServer` and `YServerReddit`, and the HPC repositories no longer refer to the Standard runtime. `scripts/dev/run_install_matrix.sh` runs the tests with each subset (`docs/platform-repositories.md`).

### Fixed

- Installing a plugin failed on macOS (and wherever the data folder has a space in its path) with "Could not open constraint file": pip splits `PIP_CONSTRAINT` on white space, so the constraint file is now passed with `-c`.
- YCreator is listed as a private built-in plugin until its repository is public.
- The strings of the pages that platform repositories ship were not extracted into the core catalogue when the platform had no `translations/` of its own; 1713 Italian translations were lost and are restored (`scripts/i18n/catalogs.py`).
- Frontend add-ons: on Photo Sharing experiments the annotator was never found (the lookup imported a module that no longer exists inside a `try/except`); the platform now answers through `viewer_user`.
- Reactive agents: the Photo Sharing database path and round were read from a module that had moved; they come from `y_web.sdk` now.
- The HPC log-sync thread is not started when the application is built for tests; it only filled the test logs with "no such table" errors.
- HPC (YMicroblogging) clients: the *API Key* of the main model typed in the creation form was dropped (`"NULL"` was always written); it is now written to the client configuration, so hosted providers (OpenAI, DeepSeek, ...) work.
- Model lists of the admin pages (users, populations, client details, agents, pages): they were requested without credentials and came back empty for a default server that needs a key. `get_llm_models()` now uses `LLM_API_KEY` or, for the same server, the logged-in administrator's own key; an explicit key (or an explicit empty one) is still taken as given.
- Instant Messaging and Dating clients: the API key of the model is a normal setting, like in the other platforms. The *API Key* field is written to the client configuration (`llm.llm_api_key` / `llm.api_key`) and stored with the client, and *Fetch Models* sends it; the environment variable of the previous versions (`llm_api_key_env` / `api_key_env`) is still accepted and wins when it is set.
- An Ollama endpoint that needs a key (hosted ones) receives it as a bearer token.
- Documentation of the backend plugin hooks lists all five (`staff_experiment_access` and `experiment_page_widget`
  were missing).
- Italian: "turno passato" now follows the glossary ("round passato").
- Forum clients: the *Content RecSys* menu (client creation, client details, experiment matrix) offers the
  "Standard" recommenders plus the forum-only ones; every listed recommender now exists in YClientReddit.
- Forum client details: the content recommender selection is preselected also for uncategorized entries
  (the template compared it with the friendship recommender).

### Fixed

- **LLM servers that need an API key (OpenAI, DeepSeek, ...)**: "Fetch Models" sent the
  request without credentials and failed with HTTP 401. The key typed in the form
  (client forms, vision model, ad hoc clients, add/edit user) is now sent as an
  `Authorization: Bearer` header by the server, and travels from the browser in a
  header, never in the URL. A refused key is reported as such instead of "could not
  connect", and a 401/403 no longer marks the server as unreachable.

### Added

- **API Key field in the user LLM configuration** (Update LLM Configuration and Add User; Add User now also saves the Custom LLM URL it already showed).
  The key is stored in the new `admin_users.llm_api_key` column (added automatically at
  start-up), is never written back into the page (an empty field keeps it, a checkbox removes
  it) and is used by the annotations, image descriptions, link summaries and interviews that
  run on the user's LLM. "Fetch Models" uses the stored key when the field is empty.

## [4.0.0] - 2026-10-23

YSocial 4.0.0 turns the web application into an installable product: a Python
wheel, a desktop installer, a Docker image and a public plugin registry, with
a fully localized interface (English and Italian) and prompt packs per language.

### Added

- **Packaging and distribution**
  - `ysocial` wheel with entry point and content check, SPDX license
    expression and pinned dependencies (`requirements.lock`, `PIP_CONSTRAINT`).
  - Desktop installer (Tauri v2) for macOS, Windows and Linux (x64 and arm64):
    native application window, Start/Stop/Uninstall, advanced options (host,
    port, database, LLM, CLI flags), launcher translated to English and Italian,
    installed-version display and update from GitHub releases.
  - Managed Python 3.12 environment bootstrapped with `uv`; plugins install
    into it (`YSOCIAL_PYTHON`).
  - User data separated from the code in `YSOCIAL_HOME`.
  - Docker image built from the wheel, entrypoint and Compose profiles
    (including PostgreSQL); release workflow that stamps the tag version into
    wheel, installers and image.
  - Avatars are downloaded on first start (resumable, lightweight background
    download); `detoxify` is an optional extra.
  - Guides: building the desktop installer from scratch, adding a language,
    localization closure checklist.
- **Plugins**
  - Public plugin registry (official and community) and generated
    `builtin_plugins.json`; built-in plugins carry their description.
  - Install and update from a GitHub release archive or from a branch archive
    (no git needed); branch listing with API pagination and `git ls-remote`
    fallback.
  - Plugin list shows the installed version as a tag and, when a newer release
    exists, an arrow and an orange tag with the available version.
  - Compact install page: "GitHub release" first, git checkout moved under a
    collapsed "Alternative installation".
  - Public repositories that turn public become visible automatically.
  - Agent Memory plugin (`y_memory_subsystem`): memory settings appear only when
    it is installed.
- **Internationalization**
  - Italian interface, validated by a native speaker (no "beta" label).
  - Prompt packs per language: chats with agents, interviews, annotators, URL
    summary and ad hoc plugin agents follow the experiment's prompt language;
    follow action and reciprocal-follow verb localized; language selector on the
    prompts pages.
  - CI ratchet for unmarked strings (`scripts/i18n/`).
- **Admin panel**
  - Dashboard: compact "Quick guide" and "News from the Agents" box (latest four
    posts of the Y blog, stored in the admin database), compact Simulations and
    Training boxes, pagination by experiment group.
  - Errors and notifications unified as floating top-right cards; dashboard
    progress and notifications poll every 30 s.
  - Photo-sharing sidebar links back to the admin panel (admins only).
- Hashtags are stored in canonical form (duplicates merged); camel-case
  usernames are displayed as separate words in microblogging.

### Changed

- Python 3.12 or later is required.
- Built-in plugins list moved to `builtin_plugins.json`; the bundled externals
  no longer include `y_agents_plugins` and `y_memory_subsystem`.
- Photo profile: spoken language is a list, as in microblogging and forum.
- Shutdown terminates simulator process trees in parallel and closes database
  state.
- Template context processors and startup migrations moved out of
  `y_web/__init__.py` (behaviour unchanged).
- PyInstaller packaging retired in favour of the wheel and the Tauri installer.

### Fixed

- Login "Remember me" now survives restarts (secret key persisted in the data
  folder; `YSOCIAL_SECRET_KEY` overrides it).
- "Release download failed (415)" when installing plugins from a release.
- Wrong "update available" message when installed and latest versions are equal
  (versions are now compared numerically).
- Plugin description falls back to the core translation catalog.
- Legacy databases: missing columns are realigned at startup, Alembic `0003`
  adds missing `category`/`enabled`.
- HPC: Ray token authentication disabled for the local cluster, which stalled
  simulations; server/client start through a space-free alias of the data
  folder; missing `last_active_day` and schema caching issues on new
  experiments; `prompt_language` resolved before writing the prompt pack.
- Forum: undefined variable when publishing a post.
- Trending hashtags no longer show a double `#`.
- Venv symlink is no longer resolved by the plugin manager and environment
  detection (pip ended up in the base Python).
- Installer: the app window no longer intercepts iframe navigations (Stripe),
  gives focus on first click and the launcher stops YSocial when the window
  closes.

### Known issues

- On Windows, stopping a simulation terminates processes with `taskkill /F`
  (forced, no graceful shutdown).

### Aligned plugin versions

| Plugin | Version |
| --- | --- |
| YServer, YServerReddit | 2.1.1 |
| YClient, YClientReddit | 2.1.1 |
| YPhotoSharing | 2.1.0 |
| YSimulator | 2.1.0 |
| ScenarioDesign | 1.1.0 |
| TrainingModules | 1.33.0 |
| frontend_adds-on | 0.2.0 |
| reactive_agents | 0.11.0 |
| y_agents_plugins | 0.2.0 |
| y_memory_subsystem | 0.2.0 |

[Unreleased]: https://github.com/YSocialTwin/YSocial/compare/v4.0.0...HEAD
[4.0.0]: https://github.com/YSocialTwin/YSocial/compare/v3.0.0...v4.0.0
