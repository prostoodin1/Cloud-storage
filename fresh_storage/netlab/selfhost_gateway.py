"""Lab-only TLS terminator. Production deployment uses the official Caddy stack."""

import asyncio
import json
import ssl
import sys
from contextlib import suppress
from pathlib import Path


async def run(path):
    config = json.loads(path.read_text())
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(config["cert"], config["key"])

    async def accept(reader, writer):
        backend = None
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            host = next(
                (
                    line[5:].strip().decode("ascii").split(":")[0]
                    for line in header.split(b"\r\n")
                    if line.lower().startswith(b"host:")
                ),
                "",
            )
            port = config["hosts"].get(host)
            if not port:
                writer.write(
                    b"HTTP/1.1 421 Misdirected Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
                )
                await writer.drain()
                return
            remote, backend = await asyncio.open_connection("127.0.0.1", port)
            backend.write(header)
            await backend.drain()

            async def copy(source, target):
                while data := await source.read(65536):
                    target.write(data)
                    await target.drain()
                with suppress(OSError, NotImplementedError):
                    target.write_eof()

            jobs = [
                asyncio.create_task(copy(reader, backend)),
                asyncio.create_task(copy(remote, writer)),
            ]
            try:
                await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in jobs:
                    task.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
        except (
            OSError,
            ValueError,
            TimeoutError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ):
            pass
        finally:
            writer.close()
            if backend:
                backend.close()

    server = await asyncio.start_server(accept, "0.0.0.0", 443, ssl=context)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(run(Path(sys.argv[1])))
