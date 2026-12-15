"""Validated IPSW jobs with bounded, normalized progress and verified completion."""
import asyncio
import json
from pathlib import Path
import plistlib
import re
import time
import uuid
import zipfile

from .models import Error, Response, utc_now
from .runner import CommandError


def validate_restore_args(args: list[str]) -> list[str]:
    allowed = {'--erase', '--no-erase', '--ignore-fdr', '--no-ignore-fdr', '--tss-batch'}
    output, i = [], 0
    while i < len(args):
        arg = args[i]
        if arg in allowed:
            output.append(arg)
        elif arg == '--tss' and i + 1 < len(args):
            path = Path(args[i + 1]).expanduser().resolve()
            if not path.is_file():
                raise CommandError('invalid_arguments', 'TSS file does not exist.')
            output.extend(['--tss', str(path)])
            i += 1
        else:
            raise CommandError('invalid_arguments', 'Unsupported restore argument. Allowed: --erase, --no-erase, --ignore-fdr, --no-ignore-fdr, --tss-batch, --tss PATH.')
        i += 1
    for left, right in [('--erase', '--no-erase'), ('--ignore-fdr', '--no-ignore-fdr')]:
        if left in output and right in output:
            raise CommandError('invalid_arguments', 'Conflicting restore flags.')
    return output


def validate_ipsw(ipsw_path: str, model: str | None) -> dict:
    path = Path(ipsw_path).expanduser().resolve()
    if path.suffix.lower() != '.ipsw' or not path.is_file():
        raise CommandError('invalid_ipsw', 'Provide an existing local .ipsw file.')
    try:
        with zipfile.ZipFile(path) as archive:
            info = archive.getinfo('BuildManifest.plist')
            if info.file_size > 16 * 1024 * 1024:
                raise CommandError('invalid_ipsw', 'BuildManifest exceeds the size limit.')
            manifest = plistlib.loads(archive.read(info))
    except (zipfile.BadZipFile, KeyError, plistlib.InvalidFileException, OSError) as exc:
        raise CommandError('invalid_ipsw', 'IPSW must contain a valid BuildManifest.plist.') from exc
    if not isinstance(manifest, dict) or not manifest.get('BuildIdentities') or not manifest.get('ProductBuildVersion'):
        raise CommandError('invalid_ipsw', 'IPSW manifest lacks build or restore identities.')
    if not model or model not in manifest.get('SupportedProductTypes', []):
        raise CommandError('incompatible_ipsw', 'IPSW does not list this verified ProductType.')
    return {'ipsw_path': str(path), 'target_build': str(manifest['ProductBuildVersion']),
            'supported_products': manifest['SupportedProductTypes'], 'size_bytes': path.stat().st_size}


