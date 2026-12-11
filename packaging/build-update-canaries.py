"""Create private, explicitly test-only good/broken native releases."""

import json
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

base = Path(".mesh-lab").resolve() / ("update-canaries-" + uuid.uuid4().hex)
base.mkdir()
proof = {"kind": "private test builds, never publish", "root": str(base), "versions": {}}
for version, broken in [("0.9.3", False), ("0.9.4", True)]:
    root = base / version
    package = root / "fresh_storage"
    shutil.copytree(Path("fresh_storage"), package, ignore=shutil.ignore_patterns("__pycache__"))
    init = package / "__init__.py"
    init.write_text(init.read_text().replace('"0.9.2"', json.dumps(version)))
    if broken:
        app = package / "app.py"
        text = app.read_text(encoding="utf-8")
        anchor = '    db = Database(root / ".server" / "storage.sqlite3")'
        assert anchor in text
        text = text.replace(
            anchor,
            anchor
            + '\n    with db.transaction() as connection:\n        connection.execute("DELETE FROM sessions")\n    (root / ".server" / "instance.id").write_text("failed test migration")\n    raise RuntimeError("Private deliberately broken test build")',
            1,
        )
        app.write_text(text, encoding="utf-8")
    entry = root / "entry.py"
    shutil.copyfile("packaging/fresh-entry.py", entry)
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--console",
        "--onedir",
        "--name",
        "CloudStorage",
        "--paths",
        str(root),
        "--add-data",
        str(package) + ";fresh_storage",
        "--collect-data",
        "textual",
        "--copy-metadata",
        "textual",
        "--copy-metadata",
        "rich",
        "--hidden-import",
        "win32timezone",
        "--distpath",
        str(root / "dist"),
        "--workpath",
        str(root / "build"),
        "--specpath",
        str(root),
        str(entry),
    ]
    with (root / "build.log").open("wb") as log:
        subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=True)
    bundle = root / "dist/CloudStorage"
    result = subprocess.run(
        [str(bundle / "CloudStorage.exe"), "--version"], capture_output=True, check=True
    )
    assert result.stdout.decode().strip().split()[-1] == version, result.stdout
    proof["versions"][version] = {"bundle": str(bundle), "broken": broken, "version_verified": True}
    Path(".mesh-lab/update-canaries.json").write_text(json.dumps(proof, indent=2))
    print("Prepared private test version " + version, flush=True)
print(json.dumps(proof))
