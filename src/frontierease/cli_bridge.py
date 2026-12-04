"""Private in-sandbox TCP-to-Unix relay launcher; not a public CLI adapter.

The parent supplies this fixed helper and argv. The Unix server on the host
has exactly one configured destination; the child has no host network access.
"""

from __future__ import annotations

import asyncio
import sys


async def main() -> int:
    socket_path, port, *command = sys.argv[1:]
    connections: set[asyncio.Task[None]] = set()

    async def connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            connections.add(task)
        remote = None
        try:
            remote_reader, remote = await asyncio.open_unix_connection(socket_path)

            async def copy(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
                while block := await source.read(65536):
                    target.write(block)
                    await target.drain()

            transfers = [asyncio.create_task(copy(reader, remote)), asyncio.create_task(copy(remote_reader, writer))]
            try:
                done, _ = await asyncio.wait(transfers, return_when=asyncio.FIRST_COMPLETED)
                for finished in done:
                    finished.result()
            finally:
                for transfer in transfers:
                    transfer.cancel()
                await asyncio.gather(*transfers, return_exceptions=True)
        except OSError:
            pass
        finally:
            writer.close()
            if remote is not None:
                remote.close()
            if task is not None:
                connections.discard(task)

    server = await asyncio.start_server(connect, "127.0.0.1", int(port), limit=65536)
    try:
        process = await asyncio.create_subprocess_exec(*command)
        return await process.wait()
    finally:
        server.close()
        await server.wait_closed()
        for task in tuple(connections):
            task.cancel()
        await asyncio.gather(*tuple(connections), return_exceptions=True)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