class OperationsMixin:
    def _persist_operation(self, job: dict):
        if self.cache_path:
            path = self.cache_path.parent / (job['operation_id'] + '.json')
            temporary = path.with_suffix('.tmp')
            temporary.write_text(json.dumps(job), encoding='utf-8')
            temporary.replace(path)

    @staticmethod
    def _job_response(job: dict) -> Response:
        error = Error(**job['error']) if job.get('error') else None
        return Response(status=job['status'], ecid=job['ecid'], build=job.get('build'),
                        data={k: v for k, v in job.items() if k not in ('status', 'ecid', 'build', 'error')}, error=error)

    async def ipsw_restore(self, ipsw_path: str, udid: str, extra_args: list[str]) -> Response:
        from .backend import error_response
        lock = self.locks[udid]
        acquired, transferred = False, False
        try:
            if lock.locked():
                raise CommandError('device_busy', 'Another operation is using this device.')
            await lock.acquire()
            acquired = True
            item = await self._identity(udid)
            if not item.get('ecid'):
                raise CommandError('identity_unknown', 'Resolve ECID before restoring.')
            initial_ecid, initial_model = item['ecid'], item.get('model')
            flags = validate_restore_args(extra_args)
            ipsw = await asyncio.to_thread(validate_ipsw, ipsw_path, item.get('model'))
            # Confirm target is still present before scheduling a firmware mutation.
            try:
                fresh = await self._normal_info(udid, fresh=True)
            except Exception:
                await self._recovery(initial_ecid)
            else:
                if fresh.get('ecid') != initial_ecid or fresh.get('model') != initial_model:
                    raise CommandError('target_mismatch', 'ECID or ProductType changed during restore preparation; restore was not started.')
                item = fresh
            job_id = uuid.uuid4().hex
            job = {'operation_id': job_id, 'status': 'running', 'ecid': item['ecid'],
                   'build': item.get('build'), 'build_source': 'previous_normal_observation',
                   'build_observed_at': item.get('observed_at'), 'target_build': ipsw['target_build'],
                   'udid': udid, 'phase': 'queued', 'progress_percent': None, 'started_at': utc_now(),
                   'verified': False, 'error': None}
            self.operations[job_id] = job
            self._persist_operation(job)
            task = asyncio.create_task(self._restore_worker(job, item, ipsw, flags))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
            transferred = True
            return self._job_response(job)
        except Exception as exc:
            return error_response(exc, self.identities.get(udid))
        finally:
            if acquired and not transferred:
                lock.release()

    async def _restore_worker(self, job: dict, item: dict, ipsw: dict, flags: list[str]):
        from .backend import error_response
        process = None
        reader_tasks = []
        try:
            self.cached_at.pop(item['udid'], None)
            args = ['--no-color', 'restore', 'update', '--ecid', item['ecid'], '--ipsw', ipsw['ipsw_path'], *flags]
            process = await self.runner.spawn('pymobiledevice3', args)
            job['phase'] = 'restore_started'
            self._persist_operation(job)
            async def consume(stream):
                buffer = ''
                while chunk := await stream.read(4096):
                    buffer += chunk.decode('utf-8', errors='replace')
                    lines = re.split(r'[\r\n]', buffer)
                    buffer = lines.pop()[-8192:]
                    for line in lines:
                        percentage = re.search(r'\b(\d{1,3}(?:\.\d+)?)%', line)
                        if percentage:
                            job['progress_percent'] = min(100, float(percentage.group(1)))
                        for word, phase in [('sending', 'sending_firmware'), ('extract', 'extracting_ipsw'),
                                            ('tss', 'requesting_signatures'), ('filesystem', 'restoring_filesystem'),
                                            ('reboot', 'rebooting'), ('verif', 'verifying')]:
                            if word in line.lower():
                                job['phase'] = phase
                                break
                # Do not save raw output, pair records or signing tickets.
            reader_tasks = [asyncio.create_task(consume(process.stdout)), asyncio.create_task(consume(process.stderr))]
            await asyncio.wait_for(asyncio.gather(process.wait(), *reader_tasks), timeout=7200)
            job['returncode'] = process.returncode
            if process.returncode != 0:
                raise CommandError('restore_failed', f'Restore process failed (exit {process.returncode}); device state must be checked.')
            job['phase'] = 'verifying_device_after_restore'
            self._persist_operation(job)
            deadline = time.monotonic() + getattr(self, 'restore_verify_timeout', 120)
            while time.monotonic() < deadline:
                try:
                    observed = await self._normal_info(item['udid'], fresh=True)
                    if observed['ecid'] == item['ecid'] and observed['build'] == ipsw['target_build']:
                        job.update(status='ok', phase='completed', verified=True, build=observed['build'],
                                   build_source='normal_observation_after_restore', build_observed_at=observed['observed_at'],
                                   progress_percent=100)
                        break
                except Exception:
                    pass
                await asyncio.sleep(2)
            else:
                raise CommandError('restore_not_verified', 'Process exited successfully, but the same ECID and target build were not observed in normal mode.')
        except asyncio.CancelledError:
            job.update(status='error', phase='interrupted', error={'code': 'server_stopped', 'message': 'Server stopped during restore; inspect the physical device before retrying.', 'retryable': False})
            raise
        except Exception as exc:
            result = error_response(exc, item)
            job.update(status='error', phase='failed', error=result.error.model_dump())
        finally:
            if process and process.returncode is None:
                process.kill()
                await process.wait()
            for task in reader_tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*reader_tasks, return_exceptions=True)
            job['finished_at'] = utc_now()
            self.cached_at.pop(item['udid'], None)
            try:
                self._persist_operation(job)
            finally:
                self.locks[item['udid']].release()

    async def operation_status(self, operation_id: str) -> Response:
        from .backend import error_response
        job = self.operations.get(operation_id)
        if not job and re.fullmatch('[a-f0-9]{32}', operation_id) and self.cache_path:
            path = self.cache_path.parent / (operation_id + '.json')
            if path.is_file():
                job = json.loads(path.read_text(encoding='utf-8'))
                if job['status'] == 'running':
                    job.update(status='error', phase='interrupted', error={'code': 'server_restarted',
                               'message': 'Server restarted; previous restore completion is unknown.', 'retryable': False})
        if not job:
            return error_response(CommandError('operation_not_found', 'Operation identifier not found.'))
        return self._job_response(job)
