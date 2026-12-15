"""FastMCP schemas: all device responses are JSON objects, never raw CLI text."""
import asyncio
import importlib.metadata
import sys
from typing import Annotated, Literal

from fastmcp import FastMCP
from pydantic import Field

from .backend import Backend, error_response
from .models import Response
from .runner import ROOT

UDID = Annotated[str, Field(min_length=1, max_length=128, pattern=r'^[A-Za-z0-9-]+$')]
Timeout = Annotated[float, Field(gt=0, le=120)]
READ = {'readOnlyHint': True, 'destructiveHint': False, 'idempotentHint': True, 'openWorldHint': False}
WRITE = {'readOnlyHint': False, 'destructiveHint': False, 'idempotentHint': False, 'openWorldHint': False}
DESTRUCTIVE = {'readOnlyHint': False, 'destructiveHint': True, 'idempotentHint': False, 'openWorldHint': True}


def create_server(backend: Backend | None = None) -> FastMCP:
    backend = backend or Backend(cache_path=ROOT / 'operations' / 'identity.json')
    mcp = FastMCP('idevice-mcp', instructions=(
        'Every response includes ecid and build, with null and reason if unknown. '
        'Always pass the exact UDID; recovery/DFU queries use target_ecid. '
        'DFU is only successful when after.mode=dfu and verified=true for the same ECID. '
        'enter_dfu observes and guides physical entry, it is not a universal software DFU command. '
        'Restoration mutates firmware and may erase data: only call it on explicit user instruction. '
        'Do not stop/restart this MCP during restoration. Poll operation_status for verified completion. '
        'Lockdown activation does not need an RSD tunnel; many iOS17+ developer services do.'
    ))

    @mcp.tool(annotations=READ)
    async def device_list() -> Response:
        """Enumerate present USB devices with Apple VID 0x05AC, plus explicitly identified mobile devices."""
        return await backend.device_list()

    @mcp.tool(annotations=READ)
    async def device_info(udid: UDID) -> Response:
        """Read model, build, chip and activation through lockdown; establish UDID→ECID correlation."""
        return await backend.device_info(udid)

    @mcp.tool(annotations=READ)
    async def activation_state(udid: UDID) -> Response:
        """Read activation: activated/unactivated, or unknown if unavailable. No RSD tunnel required."""
        return await backend.activation_state(udid)

    @mcp.tool(annotations=READ)
    async def ecid(udid: UDID) -> Response:
        """Resolve ECID in normal/recovery/DFU. Prior normal observation is needed to correlate a UDID in recovery."""
        return await backend.ecid(udid)

    @mcp.tool(annotations=WRITE)
    async def enter_recovery(udid: UDID, timeout_seconds: Timeout = 30) -> Response:
        """Request recovery for this UDID and return after with the observed mode and ECID verification."""
        return await backend.enter_recovery(udid, timeout_seconds)

    @mcp.tool(annotations=READ)
    async def enter_dfu(udid: UDID, timeout_seconds: Timeout = 30) -> Response:
        """Guide physical DFU entry and verify after.mode=dfu, Apple DFU USB PID and exact target ECID. Never assume success."""
        return await backend.enter_dfu(udid, timeout_seconds)

    @mcp.tool(annotations=READ)
    async def irecovery_query(target_ecid: str | None = None) -> Response:
        """Read chip, ECID, mode and available build in recovery/DFU. Multiple devices require target_ecid."""
        return await backend.irecovery_query(target_ecid)

    @mcp.tool(annotations=WRITE)
    async def pair(udid: UDID) -> Response:
        """Pair this target and validate pairing. Unlock/Trust may require physical user action."""
        return await backend.pair(udid)

    @mcp.tool(annotations=WRITE)
    async def trust(udid: UDID) -> Response:
        """Request and validate pairing; cannot remotely press Trust on the device."""
        return await backend.pair(udid)

    @mcp.tool(annotations=DESTRUCTIVE)
    async def ipsw_restore(ipsw_path: str, udid: UDID, extra_args: list[str] | None = None) -> Response:
        """Start a validated IPSW restore job for the exact ECID. May erase data with --erase. Poll operation_status."""
        return await backend.ipsw_restore(ipsw_path, udid, extra_args or [])

    @mcp.tool(annotations=DESTRUCTIVE)
    async def pymobiledevice3(udid: UDID, args: list[str], timeout_seconds: Timeout = 60,
                             tunnel: Literal['none', 'tunneld', 'userspace'] = 'none') -> Response:
        """Target-bound subprocess passthrough: args=[group,subcommand,...]; JSON/plist/NDJSON only. For DVT/RemoteXPC select a tunnel explicitly."""
        return await backend.passthrough(udid, args, timeout_seconds, tunnel)

    @mcp.tool(annotations=READ)
    async def operation_status(operation_id: str) -> Response:
        """Read structured restore phase/progress and verified ECID/build completion by operation ID."""
        return await backend.operation_status(operation_id)

    @mcp.tool(annotations=READ)
    async def health() -> Response:
        """Check tool execution, versions and USB inventory without changing device modes or pairing."""
        checks = [('ideviceinfo', ['--version']), ('idevicepair', ['--version']),
                  ('irecovery', ['--version']), ('pymobiledevice3', ['version'])]
        async def check(tool, args):
            try:
                output = await backend.runner.run(tool, args, timeout=15)
                import re
                version = re.search(r'\d+(?:\.\d+)+(?:[-+][\w.-]+)?', output)
                return {'tool': tool, 'available': True, 'version': version.group(0) if version else None}
            except Exception as exc:
                return {'tool': tool, 'available': False, 'error': error_response(exc).error.model_dump()}
        tools = await asyncio.gather(*(check(tool,args) for tool,args in checks))
        inventory = await backend.device_list()
        return Response(status='ok' if all(t['available'] for t in tools) and inventory.status == 'ok' else 'error',
                        ecid=inventory.ecid, build=inventory.build,
                        data={'tools': tools, 'usb_device_count': len(inventory.data.get('usb_devices', [])),
                              'python_version': sys.version.split()[0], 'fastmcp_version': importlib.metadata.version('fastmcp'),
                              'build_source': 'normal_observation' if inventory.build else 'unavailable',
                              'build_unavailable_reason': inventory.data.get('build_unavailable_reason'),
                              'ecid_unavailable_reason': inventory.data.get('ecid_unavailable_reason')})

    return mcp


def main():
    create_server().run(transport='stdio', show_banner=False)


if __name__ == '__main__':
    main()
