import os
import sys
from argparse import ArgumentParser


def start_app(
    db_type="sqlite",
    debug=False,
    host="localhost",
    port=8080,
    llm_backend=None,
    notebook=False,
    desktop_mode=False,
    development=False,
):
    import sys

    import nltk
    import requests

    os.environ["YSOCIAL_REGISTER_ATEXIT_CLEANUP"] = "1"
    from y_web import create_app, db
    from y_web.src.external_runtime import external_runtime_bootstrap_report

    # Ensure required NLTK data only when not running from PyInstaller bundle.
    # Avoid blocking startup on network: if already present, skip download;
    # if download fails, continue with a warning.
    if not getattr(sys, "frozen", False):
        try:
            nltk.data.find("sentiment/vader_lexicon.zip")
        except LookupError:
            try:
                nltk.download("vader_lexicon", quiet=True, raise_on_error=False)
            except Exception as exc:
                print(
                    f"Warning: could not download NLTK vader_lexicon ({exc}). Continuing startup."
                )

    # Parse and validate LLM backend
    llm_url = None
    if llm_backend is None:
        # No LLM backend specified - skip LLM configuration
        print("No LLM backend specified. LLM features will be disabled.")
    elif llm_backend == "ollama":
        llm_url = "http://127.0.0.1:11434/v1"
    elif llm_backend == "vllm":
        llm_url = "http://127.0.0.1:8000/v1"
    elif ":" in llm_backend:
        # Custom URL provided
        if not llm_backend.startswith("http"):
            llm_url = f"http://{llm_backend}/v1"
        else:
            llm_url = (
                llm_backend if llm_backend.endswith("/v1") else f"{llm_backend}/v1"
            )
    else:
        print(f"Error: Invalid LLM backend '{llm_backend}'")
        print("Valid options: 'ollama', 'vllm', or custom URL (host:port)")
        sys.exit(1)

    # Check if LLM server is reachable (only if backend is specified)
    if llm_backend is not None:
        try:
            # Try to reach the models endpoint
            models_url = (
                llm_url.replace("/v1", "/v1/models")
                if "/v1" in llm_url
                else f"{llm_url}/models"
            )
            response = requests.get(models_url, timeout=5)
            if response.status_code not in [
                200,
                404,
            ]:  # 404 is ok, means endpoint exists but no route
                print(
                    f"Warning: LLM server at {llm_url} responded with status {response.status_code}"
                )
        except requests.exceptions.RequestException as e:
            print(f"Error: Cannot reach LLM server at {llm_url}")
            print(f"Details: {e}")
            print("\nMake sure the LLM server is running before starting YSocial.")
            sys.exit(1)

    # Set the LLM backend and URL as environment variables for the app to use
    if llm_backend is not None:
        os.environ["LLM_BACKEND"] = llm_backend
        os.environ["LLM_URL"] = llm_url
    else:
        # Clear any existing LLM environment variables
        os.environ.pop("LLM_BACKEND", None)
        os.environ.pop("LLM_URL", None)

    app = create_app(db_type=db_type, desktop_mode=desktop_mode)
    runtime_bootstrap = external_runtime_bootstrap_report()
    print(
        "External runtime writable path:",
        runtime_bootstrap.get("writable_external_dir", "n/a"),
    )
    seeded_repos = runtime_bootstrap.get("seeded_repos") or []
    print(
        "External runtime startup seed:",
        ", ".join(seeded_repos) if seeded_repos else "none",
    )

    with app.app_context():
        from y_web.src.models import Exps

        exps = Exps.query.filter_by(status=1).all()
        for exp in exps:
            exp.status = 0
        db.session.commit()

    app.config["ENABLE_NOTEBOOK"] = notebook
    # Runtime-only flag (not part of the static config classes, same
    # convention as DESKTOP_MODE/ENABLE_NOTEBOOK): when set, every plugin
    # repository marked `is_private=True` in
    # y_web/src/external_runtime/registry.py becomes listable/installable
    # for every admin, bypassing the normal per-repo allow-list -- see
    # registry.py::runtime_visible_to_user for the single gate this flag
    # feeds. Off by default, so a production/packaged launch never
    # exposes private plugin repositories unless `--development` is
    # explicitly passed.
    app.config["DEVELOPMENT_MODE"] = development
    if development:
        print(
            "Development mode enabled: private plugin repositories are listable/installable."
        )

    # Once per start: plugins listed in the public plugin registry (cached copy
    # right away, fresh copy in the background; offline keeps the cache).
    try:
        from y_web.src.external_runtime.catalog import start_catalog_refresh

        start_catalog_refresh()
    except Exception:
        pass

    # Once per start: find out which "private" plugin repositories became public
    # (background, never delays start-up; offline keeps the last known state).
    try:
        import threading

        from y_web.src.external_runtime.registry import refresh_public_repos

        threading.Thread(
            target=lambda: refresh_public_repos(force=True),
            name="plugin-visibility-check",
            daemon=True,
        ).start()
    except Exception:
        pass

    # One request at a time keeps SQLite simple, so it is the default, except on
    # Windows: its web view is Chromium-based and opens idle "preconnect" sockets that
    # stall a single-threaded server. YSOCIAL_THREADED=1 / 0 (launcher: More options)
    # chooses explicitly.
    flag = os.environ.get("YSOCIAL_THREADED")
    if flag is None:
        threaded = os.name == "nt"
    else:
        threaded = flag.strip().lower() in ("1", "true", "yes", "on")
    options = {}
    if not threaded:
        from y_web.src.system.request_handler import IdleConnectionRequestHandler

        options["request_handler"] = IdleConnectionRequestHandler
    app.run(debug=debug, host=host, port=port, threaded=threaded, **options)


