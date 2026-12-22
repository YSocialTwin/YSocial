"""
YSocial Web Application Initialization.

This module initializes the Flask application and configures database connections
for the YSocial platform. It supports both SQLite and PostgreSQL databases and
manages application lifecycle including subprocess cleanup on shutdown.

Key components:
- Flask app factory pattern (create_app)
- Database initialization and schema management via y_web.db_init
- Flask-Login user session management
- Blueprint registration for all routes
- Subprocess management for simulation clients
"""

import atexit
import json
import os
import sys


def _apply_ray_policy():
    """Fix the Ray exposure policy before any module imports Ray (Ray reads RAY_AUTH_MODE on import).

    Every Ray port stays on 127.0.0.1 and token authentication is on; the token lives in
    ``<data folder>/ray/auth_token``. See ``y_web/src/simulation/ray_security.py``. The data folder
    is resolved by loading ``path_utils`` on its own: ``y_web.src.system`` imports ``y_web.db``.
    """
    import importlib.util

    from y_web.src.simulation.ray_security import configure_ray_security_lenient

    ray_dir = None
    try:
        spec = importlib.util.spec_from_file_location(
            "_ysocial_path_utils_early",
            os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "src",
                "system",
                "path_utils.py",
            ),
        )
        path_utils = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(path_utils)
        ray_dir = os.path.join(path_utils.get_writable_path(), "ray")
    except (
        Exception
    ):  # noqa: BLE001 - a frozen build: the token goes to $YSOCIAL_HOME/ray
        ray_dir = None
    configure_ray_security_lenient(ray_dir=ray_dir)


_apply_ray_policy()

from flask import Flask  # noqa: E402
from flask_login import LoginManager
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import select

from y_web import legacy_names as _legacy_names

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


db = SQLAlchemy()
login_manager = LoginManager()
login_manager.login_view = "auth.login"


def background_workers_allowed(app):
    """Whether the application may start its periodic background threads (HPC log sync).

    They are not started when the app is built for tests (``TESTING``, or any run under pytest): the test fixtures
    wipe and rebuild the database while such a thread would still be reading it, which only produced errors in the
    logs ("no such table", deleted settings). Nothing changes outside tests.
    """
    return not app.config.get("TESTING") and "PYTEST_CURRENT_TEST" not in os.environ


def cleanup_db_jupyter_with_new_app():
    """
    Create a fresh app instance to get a valid app context, then run DB cleanup.
    Call this from the main runner's shutdown handler or as final step in atexit.
    """
    print("Cleaning up db...")

    # Stop the log sync scheduler
    try:
        from y_web.src.hpc.log_sync_scheduler import stop_log_sync_scheduler

        stop_log_sync_scheduler()
        print("Log sync scheduler stopped")
    except Exception as e:
        print(f"Failed to stop log sync scheduler: {e}")

    # Log service stop event
    try:
        from y_web.src.telemetry import Telemetry

        telemetry = Telemetry()
        telemetry.log_event({"action": "stop"})
    except Exception as e:
        print(f"Failed to log stop event: {e}")

    try:
        # Try to use existing app context first
        from flask import current_app

        try:
            # Check if we're already in an app context
            _ = current_app.name
            app_context_exists = True
            print("Using existing app context for cleanup")
        except RuntimeError:
            # No app context exists
            app_context_exists = False
            print("No existing app context, creating new app for cleanup")

        if app_context_exists:
            # Use existing context — db is the module-level SQLAlchemy instance
            from y_web.src.simulation.process_registry import stop_all_exps
            from y_web.src.system.jupyter_utils import stop_all_jupyter_instances

            stop_all_jupyter_instances()
            stop_all_exps()

            # Ensure changes are committed
            db.session.commit()
            db.session.close()
            print(
                "Database session committed and closed successfully (existing context)"
            )
        else:
            # Create a fresh app instance (use same DB_TYPE env var)
            from y_web import create_app

            # close both
            for dbms in ["sqlite", "postgresql"]:
                try:
                    app = create_app(dbms)
                    with app.app_context():
                        from y_web.src.simulation.process_registry import stop_all_exps
                        from y_web.src.system.jupyter_utils import (
                            stop_all_jupyter_instances,
                        )

                        stop_all_jupyter_instances()
                        stop_all_exps()
                        # For PostgreSQL, ensure changes are committed by explicitly closing the session
                        db.session.commit()
                        db.session.close()
                        print(
                            "Database session committed and closed successfully (new context)"
                        )
                except Exception:  # as e1:
                    # print(f"Error during DB cleanup with {dbms} app:", e1)
                    pass

    except Exception as e:
        print("Error during DB cleanup with fresh app:", e)
        import traceback

        traceback.print_exc()


