"""Isolated process fixture. Never packaged or used by the normal server CLI."""

import argparse
import json
from pathlib import Path

import uvicorn

from fresh_storage.app import create_app
from fresh_storage.profile import load_profile
from fresh_storage.settings import Settings


class FileMailbox:
    def __init__(self, path):
        self.path = path

    def send(self, email, purpose, link):
        self.path.write_text(
            json.dumps({"email": email, "purpose": purpose, "link": link}), encoding="utf-8"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    settings = Settings(
        args.directory, public_url=f"http://127.0.0.1:{args.port}", minimum_free_bytes=0
    )
    if args.config:
        settings, _, _, _ = load_profile(args.config)
    app = create_app(settings, FileMailbox(args.directory.parent / "mailbox.json"))
    if settings.mesh_config:
        from fresh_storage.mesh import MeshNode

        app.state.mesh_node = MeshNode(settings.mesh_config, args.port)
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False, log_level="error")
