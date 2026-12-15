"""Bounded asynchronous subprocesses. CLI output never goes to protocol stdout."""
import asyncio
import os
from pathlib import Path
import shutil
import sys


ROOT = Path(os.getenv('IDEVICE_MCP_HOME', str(Path(__file__).resolve().parents[2])))
NATIVE = ROOT / 'tools' / 'libimobiledevice'
RECOVERY = ROOT / 'tools' / 'msys2' / 'ucrt64' / 'bin'
LIMIT = 4 * 1024 * 1024


class CommandError(Exception):
    def __init__(self, code: str, message: str, returncode: int | None = None):
        super().__init__(message)
        self.code, self.message, self.returncode = code, message, returncode


class Runner:
    def command(self, tool: str) -> list[str]:
        if tool == 'pymobiledevice3':
            return [sys.executable, '-m', 'pymobiledevice3']
        if tool == 'powershell' and os.name == 'nt':
            return [str(Path(os.environ.get('SystemRoot', 'C:/Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe')]
        override = os.getenv('IDEVICE_MCP_' + tool.upper())
        choices = [Path(override)] if override else []
        choices += [(RECOVERY if tool == 'irecovery' else NATIVE) / (tool + '.exe')]
        for path in choices:
            if path.is_file():
                return [str(path)]
        found = shutil.which(tool)
        if found:
            return [found]
        raise CommandError('missing_dependency', f'{tool} is not installed; run health().')

    def env(self) -> dict[str, str]:
        env = os.environ.copy()
        env['PATH'] = os.pathsep.join([str(NATIVE), str(RECOVERY), str(Path(sys.executable).parent), env.get('PATH', '')])
        env['PYTHONIOENCODING'] = 'utf-8'
        env['NO_COLOR'] = '1'
        # Ambient variables must never silently retarget a phone or a tunnel.
        for name in list(env):
            if name.startswith('PYMOBILEDEVICE3_') or name in ('USBMUXD_SOCKET_ADDRESS', 'RSD_HOST', 'RSD_PORT'):
                env.pop(name)
        return env

    async def spawn(self, tool: str, args: list[str]):
        try:
            return await asyncio.create_subprocess_exec(
                *self.command(tool), *args, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL,
                env=self.env(), creationflags=0x08000000 if os.name == 'nt' else 0,
            )
        except OSError as exc:
            if getattr(exc, 'winerror', None) in (577, 1260):
                raise CommandError('application_control_blocked', f'Windows application control blocked {tool}.') from exc
            raise CommandError('process_start_failed', f'Cannot start {tool}; verify executable and DLL dependencies.') from exc

    async def run(self, tool: str, args: list[str], timeout: float = 20) -> str:
        process = await self.spawn(tool, args)
        async def read_bounded(stream):
            result = bytearray()
            while chunk := await stream.read(65536):
                result.extend(chunk)
                if len(result) > LIMIT:
                    raise CommandError('output_limit', f'{tool} exceeded the structured output limit.')
            return bytes(result)
        tasks = [asyncio.create_task(read_bounded(process.stdout)), asyncio.create_task(read_bounded(process.stderr))]
        try:
            stdout, stderr = await asyncio.wait_for(asyncio.gather(*tasks), timeout)
            await process.wait()
        except BaseException:
            if process.returncode is None:
                process.kill()
                await process.wait()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        if process.returncode != 0:
            diagnostic = (stderr + stdout).decode('utf-8', errors='replace').lower()
            code = 'command_failed'
            if any(word in diagnostic for word in ['no device', 'no devices', 'unable to connect', 'device not found']):
                code = 'device_unavailable'
            elif any(word in diagnostic for word in ['trust', 'password protected', 'pairing', 'user denied', 'locked']):
                code = 'trust_required'
            elif process.returncode in (3221225781, -1073741515):
                code = 'missing_dll'
            elif any(word in diagnostic for word in ['rsd', 'tunneld', 'tunnel', 'remotexpc']):
                code = 'tunnel_required'
            raise CommandError(code, f'{tool} failed (exit {process.returncode}).', process.returncode)
        return stdout.decode('utf-8-sig', errors='replace')