def _is_simulation_subprocess():
    """Return True when running in a spawned simulation subprocess."""
    return os.environ.get("Y_SOCIAL_SUBPROCESS") == "1" or any(
        os.environ.get(flag) == "1" for flag in _legacy_names.SUBPROCESS_FLAGS
    )


def _should_register_cleanup_handler():
    """
    Register shutdown cleanup only for the real top-level YSocial app process.

    Importing ``y_web`` from tests, maintenance scripts, or ad hoc validation
    helpers must not implicitly arm a global atexit hook that stops active
    experiments.
    """
    return (
        os.environ.get("YSOCIAL_REGISTER_ATEXIT_CLEANUP") == "1"
        and not _is_simulation_subprocess()
    )


# Only register atexit handler for the opted-in main application process.
if _should_register_cleanup_handler():
    atexit.register(cleanup_db_jupyter_with_new_app)


def create_app(db_type="sqlite", desktop_mode=False, config_class=None):
    """
    Create and configure the Flask application (factory pattern).

    Initializes the application with database connections, authentication,
    and all route blueprints. Supports both SQLite and PostgreSQL backends.

    Args:
        db_type: Database type to use, either "sqlite" or "postgresql"
        desktop_mode: Whether the app is running in desktop mode with PyWebview
        config_class: Optional config class from y_web.config (auto-detected from
            FLASK_ENV if not provided)

    Returns:
        Configured Flask application instance

    Raises:
        ValueError: If unsupported db_type is provided
    """
    app = Flask(__name__, static_url_path="/static")

    # ------------------------------------------------------------------ #
    # Centralized configuration (y_web/config.py)                         #
    # ------------------------------------------------------------------ #
    from dotenv import load_dotenv

    from y_web.config import get_config

    load_dotenv()

    if config_class is None:
        config_class = get_config()

    app.config.from_object(config_class)

    # Without YSOCIAL_SECRET_KEY the development key was random at every start, which
    # logged everybody out (and voided "Remember me") on each restart: keep it on disk.
    if not os.environ.get("YSOCIAL_SECRET_KEY") and not app.config.get("TESTING"):
        from y_web.config import SECRET_KEY_FILE, load_or_create_secret_key
        from y_web.src.system.path_utils import get_writable_path

        stored_key = load_or_create_secret_key(get_writable_path(SECRET_KEY_FILE))
        if stored_key:
            app.config["SECRET_KEY"] = stored_key

    # Runtime-only settings (not part of static config classes)
    app.config["DESKTOP_MODE"] = desktop_mode

    # ------------------------------------------------------------------ #
    # Database engine configuration                                        #
    # ------------------------------------------------------------------ #
    from y_web.db_init import create_postgresql_db, create_sqlite_db

    if db_type == "sqlite":
        create_sqlite_db(app)
    elif db_type == "postgresql":
        create_postgresql_db(app)
    else:
        raise ValueError("Unsupported db_type, use 'sqlite' or 'postgresql'")

    db.init_app(app)
    login_manager.init_app(app)

    __import__("y_web.i18n", fromlist=["init_i18n"]).init_i18n(app)
    from y_web.src.agents.platform import ensure_population_username_type_column
    from y_web.src.models import Admin_users, User_mgmt

    with app.app_context():
        ensure_population_username_type_column()

    @login_manager.user_loader
    def load_user(user_id):
        """
        Load user by ID for Flask-Login session management.

        Supports both Admin_users (for admin/researcher) and User_mgmt (for regular users).
        Admin users are identified by 'admin_' prefix in the user_id.

        Args:
            user_id: User ID string to load (format: 'admin_<id>' for admins, '<id>' for regular users)

        Returns:
            Admin_users or User_mgmt object if found, None otherwise
        """
        user_id_str = user_id
        if user_id_str.startswith("admin_"):
            # Admin or researcher user
            admin_id = user_id_str.replace("admin_", "")
            return db.session.get(Admin_users, admin_id)
        else:
            # Regular experiment participant
            return db.session.get(User_mgmt, user_id)

    # Setup experiment context handler
    from y_web.src.experiment.context import (
        get_current_experiment_id,
        initialize_active_experiment_databases,
        setup_experiment_context,
        teardown_experiment_context,
    )

    @app.before_request
    def before_request_handler():
        """Setup experiment context and desktop mode for each request."""
        from y_web.src.system.role_gate import teacher_gate

        denied = (
            setup_experiment_context() or teacher_gate()
        )  # the gate runs after the context (see role_gate)
        if denied is not None:
            return denied

        # If in desktop mode, ensure webview window is accessible
        if app.config.get("DESKTOP_MODE"):
            try:
                from y_web.pyinstaller_utils.y_social_desktop import get_desktop_window

                window = get_desktop_window()
                if window:
                    app.config["WEBVIEW_WINDOW"] = window
            except ImportError:
                pass  # Desktop module not available

    @app.teardown_request
    def teardown_request_handler(exception=None):
        """Clean up database session and restore experiment context after each request."""
        # Explicitly remove the database session to ensure proper cleanup
        # This prevents session leaks and connection hangs, especially with SQLite
        db.session.remove()
        teardown_experiment_context(exception)

    __import__("y_web.src.system.prompt_packs", fromlist=["x"]).register_context(app)

    from y_web.src.system.template_context import register_template_context

    register_template_context(app)

    from y_web.src.agents.profile_pictures import picture_of_username

    app.jinja_env.globals["agent_picture"] = (
        picture_of_username  # the IM avatars show the agent's picture
    )

    from y_web.src.federation.availability import sdk_available

    app.jinja_env.globals["ws_sdk_available"] = (
        sdk_available  # the World Simulation menu hides without the YFederation plugin
    )

    from y_web.src.federation.service import world_simulation_of

    app.jinja_env.globals["world_simulation_of"] = (
        world_simulation_of  # badge and disabled commands of the members
    )

    from y_web.src.federation.quotes import federation_quote

    app.jinja_env.globals["federation_quote"] = (
        federation_quote  # attribution of shared content (P4)
    )

    def _ws_destinations(exp_id):
        """Where the logged-in person can also post (F8): empty unless enrolled in the World Simulation of the experiment."""
        try:
            from flask_login import current_user

            from y_web.src.federation.availability import sdk_available
            from y_web.src.federation.human_outbox import destinations_for

            if not sdk_available():
                return []

            return (
                destinations_for(exp_id, getattr(current_user, "id", None))
                if current_user.is_authenticated
                else []
            )
        except (
            Exception
        ):  # noqa: BLE001 - a composer never fails because of the federation
            return []

    app.jinja_env.globals["ws_destinations"] = _ws_destinations

    def _ws_pending(exp_id):
        """What others cross-posted to the logged-in person's stopped platform (P7); empty for everybody else."""
        try:
            from flask_login import current_user

            from y_web.src.federation.availability import sdk_available
            from y_web.src.federation.pending_notice import pending_for

            if not sdk_available():
                return []

            return (
                pending_for(exp_id, getattr(current_user, "id", None))
                if current_user.is_authenticated
                else []
            )
        except Exception:  # noqa: BLE001 - a page never fails because of the federation
            return []

    app.jinja_env.globals["ws_pending"] = _ws_pending

    def _ws_profile_badges(exp_id, account_id):
        """The other platforms where the account of a profile page takes part (World Simulation); empty elsewhere."""
        try:
            from y_web.src.federation.availability import sdk_available
            from y_web.src.federation.profile_badges import badges_for

            if not sdk_available():
                return []
            return badges_for(exp_id, account_id)
        except (
            Exception
        ):  # noqa: BLE001 - a profile page never fails because of the federation
            return []

    app.jinja_env.globals["ws_profile_badges"] = _ws_profile_badges

    def _ws_origin(exp_id, local_id):
        """Where a cross-posted post, photo or message comes from (World Simulation); None elsewhere."""
        try:
            from y_web.src.federation.backlinks import origin_for

            return origin_for(exp_id, local_id)
        except Exception:  # noqa: BLE001 - a page never fails because of the federation
            return None

    def _ws_copies(exp_id, local_id):
        """Where a post, photo or message was cross-posted to (World Simulation); empty elsewhere."""
        try:
            from y_web.src.federation.backlinks import copies_for

            return copies_for(exp_id, local_id)
        except Exception:  # noqa: BLE001
            return []

    app.jinja_env.globals["ws_origin"] = _ws_origin
    app.jinja_env.globals["ws_copies"] = _ws_copies

    # the platforms of installed repositories add their views to the blueprints of the core, so they are found
    # first; their templates, static files and own blueprints follow the registration
    from y_web.platforms.discovery import discover_platforms
    from y_web.platforms.extension import install_platform_extensions
    from y_web.src.external_runtime.catalog import load_catalog_for_startup

    if not app.config.get("TESTING"):
        load_catalog_for_startup()  # before any plugin is looked up

    for repo_key, problems in discover_platforms().items():
        for problem in problems:
            app.logger.warning("[platform repository %s] %s", repo_key, problem)

    from y_web.routes import register_blueprints

    register_blueprints(app)

    install_platform_extensions(app)

    # the recommenders the platforms declare join the catalogue the selectors list
    try:
        from y_web.platforms.recsys_catalog import ensure_catalog

        with app.app_context():
            ensure_catalog()
    except Exception as exc:  # noqa: BLE001
        app.logger.warning("[platform recommenders] %s", exc)

    from y_web.src.system.avatars_store import ensure_avatars, register_avatar_route

    register_avatar_route(app)
    ensure_avatars()

    # profile pictures whose generation a shutdown interrupted continue where they stopped
    from y_web.src.agents.profile_pictures import resume_later

    resume_later(app)

    # ------------------------------------------------------------------
    # Frontend plugin suites (e.g. Frontend Adds-on) — registered ONLY for suites
    # that are installed under external/<repo> AND pass manifest validation.
    # A suite that is absent, partially installed, or fails validation
    # contributes zero routes/blueprints: this is the app-startup half of
    # the "zero impact when not installed" guarantee (the per-experiment
    # enable/disable half is enforced per-request inside each module's own
    # blueprint — see external/frontend_adds-on/modules/*/backend).
    # ------------------------------------------------------------------
    try:
        from y_web.src.external_runtime.plugin_loader import (
            register_frontend_plugin_suites,
        )

        _frontend_plugin_report = register_frontend_plugin_suites(app)
        for _repo_key, _suite_report in _frontend_plugin_report.get(
            "suites", {}
        ).items():
            if _suite_report.get("installed"):
                if _suite_report.get("valid"):
                    print(
                        f"✓ Frontend plugin suite '{_repo_key}': "
                        f"{len(_suite_report.get('registered_modules', []))} module(s) registered"
                    )
                else:
                    print(
                        f"⚠ Frontend plugin suite '{_repo_key}' is installed but failed validation: "
                        f"{_suite_report.get('errors')}"
                    )
    except Exception as e:
        print(f"Failed to load frontend plugin suites: {e}")

    # ------------------------------------------------------------------
    # Backend settings plugin suites (e.g. Scenario Design) — structurally
    # parallel to the frontend plugin suites above, but admin-only authoring
    # tools that are always active once installed and valid (no per-
    # experiment enable/disable, no entry in /admin/frontend_settings).
    # ------------------------------------------------------------------
    try:
        from y_web.src.external_runtime.backend_plugins import (
            print_backend_plugin_report,
            register_backend_plugin_suites,
        )

        print_backend_plugin_report(register_backend_plugin_suites(app))
    except Exception as e:
        print(f"Failed to load backend settings plugin suites: {e}")

    # Backend settings suite sidebar visibility (e.g. Scenario Design):
    # body lives in src/external_runtime/backend_plugins.py, not inline
    # here, to keep this factory function's line count down (see
    # y_web/tests/test_phase11_db_init_package.py::
    # test_y_web_init_line_count_reduced).
    from y_web.src.external_runtime.backend_plugins import (
        inject_backend_plugin_visibility,
    )

    app.context_processor(inject_backend_plugin_visibility)

    @app.after_request
    def _no_store_dynamic_responses(response):
        # Embedded web views (the desktop app) cache GET responses heuristically, so a
        # list fetched right after a change (e.g. a new page) came back stale. Dynamic
        # JSON/HTML is never cached; static files and explicit policies are untouched.
        if "Cache-Control" not in response.headers and (
            response.mimetype in ("application/json", "text/html")
        ):
            response.headers["Cache-Control"] = "no-store"
        return response

    from y_web.src.system.startup_migrations import run_startup_migrations

    run_startup_migrations(app, db_type)

    # Optional per-suite schema migrations (manifest key "schema_module"),
    # run after the core Alembic upgrade. Never raises.
    from y_web.src.external_runtime.backend_plugins import (
        run_backend_plugin_schema_migrations,
    )

    run_backend_plugin_schema_migrations(app)

    from y_web.platforms.discovery import run_platform_schema_migrations

    run_platform_schema_migrations(app)

    # Log service start event
    try:
        from y_web.src.telemetry import Telemetry

        telemetry = Telemetry()
        telemetry.log_event({"action": "start"})
    except Exception as e:
        print(f"Failed to log start event: {e}")

    # Start the log sync scheduler for automatic periodic log reading
    if background_workers_allowed(app):
        try:
            from y_web.src.hpc.log_sync_scheduler import init_log_sync_scheduler

            init_log_sync_scheduler(app)
            print("✓ Log sync scheduler started")
        except Exception as e:
            print(f"Failed to start log sync scheduler: {e}")

    # Start the experiment schedule monitor for automatic group advancement
    try:
        from y_web.src.experiment.schedule_monitor import (
            init_experiment_schedule_monitor,
        )

        init_experiment_schedule_monitor(app)
        print("✓ Experiment schedule monitor started")
    except Exception as e:
        print(f"Failed to start experiment schedule monitor: {e}")

    return app
