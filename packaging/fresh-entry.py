"""Console entry point for the standalone Windows distribution."""

import multiprocessing
import os
import sys
from pathlib import Path

if __name__ == "__main__":
    multiprocessing.freeze_support()
    from fresh_storage.deployment import dispatch_launcher

    dispatch_launcher()
    from fresh_storage.cli import main

    if len(sys.argv) == 1:
        state = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "CloudStorageFresh"
        sys.argv.extend(["--tui", "--config", str(state / "server.json")])
    raise SystemExit(main())
