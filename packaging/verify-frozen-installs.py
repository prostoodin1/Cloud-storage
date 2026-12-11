import hashlib
import json
import os
import shutil
import subprocess
import time
import urllib.request
import uuid
from pathlib import Path

from fresh_storage import __version__
from fresh_storage.manager import ServerController, create_profile
from fresh_storage.tui import free_port

root = Path('.mesh-lab').resolve() / ('frozen-' + uuid.uuid4().hex)
root.mkdir()
source = Path('dist/CloudStorage').resolve()
instances = []
proof = {'kind': 'two separate portable Windows installs; Inno installer compiled, not installed into user registry', 'instances': []}
environment = dict(os.environ, SMTP_HOST='127.0.0.1', SMTP_PORT='9', SMTP_FROM='test@example.com', SMTP_USER='test', SMTP_PASSWORD='fixture-unused')

def wait_running(process, controller):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError('Frozen server exited: ' + str(process.returncode))
        try:
            value = controller.request('/status')
            if value['state'] == 'running':
                return value
        except (OSError, ValueError, ConnectionError):
            pass
        time.sleep(0.1)
    raise RuntimeError('Frozen server did not become ready')

try:
    for index in range(2):
        folder = root / str(index + 1)
        bundle = folder / 'program'
        shutil.copytree(source, bundle)
        config, state, files = folder / 'server.json', folder / 'state', folder / 'files'
        port = free_port()
        create_profile(config, 'Frozen ' + str(index + 1), state, [files], port, f'http://127.0.0.1:{port}')
        owned = files / 'preserve-owner-file.txt'
        owned.write_text('Owner data ' + str(index))
        original = hashlib.sha256(config.read_bytes()).hexdigest()
        log = (folder / 'process.log').open('wb')
        command = [str(bundle / 'CloudStorage.exe'), '--config', str(config), '--managed']
        process = subprocess.Popen(command, env=environment, stdin=subprocess.DEVNULL, stdout=log, stderr=log, creationflags=subprocess.CREATE_NO_WINDOW)
        controller = ServerController(config)
        instances.append((process, controller, log))
        wait_running(process, controller)
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=5) as response:
            health = json.load(response)
        assert health['version'] == __version__
        ident = (state / '.server/instance.id').read_text().strip()
        controller.stop()
        assert process.wait(15) == 0
        # A second launch of the actual frozen program must retain identity/config/data.
        process = subprocess.Popen(command, env=environment, stdin=subprocess.DEVNULL, stdout=log, stderr=log, creationflags=subprocess.CREATE_NO_WINDOW)
        instances[-1] = (process, controller, log)
        wait_running(process, controller)
        assert (state / '.server/instance.id').read_text().strip() == ident
        assert hashlib.sha256(config.read_bytes()).hexdigest() == original
        assert owned.read_text() == 'Owner data ' + str(index)
        proof['instances'].append({'version': health['version'], 'instance_id': ident, 'port': port, 'restart_preserved_identity': True, 'config_unchanged': True, 'owner_file_unchanged': True})
    assert proof['instances'][0]['instance_id'] != proof['instances'][1]['instance_id']
    proof['success'] = True
finally:
    for process, controller, log in instances:
        if process.poll() is None:
            try:
                controller.stop()
                process.wait(15)
            except Exception:
                process.terminate()
                process.wait(5)
        log.close()
    Path('.mesh-lab/frozen-installs-proof.json').write_text(json.dumps(proof, indent=2))
print(json.dumps(proof))
