"""Private mount namespace: per-device native CLI profiles, no host profile changes."""

import os
import subprocess
import sys
from pathlib import Path


def main():
    folder = Path(sys.argv[1]).resolve()
    root = Path("/opt/cloud-storage-network-lab/runs")
    if not folder.is_relative_to(root) or not (folder / "agent.json").exists():
        raise ValueError("Invalid laboratory device")
    private = folder / "home"
    private.mkdir(exist_ok=True, mode=0o700)
    # Caller MUST use unshare -m --propagation private before invoking this wrapper.
    if os.readlink("/proc/self/ns/mnt") == os.readlink("/proc/1/ns/mnt"):
        raise RuntimeError("Private mount namespace required")
    subprocess.run(["mount", "--bind", str(private), "/root"], check=True)
    if Path("/var/lib/rabbitmq").exists():
        import pwd

        account = pwd.getpwnam("rabbitmq")
        rabbit = private / "rabbit-home"
        rabbit.mkdir(exist_ok=True, mode=0o700)
        os.chown(rabbit, account.pw_uid, account.pw_gid)
        subprocess.run(["mount", "--bind", str(rabbit), "/var/lib/rabbitmq"], check=True)
    subprocess.run(["mount", "--bind", str(folder.parent / "hosts"), "/etc/hosts"], check=True)
    os.environ["PATH"] = "/opt/cloud-storage-selfhost-lab/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    os.execvpe(sys.argv[2], sys.argv[2:], os.environ)


if __name__ == "__main__":
    main()
