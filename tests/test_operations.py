import asyncio
import plistlib
import zipfile

import pytest

from idevice_mcp.backend import Backend
from idevice_mcp.operations import validate_ipsw, validate_restore_args
from idevice_mcp.runner import CommandError, Runner
from test_backend import FakeRunner


def make_ipsw(tmp_path, products=None):
    path = tmp_path / 'test.ipsw'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('BuildManifest.plist', plistlib.dumps({'ProductBuildVersion': '23A2',
                        'SupportedProductTypes': products or ['iPhone10,6'], 'BuildIdentities': [{}]}))
    return path


def test_ipsw_requires_manifest_and_supported_product(tmp_path):
    path = make_ipsw(tmp_path)
    assert validate_ipsw(str(path), 'iPhone10,6')['target_build'] == '23A2'
    with pytest.raises(CommandError):
        validate_ipsw(str(path), 'iPhone15,2')
    with pytest.raises(CommandError):
        validate_ipsw(str(tmp_path / 'missing.ipsw'), 'iPhone10,6')


def test_restore_args_cannot_replace_selection_or_ipsw():
    assert validate_restore_args(['--no-erase', '--tss-batch']) == ['--no-erase', '--tss-batch']
    for args in [['--ecid','99'], ['--ipsw','x'], ['--erase','--no-erase'], ['--unknown'], ['-i','other']]:
        with pytest.raises(CommandError):
            validate_restore_args(args)


@pytest.mark.asyncio
async def test_bad_restore_never_starts_process(tmp_path):
    runner = FakeRunner()
    backend = Backend(runner)
    result = await backend.ipsw_restore(str(make_ipsw(tmp_path, ['iPhone15,2'])), 'test-udid', [])
    assert result.status == 'error'
    assert not any(call[0] == 'pymobiledevice3' for call in runner.calls)


@pytest.mark.asyncio
async def test_operation_unknown_is_structured():
    result = await Backend(FakeRunner()).operation_status('does-not-exist')
    assert result.status == 'error'
    assert result.error.code == 'operation_not_found'


@pytest.mark.asyncio
async def test_runner_timeout_kills_process():
    import sys
    class PythonRunner(Runner):
        def command(self, tool):
            return [sys.executable]
    with pytest.raises(TimeoutError):
        await PythonRunner().run('python', ['-c', 'import time; time.sleep(10)'], timeout=0.05)


@pytest.mark.asyncio
async def test_dfu_query_uses_hex_target():
    runner = FakeRunner()
    await Backend(runner)._recovery('4660')
    assert ('irecovery', ['-i', '0x1234', '-q']) in runner.calls


@pytest.mark.asyncio
async def test_passthrough_rejects_usb_overrides():
    result = await Backend(FakeRunner()).passthrough('test-udid', ['lockdown', 'info', '--usbmux', 'other:123'])
    assert result.status == 'error'
    assert result.error.code == 'invalid_arguments'


@pytest.mark.asyncio
@pytest.mark.parametrize('args', [['lockdown','info','--'], ['--no-color','lockdown','info'], ['lockdown','info','-uother']])
async def test_passthrough_rejects_selector_swallowing(args):
    runner = FakeRunner()
    result = await Backend(runner).passthrough('test-udid', args)
    assert result.status == 'error'
    assert not any(tool == 'pymobiledevice3' for tool,_ in runner.calls)


class RestoreRunner(FakeRunner):
    def __init__(self, final_build='23A2'):
        super().__init__()
        self.started = False
        self.final_build = final_build
        self.restore_args = None

    async def run(self, tool, args, timeout=20):
        value = await super().run(tool, args, timeout)
        if tool == 'ideviceinfo' and self.started:
            data = plistlib.loads(value.encode())
            data['BuildVersion'] = self.final_build
            return plistlib.dumps(data).decode()
        return value

    async def spawn(self, tool, args):
        self.restore_args = args
        self.started = True
        class Process:
            returncode = None
            stdout = asyncio.StreamReader()
            stderr = asyncio.StreamReader()
            def __init__(self):
                self.stdout.feed_data(b'Sending firmware 50%\n')
                self.stdout.feed_eof()
                self.stderr.feed_eof()
            async def wait(self):
                self.returncode = 0
                return 0
            def kill(self):
                self.returncode = -1
        return Process()


