"""A host-side HTTPS (CONNECT) proxy that only tunnels to an allowlist of hosts.

Used by the CLI agents (claude, codex), which run inside the player's container: during the agent's turn the
container's internet is off (internet_control.turn_off_internet), except for this proxy on the Docker bridge,
so the CLI can reach its model API and nothing else. TLS runs end to end through the tunnel. Every connection,
allowed or refused, is appended to the log file.
"""

import asyncio
import fnmatch
import re
import threading
import time
from pathlib import Path


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> int:
    total = 0
    try:
        while data := await reader.read(65536):
            total += len(data)
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        writer.close()
    return total


class EgressProxy:
    """Listens on (`host`, a free port) and tunnels only to `allowed` destinations: "host:port" patterns,
    where * stands for any part of a host name (e.g. "api.anthropic.com:443", "*.example.com:443")."""

    def __init__(self, host: str, allowed: list[str], log: Path):
        self.host, self.allowed, self.log = host, [a.lower() for a in allowed], log
        self.port: int = 0
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._serve, name="egress-proxy", daemon=True)
        self._thread.start()
        self._ready.wait(10)
        if self._error is not None or not self.port:
            raise RuntimeError(f"Could not start the egress proxy on {host}: {self._error}")

    def _note(self, line: str) -> None:
        with open(self.log, "a") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {line}\n")

    def _serve(self) -> None:
        asyncio.set_event_loop(self._loop)

        async def start():
            self._server = await asyncio.start_server(self._handle, self.host, 0)
            self.port = self._server.sockets[0].getsockname()[1]

        try:
            self._loop.run_until_complete(start())
        except BaseException as e:
            self._error = e
            return
        finally:
            self._ready.set()
        self._loop.run_forever()
        self._loop.close()

    async def _shutdown(self) -> None:
        """Stop listening and close any tunnels still open (e.g. a CLI's keep-alive connection)."""
        self._server.close()
        tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
        except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
            writer.close()
            return
        method, target = (head.split(b"\r\n", 1)[0].decode(errors="replace").split(" ") + ["", ""])[:2]
        if method != "CONNECT" or not self.allows(target):
            self._note(f"refused {method} {target}")
            writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            writer.close()
            return
        host, port = target.rsplit(":", 1)
        try:
            up_reader, up_writer = await asyncio.wait_for(asyncio.open_connection(host, int(port)), 30)
        except (TimeoutError, OSError) as e:
            self._note(f"failed {target}: {e}")
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            writer.close()
            return
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        self._note(f"opened {target}")
        sent, received = await asyncio.gather(_pipe(reader, up_writer), _pipe(up_reader, writer))
        self._note(f"closed {target}: {sent} bytes up, {received} down")

    def allows(self, target: str) -> bool:
        host, _, port = target.lower().rpartition(":")
        return bool(re.fullmatch(r"[a-z0-9.-]+", host)) and any(
            fnmatch.fnmatchcase(host, pattern.rpartition(":")[0]) and port == pattern.rpartition(":")[2]
            for pattern in self.allowed
        )

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def stop(self) -> None:
        try:
            asyncio.run_coroutine_threadsafe(self._shutdown(), self._loop).result(5)
        except Exception:
            pass  # stopping anyway
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)
