"""Forward TCP only to loopback bindings of running Root Hub containers."""
import asyncio
import json
import os
from uuid import UUID

HOST = "192.168.100.101"
PROXY = "192.168.100.1"
PUBLIC = range(41011, 41020)
INTERNAL = range(21000, 21100)
LABEL = "org.roothub.task.attempt"


def bindings(rows):
    result = {}
    for row in rows:
        identity = row["Labels"][LABEL]
        if str(UUID(identity)) != identity or "root-hub-task-" + identity not in row["Names"]:
            continue
        for entry in row.get("Ports") or []:
            if entry.get("host_ip") != "127.0.0.1" or entry.get("protocol") != "tcp":
                continue
            for offset in range(min(entry.get("range", 1), 5)):
                port = entry["host_port"] + offset
                if port in PUBLIC or port in INTERNAL:
                    result[port] = identity
    return result


async def copy(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    writer.write_eof()


async def forward(client, writer):
    port = writer.get_extra_info("sockname")[1]
    upstream = None
    try:
        if port in INTERNAL and writer.get_extra_info("peername")[0] != PROXY:
            return
        reader, upstream = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port, local_addr=("127.0.0.2", 0)), 3)
        async with asyncio.TaskGroup() as group:
            group.create_task(copy(client, upstream))
            group.create_task(copy(reader, writer))
    except* (OSError, TimeoutError, RuntimeError):
        pass
    finally:
        writer.close()
        if upstream:
            upstream.close()


async def discover():
    proc = await asyncio.create_subprocess_exec(
        "/usr/bin/podman", "ps", "--filter", "label="+LABEL, "--format", "json",
        stdout=asyncio.subprocess.PIPE)
    try:
        data, _ = await asyncio.wait_for(proc.communicate(), 6)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    if proc.returncode:
        raise RuntimeError("Podman unavailable")
    return bindings(json.loads(data))


async def serve():
    servers = {}
    while True:
        desired = await discover()
        for port, (identity, server) in list(servers.items()):
            if desired.get(port) != identity:
                server.close()
                await server.wait_closed()
                del servers[port]
        for port, identity in desired.items():
            if port not in servers:
                try:
                    server = await asyncio.start_server(forward, HOST, port)
                except OSError as exc:
                    print(exc, flush=True)
                else:
                    servers[port] = (identity, server)
        await asyncio.sleep(2)


if __name__ == "__main__":
    os.environ["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    asyncio.run(serve())