@pytest.mark.asyncio
async def test_restore_zero_exit_requires_same_ecid_and_target_build(tmp_path):
    runner = RestoreRunner()
    backend = Backend(runner)
    result = await backend.ipsw_restore(str(make_ipsw(tmp_path)), 'test-udid', ['--no-erase'])
    assert result.status == 'running'
    job_id = result.data['operation_id']
    await asyncio.gather(*backend.tasks)
    final = await backend.operation_status(job_id)
    assert final.status == 'ok'
    assert final.build == '23A2' and final.data['verified']
    assert runner.restore_args[runner.restore_args.index('--ecid') + 1] == '4660'
    assert not backend.locks['test-udid'].locked()


@pytest.mark.asyncio
async def test_restore_zero_exit_wrong_build_never_success(tmp_path):
    backend = Backend(RestoreRunner(final_build='wrong-build'))
    backend.restore_verify_timeout = 0
    initial = await backend.ipsw_restore(str(make_ipsw(tmp_path)), 'test-udid', [])
    await asyncio.gather(*backend.tasks)
    final = await backend.operation_status(initial.data['operation_id'])
    assert final.status == 'error'
    assert final.error.code == 'restore_not_verified'
    assert final.data['verified'] is False


@pytest.mark.asyncio
async def test_usb_enumeration_ignores_network_devices():
    class NetworkRunner(FakeRunner):
        async def run(self, tool, args, timeout=20):
            if tool == 'idevice_id':
                return 'test-udid\nnetwork-phone\n'
            return await super().run(tool,args,timeout)
    async def usb():
        return [{'vid':0x05AC,'pid':0x12A8,'mode':'normal_or_other_apple_usb',
                 'instance_id':'USB\\VID_05AC&PID_12A8\\test-udid','ecid':None,'build':None}]
    result = await Backend(NetworkRunner(), usb_provider=usb).device_list()
    assert len(result.data['normal_devices']) == 1
    assert result.data['normal_devices'][0]['udid'] == 'test-udid'


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['pair','enter_recovery','enter_dfu','passthrough'])
async def test_mutations_return_busy_during_restore(operation):
    backend = Backend(FakeRunner())
    await backend.locks['test-udid'].acquire()
    try:
        method = getattr(backend, operation)
        args = ('test-udid', ['lockdown','info']) if operation == 'passthrough' else ('test-udid',)
        result = await asyncio.wait_for(method(*args), timeout=0.1)
        assert result.status == 'error'
        assert result.error.code == 'device_busy'
    finally:
        backend.locks['test-udid'].release()


@pytest.mark.asyncio
async def test_restore_rejects_ecid_change_during_preflight(tmp_path):
    class SwitchingRunner(RestoreRunner):
        def __init__(self):
            super().__init__()
            self.read_count = 0
        async def run(self, tool,args,timeout=20):
            output = await super().run(tool,args,timeout)
            if tool == 'ideviceinfo':
                self.read_count += 1
                if self.read_count > 1:
                    info = plistlib.loads(output.encode())
                    info['UniqueChipID'] = 9999
                    return plistlib.dumps(info).decode()
            return output
    runner = SwitchingRunner()
    result = await Backend(runner).ipsw_restore(str(make_ipsw(tmp_path)), 'test-udid', [])
    assert result.status == 'error'
    assert result.error.code == 'target_mismatch'
    assert runner.started is False


@pytest.mark.asyncio
async def test_recovery_command_error_still_checks_observed_after():
    class TransitionRunner(FakeRunner):
        async def run(self,tool,args,timeout=20):
            if tool == 'ideviceenterrecovery':
                raise CommandError('device_unavailable','disconnected after transition')
            return await super().run(tool,args,timeout)
    async def usb_recovery():
        return [{'mode':'recovery','vid':0x05AC,'pid':0x1281}]
    result = await Backend(TransitionRunner(mode='recovery'), usb_provider=usb_recovery).enter_recovery('test-udid', timeout=0.01)
    assert result.status == 'ok'
    assert result.data['after']['mode'] == 'recovery'
    assert result.data['transition_command_error']['code'] == 'device_unavailable'
