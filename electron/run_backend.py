"""PyInstaller entry point for the packaged desktop backend.

Not backend/local_api/main.py's own __main__ block: that block passes
uvicorn.run("main:app", reload=True, ...), which re-imports a module named
"main" and spawns a reload watcher subprocess — both of which assume a
normal `python main.py` invocation, not a frozen PyInstaller executable.
This wrapper runs the same app object directly, with reload disabled.
"""

import importlib
import os
import sys

# Modules the scheduler loads by name with importlib, so importing the app
# below does not reach them. `--check-imports` (used by electron/smoke_test.mjs
# against the frozen exe) imports them and exits, so a module that is bundled
# but cannot import (e.g. a transitive dependency PyInstaller missed) fails the
# build rather than the user's scheduler. Opt-in; normal startup is unchanged.
IMPORT_PROBE_MODULES = ("backend.bots.jobs.price_refresh",)

if "--check-imports" in sys.argv[1:]:
    for _name in IMPORT_PROBE_MODULES:
        importlib.import_module(_name)
        print(f"[check-imports] imported {_name}")
    sys.exit(0)

# backend/logging_setup.py's fileHandler writes to 'logs/backend.log'
# relative to the process cwd (backend/logging.ini), which create_app()
# below opens eagerly at import time. Neither a fresh dev checkout nor the
# packaged exe's resources/backend directory (set as cwd by electron/main.js)
# ships that folder, so it must exist before backend.local_api.main is
# imported.
os.makedirs("logs", exist_ok=True)

from backend.local_api.main import app  # noqa: E402

if __name__ == "__main__":
    import uvicorn

    # electron/main.js picks a free port at startup (falling back off 8000
    # if something else already holds it -- see findFreeBackendPort()) and
    # passes it here via PORT rather than hardcoding 8000, so a busy port no
    # longer blocks the app from starting at all (nestfeather-advanced#71).
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")
