import pytest

from fastmcp import Client
from idevice_mcp.server import create_server
from idevice_mcp.backend import Backend
from test_backend import FakeRunner, usb_dfu


@pytest.mark.asyncio
async def test_all_tools_have_structured_schema_and_envelope():
    server = create_server(Backend(FakeRunner(), usb_provider=usb_dfu))
    async with Client(server) as client:
        tools = await client.list_tools()
        names = {tool.name for tool in tools}
        assert {'device_list','device_info','activation_state','ecid','enter_recovery','enter_dfu',
                'irecovery_query','pair','trust','ipsw_restore','pymobiledevice3','operation_status','health'} <= names
        for tool in tools:
            assert tool.outputSchema
            assert 'ecid' in str(tool.outputSchema) and 'build' in str(tool.outputSchema)
        result = await client.call_tool('activation_state', {'udid':'test-udid'})
        assert result.structured_content['ecid'] == '4660'
        assert result.structured_content['build'] == '23A1'
        assert result.structured_content['data']['activation_state'] == 'activated'


@pytest.mark.asyncio
async def test_dfu_after_does_not_claim_recovery_as_dfu():
    async with Client(create_server(Backend(FakeRunner('recovery'), usb_provider=usb_dfu))) as client:
        result = await client.call_tool('enter_dfu', {'udid':'test-udid', 'timeout_seconds':0.01})
        data = result.structured_content
        assert data['status'] != 'ok'
        assert data['data']['after']['mode'] == 'recovery'
        assert data['data']['after']['ecid'] == '4660'
        assert data['data']['verified'] is False


@pytest.mark.asyncio
async def test_tunnel_option_does_not_lose_udid():
    runner = FakeRunner()
    result = await Backend(runner).passthrough('test-udid', ['developer','dvt','ls'], tunnel='tunneld')
    assert result.status == 'ok'
    command = next(args for tool,args in runner.calls if tool == 'pymobiledevice3')
    assert command[-4:] == ['--udid','test-udid','--tunnel','test-udid']
