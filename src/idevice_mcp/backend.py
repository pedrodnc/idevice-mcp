"""Device identity, normalized results, and verified transitions."""
import asyncio
from collections import defaultdict
import json
import os
from pathlib import Path
import plistlib
import re
import time
from typing import Any

from .models import Error, Response, utc_now
from .runner import CommandError, Runner
from .operations import OperationsMixin


def normalize_ecid(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError('ECID must be an integer or string')
    text = str(value).strip()
    if not re.fullmatch(r'(?:0[xX][0-9a-fA-F]+|[0-9]+)', text):
        raise ValueError('Invalid ECID')
    number = int(text, 16 if text.lower().startswith('0x') else 10)
    if number <= 0 or number >= 2**64:
        raise ValueError('Invalid ECID range')
    return str(number)


def parse_output(text: str) -> Any:
    text = re.sub(r'\x1b\[[0-9;]*m', '', text).strip()
    if text.startswith('<?xml') or text.startswith('<plist'):
        return plistlib.loads(text.encode())
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        lines = text.splitlines()
        if len(lines) > 1:
            try:
                return [json.loads(line) for line in lines if line.strip()]
            except json.JSONDecodeError:
                pass
        raise ValueError('CLI did not emit JSON, NDJSON or plist') from None


def parse_recovery(text: str) -> dict[str, Any]:
    fields = {}
    for line in text.splitlines():
        key, sep, value = line.partition(':')
        if sep:
            fields[key.strip().upper()] = value.strip()
    if not fields.get('ECID'):
        raise ValueError('irecovery did not report ECID')
    ecid_value = fields['ECID']
    # irecovery's CLI prints ECID as 0x-prefixed hex.
    ecid_value = normalize_ecid(ecid_value)
    reported_mode = fields.get('MODE', '').lower()
    mode = 'dfu' if reported_mode == 'dfu' else ('recovery' if reported_mode.startswith('recovery') else 'unknown')
    return {'ecid': ecid_value, 'build': fields.get('BUILD') or fields.get('BUILDVERSION'),
            'mode': mode, 'chip': fields.get('CPID'), 'model': fields.get('MODEL'),
            'product_type': fields.get('PRODUCT'), 'name': fields.get('NAME'),
            'fields': fields}


def error_response(exc: Exception, identity: dict | None = None) -> Response:
    identity = identity or {}
    if isinstance(exc, CommandError):
        code, message = exc.code, exc.message
    elif isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        code, message = 'timeout', 'Device command timed out; success was not verified.'
    elif isinstance(exc, ValueError):
        code, message = 'invalid_output', str(exc)
    else:
        code, message = 'internal_error', f'Operation failed ({type(exc).__name__}); no success assumed.'
    status = 'requires_user_action' if code == 'trust_required' else 'error'
    return Response(status=status, ecid=identity.get('ecid'), build=identity.get('build'),
                    data={'ecid_unavailable_reason': None if identity.get('ecid') else 'identity_not_observed',
                          'build_unavailable_reason': None if identity.get('build') else 'device_not_readable',
                          'build_observed_at': identity.get('observed_at'),
                          'build_source': 'previous_normal_observation' if identity.get('build') else 'unavailable'},
                    error=Error(code=code, message=message, retryable=code in ('timeout', 'device_unavailable', 'trust_required')))


class Backend(OperationsMixin):
    def __init__(self, runner=None, usb_provider=None, cache_path: Path | None = None):
        self.runner = runner or Runner()
        self.usb_provider = usb_provider or (self._usb_windows if os.name == 'nt' else self._usb_posix)
        self.cache_path = cache_path
        self.identities: dict[str, dict] = {}
        self.cached_at: dict[str, float] = {}
        self.locks = defaultdict(asyncio.Lock)
        self.operations: dict[str, dict] = {}
        self.tasks: set[asyncio.Task] = set()
        if cache_path and cache_path.is_file():
            try:
                saved = json.loads(cache_path.read_text(encoding='utf-8'))
                if isinstance(saved, dict):
                    for udid, item in saved.items():
                        if isinstance(item, dict) and normalize_ecid(item.get('ecid')):
                            self.identities[udid] = item
            except (OSError, ValueError):
                pass

    def _save(self):
        if self.cache_path:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.cache_path.with_suffix('.tmp')
            temporary.write_text(json.dumps(self.identities), encoding='utf-8')
            temporary.replace(self.cache_path)

    async def _normal_info(self, udid: str, fresh: bool = False) -> dict:
        if not udid or udid.startswith('-') or len(udid) > 128:
            raise CommandError('invalid_arguments', 'A valid target UDID is required.')
        if not fresh and time.monotonic() - self.cached_at.get(udid, 0) < 2:
            return self.identities[udid]
        values = parse_output(await self.runner.run('ideviceinfo', ['-u', udid, '-x']))
        if not isinstance(values, dict):
            raise ValueError('Device info must be an object')
        returned_udid = values.get('UniqueDeviceID')
        if returned_udid and returned_udid != udid:
            raise CommandError('target_mismatch', 'Device returned a different UDID.')
        item = {'udid': udid, 'ecid': normalize_ecid(values.get('UniqueChipID')),
                'build': values.get('BuildVersion'), 'model': values.get('ProductType'),
                'hardware_model': values.get('HardwareModel'), 'chip': values.get('ChipID') or values.get('HardwarePlatform'),
                'ios_version': values.get('ProductVersion'),
                'activation_raw': values.get('ActivationState'), 'mode': 'normal',
                'observed_at': utc_now()}
        self.identities[udid] = item
        self.cached_at[udid] = time.monotonic()
        self._save()
        return item

    async def _identity(self, udid: str) -> dict:
        try:
            return await self._normal_info(udid)
        except (CommandError, ValueError, TimeoutError):
            item = self.identities.get(udid)
            if item and item.get('ecid'):
                return item
            raise CommandError('identity_unknown', 'Cannot resolve this UDID to ECID. Read device_info in normal mode first.') from None

    @staticmethod
    def _data(item: dict, source='normal_observation') -> dict:
        return {**item, 'build_source': source if item.get('build') else 'unavailable',
                'build_observed_at': item.get('observed_at'),
                'build_unavailable_reason': None if item.get('build') else 'device_did_not_report_build',
                'ecid_unavailable_reason': None if item.get('ecid') else 'device_did_not_report_ecid'}

    async def device_info(self, udid: str) -> Response:
        try:
            item = await self._normal_info(udid)
            return Response(status='ok', ecid=item['ecid'], build=item['build'], data=self._data(item))
        except Exception as exc:
            return error_response(exc, self.identities.get(udid))

    async def activation_state(self, udid: str) -> Response:
        result = await self.device_info(udid)
        if result.status == 'ok':
            raw = str(result.data.get('activation_raw') or '')
            state = {'activated': 'activated', 'unactivated': 'unactivated'}.get(raw.lower(), 'unknown')
            result.data.update(activation_state=state, activation_state_raw=raw or None)
        return result

    async def _usb_windows(self) -> list[dict]:
        script = "$ErrorActionPreference='Stop'; @(Get-PnpDevice -PresentOnly | Where-Object {$_.InstanceId -match '^USB\\\\VID_05AC&PID_'} | Select-Object InstanceId,FriendlyName,Status) | ConvertTo-Json -Compress"
        output = await self.runner.run('powershell', ['-NoProfile', '-NonInteractive', '-Command', script], timeout=20)
        if not output.strip():
            return []
        rows = parse_output(output)
        rows = rows if isinstance(rows, list) else [rows]
        devices = []
        for row in rows:
            match = re.search(r'VID_([0-9A-F]{4})&PID_([0-9A-F]{4})', row['InstanceId'], re.I)
            if not match:
                continue
            vid, pid = (int(value, 16) for value in match.groups())
            mode = 'dfu' if pid == 0x1227 else ('recovery' if pid in (0x1280, 0x1281, 0x1282, 0x1283) else 'normal_or_other_apple_usb')
            devices.append({'vid': vid, 'pid': pid, 'mode': mode, 'name': row.get('FriendlyName'),
                            'instance_id': row['InstanceId'], 'usb_status': row.get('Status'),
                            'ecid': None, 'build': None})
        return devices

    async def _usb_posix(self) -> list[dict]:
        import usb.core
        def enumerate_usb():
            rows = []
            for device in usb.core.find(find_all=True, idVendor=0x05AC):
                pid = device.idProduct
                mode = 'dfu' if pid == 0x1227 else ('recovery' if pid in (0x1280, 0x1281, 0x1282, 0x1283) else 'normal_or_other_apple_usb')
                rows.append({'vid': 0x05AC, 'pid': pid, 'mode': mode, 'bus': device.bus,
                             'address': device.address, 'ecid': None, 'build': None})
            return rows
        return await asyncio.to_thread(enumerate_usb)

    async def device_list(self) -> Response:
        try:
            usb = await self.usb_provider()
        except Exception as exc:
            return error_response(exc)
        normal, errors = [], []
        try:
            ids = (await self.runner.run('idevice_id', ['-l'])).splitlines()
            async def describe(udid):
                result = await self.device_info(udid)
                return {'udid': udid, 'ecid': result.ecid, 'build': result.build,
                        'status': result.status, 'data': result.data, 'error': result.error.model_dump() if result.error else None}
            if os.name == 'nt':
                usb_serials = {row.get('instance_id', '').rsplit('\\', 1)[-1].replace('-', '').lower() for row in usb}
                ids = [udid for udid in ids if udid.strip().replace('-', '').lower() in usb_serials]
            normal = await asyncio.gather(*(describe(udid.strip()) for udid in ids if udid.strip()))
        except Exception as exc:
            errors.append(error_response(exc).error.model_dump())
        # Match normal USB serials to usbmux UDIDs, excluding composite MI_* interfaces.
        for row in usb:
            serial = row.get('instance_id', '').rsplit('\\', 1)[-1].replace('-', '').lower()
            for device in normal:
                if serial and serial == device['udid'].replace('-', '').lower():
                    row.update(udid=device['udid'], ecid=device['ecid'], build=device['build'], mode='normal')
        mobile = [d for d in normal if d.get('ecid')]
        one = mobile[0] if len(mobile) == 1 else {}
        return Response(status='ok', ecid=one.get('ecid'), build=one.get('build'),
                        data={'usb_devices': usb, 'normal_devices': normal, 'errors': errors,
                              'ecid_unavailable_reason': None if one else 'no_unique_target_use_per_device_fields',
                              'build_unavailable_reason': None if one.get('build') else 'no_unique_readable_target'})

    async def _recovery(self, target_ecid: str | None = None) -> dict:
        args = ['-q'] if target_ecid is None else ['-i', hex(int(target_ecid)), '-q']
        item = parse_recovery(await self.runner.run('irecovery', args, timeout=5))
        if target_ecid is not None and item['ecid'] != target_ecid:
            raise CommandError('target_mismatch', 'irecovery reported another device ECID.')
        return item

    async def irecovery_query(self, target_ecid: str | None = None) -> Response:
        try:
            target_ecid = normalize_ecid(target_ecid)
            if target_ecid is None:
                usb = await self.usb_provider()
                matches = [d for d in usb if d['mode'] in ('recovery', 'dfu') and '&MI_' not in d.get('instance_id', '')]
                if len(matches) > 1:
                    raise CommandError('ambiguous_device', 'Multiple recovery/DFU devices; pass target_ecid explicitly.')
            item = await self._recovery(target_ecid)
            return Response(status='ok', ecid=item['ecid'], build=item['build'], data=self._data(item, 'irecovery'))
        except Exception as exc:
            return error_response(exc, {'ecid': target_ecid})

    async def ecid(self, udid: str) -> Response:
        result = await self.device_info(udid)
        if result.status == 'ok' and result.ecid:
            return result
        previous = self.identities.get(udid)
        if not previous or not previous.get('ecid'):
            return error_response(CommandError('identity_unknown', 'UDID is unavailable in DFU/recovery; read it in normal mode first or use irecovery_query(target_ecid).'))
        try:
            item = await self._recovery(previous['ecid'])
            data = self._data(previous, 'previous_normal_observation')
            data.update(mode=item['mode'], chip=item['chip'], verified=True)
            return Response(status='ok', ecid=item['ecid'], build=previous.get('build'), data=data)
        except Exception as exc:
            return error_response(exc, previous)

    async def _verify_mode(self, item: dict, mode: str, timeout: float) -> Response:
        deadline = time.monotonic() + timeout
        last_error = None
        after = {'mode': 'unknown', 'ecid': None, 'build': None, 'verified': False}
        while True:
            try:
                observed = await asyncio.wait_for(self._recovery(item['ecid']), max(0.001, deadline - time.monotonic()))
                after = {k: observed.get(k) for k in ('mode', 'ecid', 'build', 'chip')}
                usb = await asyncio.wait_for(self.usb_provider(), max(0.001, deadline - time.monotonic()))
                usb_mode = any(d['mode'] == mode for d in usb)
                if observed['mode'] == mode and (mode != 'dfu' or usb_mode):
                    data = self._data(item, 'previous_normal_observation')
                    data.update(mode=mode, verified=True, observed_mode=observed['mode'],
                                after={**after, 'verified': True},
                                verification={'ecid_match': True, 'usb_mode_detected': usb_mode, 'irecovery_mode': observed['mode']})
                    self.cached_at.pop(item['udid'], None)
                    return Response(status='ok', ecid=item['ecid'], build=item.get('build'), data=data)
                last_error = 'mode_not_reached'
            except (CommandError, ValueError, TimeoutError) as exc:
                last_error = getattr(exc, 'code', 'query_failed')
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(min(0.5, max(0, deadline - time.monotonic())))
        data = self._data(item, 'previous_normal_observation')
        data.update(verified=False, requested_mode=mode, last_check_error=last_error, after={**after, 'verified': False})
        return Response(status='requires_user_action' if mode == 'dfu' else 'error',
                        ecid=item['ecid'], build=item.get('build'), data=data,
                        error=Error(code='mode_not_verified', message=f'Target device was not verified in {mode}.', retryable=True))

    async def enter_dfu(self, udid: str, timeout: float = 30) -> Response:
        try:
            if self.locks[udid].locked():
                raise CommandError('device_busy', 'Another operation is using this device.')
            async with self.locks[udid]:
                item = await self._identity(udid)
                if not item.get('ecid'):
                    raise CommandError('identity_unknown', 'ECID is required before DFU verification.')
                result = await self._verify_mode(item, 'dfu', timeout)
                if result.status != 'ok':
                    model = item.get('model') or ''
                    # DFU entry is a physical workflow; no CLI command is claimed to do it.
                    if model.startswith('iPhone'):
                        try:
                            generation = int(model.removeprefix('iPhone').split(',')[0])
                        except ValueError:
                            generation = 0
                        if generation >= 10:
                            steps = ['Keep USB connected. Press and release Volume Up, then Volume Down.',
                                     'Hold Side until the screen turns black.',
                                     'Hold Side + Volume Down for 5 seconds, then release Side and hold Volume Down for about 10 seconds.',
                                     'Screen must stay black. Call enter_dfu again to verify the same ECID.']
                        elif generation == 9:
                            steps = ['Keep USB connected. Hold Side + Volume Down for about 8 seconds.',
                                     'Release Side; keep Volume Down held for about 10 seconds.',
                                     'Screen must stay black. Call enter_dfu again to verify the same ECID.']
                        else:
                            steps = ['Keep USB connected. Hold Power + Home for about 8 seconds.',
                                     'Release Power; keep Home held for about 10 seconds.',
                                     'Screen must stay black. Call enter_dfu again to verify the same ECID.']
                    else:
                        steps = ['Follow the physical DFU procedure for this exact model, then call enter_dfu again.']
                    result.data['manual_steps'] = steps
                    result.data['software_entry_supported'] = False
                return result
        except Exception as exc:
            result = error_response(exc, self.identities.get(udid))
            result.data['after'] = {'mode': 'unknown', 'ecid': None, 'build': None, 'verified': False}
            return result

    async def enter_recovery(self, udid: str, timeout: float = 30) -> Response:
        try:
            if self.locks[udid].locked():
                raise CommandError('device_busy', 'Another operation is using this device.')
            async with self.locks[udid]:
                item = await self._identity(udid)
                if not item.get('ecid'):
                    raise CommandError('identity_unknown', 'ECID is required before changing mode.')
                self.cached_at.pop(udid, None)
                transition_error = None
                try:
                    await self.runner.run('ideviceenterrecovery', [udid])
                except (CommandError, TimeoutError) as exc:
                    transition_error = error_response(exc).error.model_dump()
                result = await self._verify_mode(item, 'recovery', timeout)
                if transition_error:
                    result.data['transition_command_error'] = transition_error
                return result
        except Exception as exc:
            result = error_response(exc, self.identities.get(udid))
            result.data['after'] = {'mode': 'unknown', 'ecid': None, 'build': None, 'verified': False}
            return result

    async def pair(self, udid: str) -> Response:
        try:
            if self.locks[udid].locked():
                raise CommandError('device_busy', 'Another operation is using this device.')
            async with self.locks[udid]:
                await self.runner.run('idevicepair', ['-u', udid, 'pair'], timeout=30)
                validation = await self.runner.run('idevicepair', ['-u', udid, 'validate'])
                if not re.search(r'^SUCCESS: Validated pairing', validation, re.M):
                    raise CommandError('pair_not_verified', 'Pairing command finished, but validation did not confirm pairing.')
                result = await self.device_info(udid)
                result.data['paired'] = True
                return result
        except Exception as exc:
            result = error_response(exc, self.identities.get(udid))
            if result.status == 'requires_user_action':
                result.data['manual_steps'] = ['Unlock the device and accept Trust This Computer, then call pair again.']
            return result

    async def passthrough(self, udid: str, args: list[str], timeout: float = 60, tunnel: str = 'none') -> Response:
        # Targeting depends on CLI group. Reject transport and target overrides.
        forbidden = {'--udid', '-u', '--serial', '--ecid', '--rsd', '--tunnel', '--userspace', '--native', '--reconnect', '--usbmux', '--connection-type'}
        if len(args) < 2 or args[0].startswith('-') or '--' in args or any(a.split('=')[0] in forbidden or a.startswith('-u') and not a.startswith('--') for a in args) or any('\x00' in a for a in args):
            return error_response(CommandError('invalid_arguments', 'Pass group + subcommand; device/transport selection is owned by this wrapper.'))
        # Interactive shells run arbitrary Python and cannot return a bounded structured result.
        if args[1] in ('shell', 'service', 'developer-service', 'save-pair-record', 'pair-supervised'):
            return error_response(CommandError('invalid_arguments', 'Interactive or credential-export commands are not supported by structured passthrough.'))
        try:
            if self.locks[udid].locked():
                raise CommandError('device_busy', 'Another operation is using this device.')
            async with self.locks[udid]:
                if tunnel not in ('none', 'tunneld', 'userspace'):
                    raise CommandError('invalid_arguments', 'Tunnel must be none, tunneld, or userspace.')
                item = await self._identity(udid)
                group = args[0]
                if group == 'restore':
                    if args[1] in ('update', 'ramdisk'):
                        raise CommandError('invalid_arguments', 'Use ipsw_restore for firmware operations.')
                    if not item.get('ecid'):
                        raise CommandError('identity_unknown', 'ECID required for restore-group commands.')
                    selection = ['--ecid', item['ecid']]
                else:
                    selection = ['--udid', udid]
                    if tunnel == 'tunneld':
                        selection.extend(['--tunnel', udid])
                    elif tunnel == 'userspace':
                        selection.append('--userspace')
                if group == 'restore' and tunnel != 'none':
                    raise CommandError('invalid_arguments', 'Recovery/DFU uses ECID, not an RSD tunnel.')
                output = await self.runner.run('pymobiledevice3', ['--no-color', *args, *selection], timeout=timeout)
                parsed = parse_output(output)
                self.cached_at.pop(udid, None)
                # Observe build after any passthrough; cached build is only labeled historical.
                try:
                    observed = await self._normal_info(udid, fresh=True)
                    source = 'normal_observation'
                except Exception:
                    observed, source = item, 'previous_normal_observation'
                data = self._data(observed, source)
                data['result'] = parsed
                return Response(status='ok', ecid=observed.get('ecid'), build=observed.get('build'), data=data)
        except Exception as exc:
            result = error_response(exc, self.identities.get(udid))
            if result.error.code == 'invalid_output':
                result.data['command_may_have_completed'] = True
            if result.error.code == 'tunnel_required':
                result.data['manual_steps'] = ['For DVT/RemoteXPC on iOS 17+, start pymobiledevice3 remote tunneld in an elevated terminal (sudo on Linux/macOS), then use tunnel=tunneld; or use tunnel=userspace when supported. Lockdown activation_state does not need RSD.']
            return result
