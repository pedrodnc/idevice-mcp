import asyncio
import json
import plistlib

import pytest

from idevice_mcp.backend import Backend, normalize_ecid, parse_output, parse_recovery
from idevice_mcp.runner import CommandError


def test_ecid_decimal_and_hex():
    assert normalize_ecid('0x001234') == '4660'
    assert normalize_ecid(9007199254740993) == '9007199254740993'
    assert normalize_ecid('9007199254740993') == '9007199254740993'
    with pytest.raises(ValueError):
        normalize_ecid('garbage')


def test_parsers_json_plist_and_recovery():
    assert parse_output(json.dumps({'ok': True})) == {'ok': True}
    assert parse_output(plistlib.dumps({'BuildVersion': '23A1'}).decode()) == {'BuildVersion': '23A1'}
    got = parse_recovery('ECID: 0x1234\nCPID: 0x8015\nMODE: DFU\nMODEL: d22ap\n')
    assert got['ecid'] == '4660'
    assert got['mode'] == 'dfu'
    assert got['build'] is None
    with pytest.raises(ValueError):
        parse_output('some unstructured CLI output')


class FakeRunner:
    def __init__(self, mode='dfu', ecid='0x1234'):
        self.mode, self.ecid = mode, ecid
        self.calls = []

    async def run(self, tool, args, timeout=20):
        self.calls.append((tool, args))
        if tool == 'ideviceinfo':
            return plistlib.dumps({'UniqueChipID': 4660, 'BuildVersion': '23A1',
                                  'ProductType': 'iPhone10,6', 'ActivationState': 'Activated'}).decode()
        if tool == 'irecovery':
            return f'ECID: {self.ecid}\nMODE: {self.mode}\nCPID: 0x8015\n'
        if tool == 'idevice_id':
            return 'test-udid\n'
        if tool == 'idevicepair':
            return 'SUCCESS: Validated pairing with device test-udid'
        return '{}'


async def usb_dfu():
    return [{'vid': 0x05AC, 'pid': 0x1227, 'mode': 'dfu'}]


@pytest.mark.asyncio
async def test_dfu_success_needs_mode_usb_and_target_ecid():
    backend = Backend(FakeRunner(), usb_provider=usb_dfu)
    result = await backend.enter_dfu('test-udid', timeout=0.01)
    assert result.status == 'ok'
    assert result.ecid == '4660'
    assert result.build == '23A1'
    assert result.data['verified'] is True
    assert result.data['build_source'] == 'previous_normal_observation'


@pytest.mark.asyncio
@pytest.mark.parametrize('mode,ecid', [('recovery','0x1234'), ('dfu','0x9999')])
async def test_dfu_false_positive_rejected(mode, ecid):
    result = await Backend(FakeRunner(mode, ecid), usb_provider=usb_dfu).enter_dfu('test-udid', timeout=0.01)
    assert result.status != 'ok'
    assert result.data['verified'] is False
    assert result.ecid == '4660'


@pytest.mark.asyncio
async def test_dfu_missing_usb_not_success():
    async def no_usb():
        return []
    result = await Backend(FakeRunner(), usb_provider=no_usb).enter_dfu('test-udid', timeout=0.01)
    assert result.status != 'ok'


@pytest.mark.asyncio
async def test_activation_normalized_and_envelope():
    result = await Backend(FakeRunner()).activation_state('test-udid')
    assert result.data['activation_state'] == 'activated'
    assert result.ecid == '4660'
    assert result.build == '23A1'


@pytest.mark.asyncio
async def test_missing_tools_are_structured():
    class Missing:
        async def run(self, *args, **kwargs):
            raise CommandError('missing_dependency', 'not installed')
    result = await Backend(Missing()).device_info('test-udid')
    assert result.status == 'error'
    assert result.error.code == 'missing_dependency'
    assert 'ecid' in result.model_dump() and 'build' in result.model_dump()


@pytest.mark.asyncio
async def test_passthrough_cannot_override_target():
    runner = FakeRunner()
    backend = Backend(runner)
    for args in [['lockdown','info','--udid','other'], ['restore','update','--ecid=9999'], ['--help']]:
        result = await backend.passthrough('test-udid', args)
        assert result.status == 'error'
        assert result.error.code == 'invalid_arguments'


@pytest.mark.asyncio
async def test_pair_requires_validation():
    result = await Backend(FakeRunner()).pair('test-udid')
    assert result.status == 'ok'
    assert result.data['paired'] is True