def _start_windows_stop_watcher():
    """Shut down cleanly when ``<data folder>/ysocial.stop`` appears (Windows only)."""
    import _thread
    import signal
    import threading
    import time

    from y_web.src.system.path_utils import get_home_path

    stop_file = os.path.join(get_home_path(), "ysocial.stop")
    try:
        os.remove(
            stop_file
        )  # a stale request from an earlier run must not stop this one
    except OSError:
        pass
    try:
        signal.signal(signal.SIGBREAK, lambda signum, frame: sys.exit(0))
    except (AttributeError, ValueError):
        pass

    def watch():
        while True:
            time.sleep(0.5)
            if os.path.exists(stop_file):
                try:
                    os.remove(stop_file)  # acknowledge: the launcher waits for this
                except OSError:
                    pass
                _thread.interrupt_main()  # KeyboardInterrupt in the main thread
                return

    threading.Thread(target=watch, name="stop-file-watcher", daemon=True).start()


def main(argv=None):
    """Command line entry point (the ``ysocial`` console script)."""
    # Windows redirects stdout to a legacy code page (cp1252): the Unicode symbols in the
    # start-up messages would then crash the process. Use UTF-8 here and in every child.
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    # Installed (wheel) runs: plugins and child tools must use this interpreter.
    from y_web.src.system.path_utils import _is_source_checkout, get_base_path

    if not getattr(sys, "frozen", False) and not _is_source_checkout(get_base_path()):
        os.environ.setdefault("YSOCIAL_PYTHON", sys.executable)
    # `kill <pid>` / the installer's Stop button send SIGTERM: exit through
    # SystemExit so the atexit cleanup (running experiments, Jupyter) runs.
    import signal

    signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(0))
    if os.name == "nt":
        # Windows has no SIGTERM delivery: the installer's Stop button drops a
        # "stop file" in the data folder; a watcher turns it into the same clean
        # shutdown as Ctrl+C (servers, simulators and Jupyter are stopped by atexit).
        _start_windows_stop_watcher()

    parser = ArgumentParser()

    parser.add_argument(
        "-x", "--host", default="localhost", help="host address to run the app on"
    )
    parser.add_argument("-y", "--port", default="8080", help="port to run the app on")
    parser.add_argument(
        "-d", "--debug", default=False, action="store_true", help="debug mode"
    )
    parser.add_argument(
        "-D",
        "--db",
        choices=["sqlite", "postgresql"],
        default="sqlite",
        help="Database type",
    )
    parser.add_argument(
        "-l",
        "--llm-backend",
        default=None,
        help="LLM backend to use: 'ollama', 'vllm', or custom URL (host:port). If not specified, LLM features will be disabled.",
    )
    parser.add_argument(
        "-n",
        "--no_notebook",
        action="store_false",
        help="Enable Jupyter Notebook server launch for experiments",
    )
    parser.add_argument(
        "-e",
        "--development",
        default=False,
        action="store_true",
        help=(
            "Development mode: list and allow installing/enabling plugin "
            "repositories marked private in the plugin registry. Off by "
            "default -- private plugins stay hidden and cannot be "
            "installed/enabled unless this flag is passed."
        ),
    )

    args = parser.parse_args(argv)

    try:
        from y_web.pyinstaller_utils.installation_id import (
            get_or_create_installation_id,
        )

        # This will create the ID on first run or load existing one
        installation_info = get_or_create_installation_id()
    except Exception as e:
        print(f"Warning: Could not initialize installation ID: {e}")

    start_app(
        db_type=args.db,
        debug=args.debug,
        host=args.host,
        port=args.port,
        llm_backend=args.llm_backend,
        notebook=args.no_notebook,
        development=args.development,
    )


if __name__ == "__main__":
    main()
