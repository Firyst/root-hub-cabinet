import asyncio
import json
from contextlib import suppress

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from .models import VirtualMachine
from .proxmox import ProxmoxError
from .proxmox_console import prepare_console


@database_sync_to_async
def owned_vmid(user, pk):
    return VirtualMachine.objects.filter(owner=user, owner__is_active=True, pk=pk, deletion_requested_at__isnull=True).exclude(
        status__in=(VirtualMachine.Status.CREATING, VirtualMachine.Status.CREATE_FAILED),
    ).exclude(configuration_change__pending=True).values_list("vmid", flat=True).first()


class VirtualMachineConsole(AsyncWebsocketConsumer):
    upstream = None
    upstream_reader = None
    access_monitor = None

    async def connect(self):
        user = self.scope["user"]
        if not user.is_authenticated:
            await self.close(code=4403)
            return
        vmid = await owned_vmid(user, self.scope["url_route"]["kwargs"]["pk"])
        if vmid is None:
            await self.close(code=4403)
            return

        await self.accept()
        try:
            url, cookie, password, ssl_context = await asyncio.to_thread(prepare_console, vmid)
            self.upstream = await connect(
                url, ssl=ssl_context, additional_headers={"Cookie": cookie},
                subprotocols=["binary"], proxy=None, open_timeout=5, close_timeout=2,
                max_size=16 * 1024 * 1024,
            )
        except ProxmoxError as error:
            await self.send(text_data=json.dumps({"error": str(error)}))
            await self.close(code=1011)
            return
        except (OSError, TimeoutError, WebSocketException):
            await self.send(text_data=json.dumps({"error": "Консоль Proxmox недоступна."}))
            await self.close(code=1011)
            return

        if await owned_vmid(user, self.scope["url_route"]["kwargs"]["pk"]) != vmid:
            await self.upstream.close()
            await self.close(code=4403)
            return
        await self.send(text_data=json.dumps({"password": password}))
        self.upstream_reader = asyncio.create_task(self.forward_upstream())
        self.access_monitor = asyncio.create_task(self.watch_access(user, vmid))

    async def watch_access(self, user, vmid):
        pk = self.scope["url_route"]["kwargs"]["pk"]
        while True:
            await asyncio.sleep(3)
            if await owned_vmid(user, pk) != vmid:
                await self.close(code=4403)
                return

    async def receive(self, text_data=None, bytes_data=None):
        if bytes_data is not None and self.upstream is not None:
            try:
                await self.upstream.send(bytes_data)
            except WebSocketException:
                await self.close(code=1011)

    async def forward_upstream(self):
        try:
            async for frame in self.upstream:
                if not isinstance(frame, bytes):
                    await self.close(code=1003)
                    return
                await self.send(bytes_data=frame)
        except (OSError, WebSocketException):
            await self.close(code=1011)
        else:
            await self.close()

    async def disconnect(self, code):
        for task in (self.access_monitor, self.upstream_reader):
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError, OSError):
                    await task
        if self.upstream is not None:
            await self.upstream.close()
