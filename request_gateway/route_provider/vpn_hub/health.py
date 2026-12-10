"""Health checks of the routes: each route's exit IP, ping and speed.

``HealthChecks`` checks a new route at once, then every route on its interval: its exit
IP through the route and its ping, and its speed on ``speed_interval`` (30 min by
default), after an error and whenever the exit changed. A confirmed exit change closes
the route's connections. A route pinned to the exit its provider found fails its
check on another exit (``service_policy.py``, D-122). Manual check jobs (``POST
/v1/checks``) run here too, one bandwidth sample at a time. A client checks its own exit
IP.
"""
import asyncio
import secrets
import time

from request_gateway.route_provider.network import observe_ip
from request_gateway.route_provider.vpn_hub import service_policy


class HealthChecks:
    """The health checks of ``VPNHub``'s routes. Results go to the check store
    (``check_store.py``)."""

    def begin_check(self, provider, stage):
        key = secrets.token_hex(8)
        provider.checks[key] = {'stage': stage, 'started_at': time.time()}
        return key

    def update_check(self, provider, key, stage):
        if key in provider.checks:
            provider.checks[key]['stage'] = stage

    def end_check(self, provider, key):
        provider.checks.pop(key, None)

    def pinned_exit(self, provider):
        return service_policy.pinned_exit(self.config, provider)

    async def check(self, provider):
        started = time.perf_counter()
        check_key = self.begin_check(provider, 'Проверка IP')
        try:
            address = await asyncio.wait_for(observe_ip(provider.upstream), 35)
            # A confirmed change invalidates the old pin even if discovery rules
            # reject the new address. Compare the current value after awaiting:
            # another completed check may already have observed the same change.
            if provider.exit_ip and provider.exit_ip != address:
                provider.exit_ip = address
                self.changed(provider)
                self.telemetry.changed(provider.service, 'moved')
            provider.exit_ip = address
            expected = self.pinned_exit(provider)
            if expected and expected != address:
                raise ConnectionError('egress_changed_since_discovery')
            provider.healthy, provider.error = True, None
            provider.latency_ms = round((time.perf_counter() - started) * 1000)
        except Exception as exc:
            provider.healthy, provider.error = False, type(exc).__name__
        finally:
            self.end_check(provider, check_key)
        provider.checked_at = time.time()
        self.telemetry.checked(provider, time.perf_counter() - started)

    async def _connection_bandwidth(self, provider, progress):
        from request_gateway.route_provider.vpn_hub.speed import bandwidth
        # A cancelled watcher still owns its blocking probe until it finishes.
        # Shutdown can then close the provider without leaving a detached probe.
        task = asyncio.create_task(asyncio.to_thread(
            bandwidth, provider.upstream, 262144, 65536, progress))
        cancelled = False
        while True:
            try:
                result = await asyncio.shield(task)
                break
            except asyncio.CancelledError:
                if task.cancelled():
                    raise
                cancelled = True
            except Exception:
                if cancelled:
                    raise asyncio.CancelledError from None
                raise
        if cancelled:
            raise asyncio.CancelledError
        return result

    async def check_connection(self, provider):
        # Automatic cycles are bounded by check_semaphore, not the single lock
        # reserved for sequential manual bandwidth jobs. Every cycle still
        # measures IP, latency and speed together under the current host load.
        key = self.begin_check(provider, 'Проверка IP')
        try:
            await self.check(provider)
            if provider.healthy and self.speed_due(provider):
                ip = provider.exit_ip
                loop = asyncio.get_running_loop()
                def progress(stage):
                    loop.call_soon_threadsafe(self.update_check, provider, key, stage)
                provider.speed = await self._connection_bandwidth(provider, progress)
                provider.speed['exit_ip'] = ip
            self.schedule_check_save()
        finally:
            self.end_check(provider, key)
            provider.next_check_at = time.time() + self.check_interval(provider)

    def check_interval(self, provider):
        """Seconds to the next health check: healthy routes every healthy_interval,
        others every health_interval. ~230 routes checked every 30 s cost the Hub
        about 0.7 CPU core (30.11.2026). A client checks its exit IP itself."""
        base = max(5, float(self.config.get('health_interval', 30)))
        if provider.healthy:
            return max(base, float(self.config.get('healthy_interval', base)))
        return base

    async def watch_provider(self, provider):
        """Check a new route's exit at once, then the route with its speed on its interval,
        until it is retired or the route provider stops."""
        async with self.first_check_semaphore:
            if self.stop_event.is_set() or provider.retired:
                return
            await self.check(provider)
        provider.initialized = True
        while not self.stop_event.is_set() and not provider.retired:
            interval = self.check_interval(provider)
            async with self.check_semaphore:
                if self.stop_event.is_set() or provider.retired:
                    break
                provider.next_check_at = 0
                try:
                    await self.check_connection(provider)
                except Exception as exc:
                    # A transient persistence/helper failure must not kill
                    # this route's watcher and leave old health advertised.
                    provider.healthy = False
                    provider.error = type(exc).__name__
                    provider.next_check_at = time.time() + interval
            try:
                await asyncio.wait_for(self.stop_event.wait(), interval)
            except asyncio.TimeoutError:
                pass

    async def health_loop(self):
        await asyncio.gather(*(self.watch_provider(provider) for provider in list(self.providers.values())
                               if provider.config.get('enabled', True)))

    def speed_due(self, provider):
        # A bandwidth sample costs ~320 KiB through the provider. IP and
        # latency stay on every cycle; speed is refreshed on its own interval,
        # after an error, and whenever the exit IP changed.
        speed = provider.speed or {}
        interval = max(0.0, float(self.config.get('speed_interval', 1800)))
        if (speed.get('measured_at') and getattr(provider, 'connections', 0) > 0
                and speed.get('exit_ip') == provider.exit_ip):
            # Collector traffic is using the route now; a sample would compete
            # with it. The next idle cycle measures.
            return False
        return (speed.get('exit_ip') != provider.exit_ip or bool(speed.get('error'))
                or time.time() - float(speed.get('measured_at') or 0) >= interval)

    async def check_selected(self, job, providers, with_speed, download_bytes, upload_bytes):
        from request_gateway.route_provider.vpn_hub.speed import bandwidth
        budget = 64 * 1024 * 1024
        try:
            for provider in providers:
                job['current'] = provider.id
                await self.check(provider)
                if with_speed and provider.healthy:
                    if budget < download_bytes + upload_bytes:
                        job['error'] = 'batch_64_mib_limit'
                        break
                    async with self.speed_lock:
                        speed_ip = provider.exit_ip
                        check_key = self.begin_check(provider, 'Скачивание')
                        loop = asyncio.get_running_loop()
                        def progress(stage, p=provider, k=check_key):
                            loop.call_soon_threadsafe(self.update_check, p, k, stage)
                        try:
                            provider.speed = await asyncio.to_thread(
                                bandwidth, provider.upstream, download_bytes, upload_bytes, progress)
                            provider.speed['exit_ip'] = speed_ip
                        finally:
                            self.end_check(provider, check_key)
                        budget -= download_bytes + upload_bytes
                    await self.check(provider)
                job['done'] += 1
            await self.save_checks()
        except Exception as exc:
            job['error'] = type(exc).__name__
        finally:
            job.update(finished=True, current=None, finished_at=time.time())
