import argparse

import uvicorn

from .dashboard import create_lab_app

parser = argparse.ArgumentParser(description="Cloud Storage Network Lab — изолированные устройства")
parser.add_argument("--port", type=int, default=9030)
args = parser.parse_args()
uvicorn.run(create_lab_app(port=args.port), host="127.0.0.1", port=args.port, access_log=False)
