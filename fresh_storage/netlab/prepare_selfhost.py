"""Prepare pinned native tools for the private WSL self-hosting laboratory."""

import argparse
import hashlib
import json
import os
import subprocess
import tarfile
import urllib.request
from pathlib import Path

TOOLS = {
    "zrok2": {
        "version": "2.0.12",
        "url": "https://github.com/openziti/zrok/releases/download/v2.0.12/zrok_2.0.12_linux_amd64.tar.gz",
        "archive": "36ef9f8637ca241d50a9af5055e6625cca66dea58ee4b77863ace6638c8e9302",
        "binary": "f3f8935500253d85ae715ced15faa8203f509442b87772201b01641a34a0b47f",
    },
    "ziti": {
        "version": "2.0.9",
        "url": "https://github.com/openziti/ziti/releases/download/v2.0.9/ziti-linux-amd64-2.0.9.tar.gz",
        "archive": "630b08e9ae6a3d0e2d95397983fd53794edc4b1f413efbcd03b50869f1fd3c7c",
        "binary": "2a37bbc4962e366694bb5ead8159cc315f648467d2c9637c5f0d72cfecc81381",
    },
}
UBUNTU_MANIFEST = "sha256:b7521181b30c566b297c6b60a0a59124213353c05552c67c76285ffef2866486"
UBUNTU_LAYER = "245c91b0e5fdf53496508e0512203aedfb2d8e88a84e17c78745832cfec9fa71"
LIBRARIES = {
    "ld-linux-x86-64.so.2",
    "libc.so.6",
    "libdl.so.2",
    "libpthread.so.0",
    "libresolv.so.2",
    "libm.so.6",
    "libnss_dns.so.2",
    "libnss_files.so.2",
    "libgcc_s.so.1",
}


def download(url, sha, destination, headers=None):
    if destination.exists() and hashlib.sha256(destination.read_bytes()).hexdigest() == sha:
        return
    partial = destination.with_suffix(".partial")
    try:
        request = urllib.request.Request(url, headers=headers or {})
        with urllib.request.urlopen(request, timeout=60) as response, partial.open("wb") as stream:
            total = 0
            while block := response.read(1024**2):
                total += len(block)
                if total > 256 * 1024**2:
                    raise ValueError("Self-hosted tool download too large")
                stream.write(block)
        if hashlib.sha256(partial.read_bytes()).hexdigest() != sha:
            raise ValueError("Self-hosted tool SHA-256 mismatch")
        os.replace(partial, destination)
    finally:
        partial.unlink(missing_ok=True)


def prepare(distro, cache):
    cache.mkdir(parents=True, exist_ok=True)
    for name, value in TOOLS.items():
        archive = cache / (name + ".tar.gz")
        download(value["url"], value["archive"], archive)
        with tarfile.open(archive) as tar:
            member = next(m for m in tar if m.isfile() and Path(m.name).name == name)
            if member.size > 256 * 1024**2:
                raise ValueError("Self-hosted executable too large")
            data = tar.extractfile(member).read()
        if hashlib.sha256(data).hexdigest() != value["binary"]:
            raise ValueError("Self-hosted executable SHA-256 mismatch")
        (cache / name).write_bytes(data)
    glibc = cache / "glibc"
    glibc.mkdir(exist_ok=True)
    layer = cache / ("ubuntu-" + UBUNTU_LAYER + ".tar.gz")
    if not layer.exists() or hashlib.sha256(layer.read_bytes()).hexdigest() != UBUNTU_LAYER:
        with urllib.request.urlopen(
            "https://auth.docker.io/token?service=registry.docker.io&scope=repository:library/ubuntu:pull",
            timeout=20,
        ) as response:
            token = json.load(response)["token"]
        download(
            "https://registry-1.docker.io/v2/library/ubuntu/blobs/sha256:" + UBUNTU_LAYER,
            UBUNTU_LAYER,
            layer,
            {"Authorization": "Bearer " + token},
        )
    # Extract regular library files only. No tar paths or symlinks are installed.
    with tarfile.open(layer) as tar:
        for member in tar:
            name = Path(member.name).name
            if (
                member.isfile()
                and name in LIBRARIES
                and ("x86_64-linux-gnu" in member.name or member.name.startswith("lib64/"))
            ):
                (glibc / name).write_bytes(tar.extractfile(member).read())
    if {p.name for p in glibc.iterdir()} != LIBRARIES:
        raise ValueError("Incomplete private glibc runtime")
    subprocess.run(
        [
            "wsl.exe",
            "-d",
            distro,
            "-u",
            "root",
            "--exec",
            "sh",
            "-lc",
            "/sbin/apk add --no-cache rabbitmq-server=4.2.7-r0 bash curl openssl gcompat",
        ],
        check=True,
        timeout=300,
    )
    source = subprocess.check_output(
        ["wsl.exe", "-d", distro, "--exec", "wslpath", "-a", "-u", str(cache.resolve())],
        text=True,
        timeout=10,
    ).strip()
    wrapper = '#!/bin/sh\nexec /opt/cloud-storage-selfhost-lab/glibc/ld-linux-x86-64.so.2 --library-path /opt/cloud-storage-selfhost-lab/glibc /opt/cloud-storage-selfhost-lab/bin/zrok2.real "$@"\n'
    # Python literals, not shell interpolation. Re-running never truncates an in-use executable.
    script = f"""from pathlib import Path
import hashlib,os,json
source=Path({source!r});root=Path('/opt/cloud-storage-selfhost-lab');p=root/'bin';p.mkdir(parents=True,exist_ok=True)
def install(source,target,mode=0o755):
 data=source.read_bytes()
 if target.exists() and target.read_bytes()==data:return
 temp=target.with_suffix('.new');temp.write_bytes(data);temp.chmod(mode);os.replace(temp,target)
install(source/'ziti',p/'ziti');install(source/'zrok2',p/'zrok2.real')
g=root/'glibc';g.mkdir(exist_ok=True)
for path in (source/'glibc').iterdir():install(path,g/path.name)
temp=p/'zrok2.new';temp.write_text({wrapper!r});temp.chmod(0o755);os.replace(temp,p/'zrok2')
(root/'versions.json').write_text(json.dumps({{ 'tools':{TOOLS!r},'ubuntu_manifest':{UBUNTU_MANIFEST!r},'ubuntu_layer':{UBUNTU_LAYER!r} }},indent=2))
"""
    subprocess.run(
        ["wsl.exe", "-d", distro, "-u", "root", "--exec", "python3", "-"],
        input=script,
        text=True,
        check=True,
        timeout=30,
    )
    print(
        "Self-hosted zrok2/OpenZiti laboratory tools are ready; no services or public ports were started."
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--distro", default="CloudStorageBeta8Lab")
    parser.add_argument("--cache", type=Path, default=Path(".tools/selfhost-linux"))
    args = parser.parse_args()
    prepare(args.distro, args.cache)


if __name__ == "__main__":
    main()
