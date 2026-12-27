# idevice-mcp

A local Model Context Protocol server for iOS devices. An MCP client starts the Python process over stdio and receives typed JSON responses. Start with `health` and `device_list` to check the installed tools and identify a connected device.

## Run locally

Use Python 3.12 in a virtual environment. Install libimobiledevice for normal USB queries and libirecovery for recovery queries. Put the native executables on PATH. Windows also needs the Apple USB driver for real devices.

```sh
python -m pip install -e .
python -m pip install pytest pytest-asyncio
python -m pytest -q
idevice-mcp
```

Set the MCP client's command to the absolute path of the installed `idevice-mcp` executable. The server waits for protocol messages on stdin. The tests use simulated devices and a FastMCP client.

## Design

- `server.py` registers 13 tools, their input constraints and output schemas.
- `backend.py` selects devices, normalizes identifiers and interprets CLI output. A missing build is reported explicitly.
- `runner.py` launches bounded subprocesses without a shell. `operations.py` tracks longer operations.
- `tests/test_mcp.py` exercises tool discovery and structured responses. The backend tests cover device selection and error handling.

## Device access

Use a trusted client and require approval for tool calls. Pairing, recovery and restore operations can change device state. Firmware restoration can erase a device. For diagnostics, allow only the individual read tools you need. Keep operation records, device identifiers and logs local. The runtime stores state under `IDEVICE_MCP_HOME` when configured.

This source release includes the server and its tests. Native binaries, installation records and live device data are excluded.

## License

[MIT](LICENSE) for the code in this repository. It installs `pymobiledevice3`, which is GPL-3.0-or-later and runs as a separate process. Check its terms before bundling the two together.
