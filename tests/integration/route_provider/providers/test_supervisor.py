"""The shared supervisor every provider container runs: it sends the routes."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from request_gateway.route_provider.providers import supervisor


class FakeProcess:
    def __init__(self):
        self.returncode = None
        self.terminated = False

    def poll(self):
        return self.returncode

    def exit(self, code=1):
        self.returncode = code

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9


class Spawner:
    def __init__(self):
        self.processes = []
        self.commands = []

    def __call__(self, command, **_kwargs):
        self.commands.append(command)
        self.processes.append(FakeProcess())
        return self.processes[-1]


class RestartTests(unittest.TestCase):
    def test_exited_client_waits_its_pause_then_restarts_with_a_longer_pause(self):
        spawn = Spawner()
        item = supervisor.Running(supervisor.Client('psiphon-00', ['psiphon']), spawn)
        item.start(0.0)
        self.assertIsNone(item.tick(10.0))
        spawn.processes[-1].exit(2)
        self.assertEqual(item.tick(20.0), {'event': 'client_exited', 'name': 'psiphon-00', 'code': 2, 'retry_in': 5.0})
        self.assertIsNone(item.tick(24.0))
        self.assertEqual(item.tick(25.0), {'event': 'client_restarted', 'name': 'psiphon-00', 'restarts': 1})
        self.assertEqual(len(spawn.processes), 2)
        spawn.processes[-1].exit(2)
        self.assertEqual(item.tick(26.0)['retry_in'], 10.0)

    def test_pause_stops_growing_at_a_minute_and_resets_after_a_steady_run(self):
        spawn = Spawner()
        item = supervisor.Running(supervisor.Client('opera-eu', ['opera-proxy']), spawn)
        now = 0.0
        item.start(now)
        for _ in range(8):
            spawn.processes[-1].exit(1)
            now += 1
            pause = item.tick(now)['retry_in']
            now += pause
            item.tick(now)
        self.assertEqual(pause, 60.0)
        now += supervisor.STEADY_SECONDS + 1
        spawn.processes[-1].exit(1)
        self.assertEqual(item.tick(now)['retry_in'], 5.0)


class Sent:
    """The route provider as a provider sees it: the lists it took, or an error."""

    def __init__(self):
        self.lists = []
        self.error = None

    def __call__(self, routes):
        if self.error is not None:
            raise self.error
        self.lists.append(routes)


class SupervisorTests(unittest.TestCase):
    def place(self, root, host='psiphon'):
        return supervisor.Place(host, 'http://routes:18889', Path(root) / 'state',
                                Path(root) / 'tmp' / 'provider.ready')

    def test_start_writes_files_starts_clients_marks_ready_and_sends_the_routes(self):
        with tempfile.TemporaryDirectory() as root:
            where = self.place(root)
            config = where.state_dir / 'psiphon-00' / 'config.json'
            plan = supervisor.Plan(
                clients=[supervisor.Client('psiphon-00', ['psiphon', '-config', str(config)],
                                           files={config: '{"a": 1}\n'})],
                routes=[{'id': 'psiphon-00', 'upstream': 'http://psiphon:18100'}],
            )
            spawn, sent = Spawner(), Sent()
            run = supervisor.Supervisor('psiphon', plan, where, spawn=spawn, clock=lambda: 0.0, sleep=lambda _: None,
                                        pusher=supervisor.Pusher('psiphon', where.routes_url, send=sent))
            with contextlib.redirect_stdout(io.StringIO()):
                run.start()
            self.assertEqual(config.read_text(encoding='utf-8'), '{"a": 1}\n')
            if os.name != 'nt':
                self.assertEqual(config.stat().st_mode & 0o777, 0o600)
            self.assertEqual(sent.lists, [plan.routes])
            self.assertTrue(where.ready_file.is_file())
            self.assertEqual(spawn.commands, [['psiphon', '-config', str(config)]])
            with contextlib.redirect_stdout(io.StringIO()):
                run.stop()
            self.assertFalse(where.ready_file.exists())
            self.assertTrue(spawn.processes[0].terminated)
            # Stopping sends nothing: a restart with the same settings keeps the routes.
            self.assertEqual(sent.lists, [plan.routes])

    def test_a_provider_with_nothing_to_run_still_sends_an_empty_list(self):
        with tempfile.TemporaryDirectory() as root:
            where, sent = self.place(root, 'warp'), Sent()
            run = supervisor.Supervisor('warp', supervisor.Plan(), where, spawn=Spawner(), sleep=lambda _: None,
                                        pusher=supervisor.Pusher('warp', where.routes_url, send=sent))
            with contextlib.redirect_stdout(io.StringIO()):
                run.start()
            self.assertEqual(sent.lists, [[]])
            self.assertTrue(where.ready_file.is_file())

    def test_an_adapters_routes_are_sent_with_the_plans_as_they_change(self):
        class Adapter:
            def __init__(self):
                self.started = self.stopped = False
                self.current = []

            def start(self):
                self.started = True

            def stop(self):
                self.stopped = True

            def routes(self):
                return list(self.current)

        with tempfile.TemporaryDirectory() as root:
            adapter, sent, now = Adapter(), Sent(), [0.0]
            plan = supervisor.Plan(routes=[{'id': 'fixed', 'upstream': 'http://tor:1'}], adapter=adapter)
            run = supervisor.Supervisor('tor', plan, self.place(root, 'tor'), spawn=Spawner(), clock=lambda: now[0],
                                        sleep=lambda _: None,
                                        pusher=supervisor.Pusher('tor', 'http://routes:18889', send=sent))
            with contextlib.redirect_stdout(io.StringIO()):
                run.start()
                adapter.current = [{'id': 'tor-1', 'upstream': 'http://a:b@tor:19051'}]
                now[0] = 2.0
                run.tick()
                run.stop()
            self.assertTrue(adapter.started and adapter.stopped)
            self.assertEqual(sent.lists, [plan.routes, [*plan.routes, *adapter.current]])

    def test_the_clients_an_adapter_asks_for_are_started_changed_and_stopped_with_it(self):
        class Adapter:
            def __init__(self):
                self.wanted = []

            def start(self):
                self.wanted = [supervisor.Client('psiphon-at', ['psiphon', 'at'])]

            def stop(self):
                pass

            def routes(self):
                return []

            def clients(self):
                return list(self.wanted)

        with tempfile.TemporaryDirectory() as root:
            adapter, spawn = Adapter(), Spawner()
            plan = supervisor.Plan(clients=[supervisor.Client('psiphon-00', ['psiphon', '00'])], adapter=adapter)
            run = supervisor.Supervisor('psiphon', plan, self.place(root), spawn=spawn, clock=lambda: 0.0,
                                        sleep=lambda _: None,
                                        pusher=supervisor.Pusher('psiphon', 'http://r', send=Sent()))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                run.start()
                self.assertEqual(spawn.commands, [['psiphon', '00'], ['psiphon', 'at']])
                adapter.wanted = [supervisor.Client('psiphon-at', ['psiphon', 'at', '-v']),
                                  supervisor.Client('psiphon-be', ['psiphon', 'be'])]
                run.tick()
                self.assertTrue(spawn.processes[1].terminated)
                self.assertEqual(spawn.commands[2:], [['psiphon', 'at', '-v'], ['psiphon', 'be']])
                adapter.wanted = adapter.wanted[1:]
                run.tick()
                self.assertTrue(spawn.processes[2].terminated)
                self.assertEqual(sorted(run.running), ['psiphon-00', 'psiphon-be'])
                run.stop()
            self.assertTrue(all(process.terminated for process in spawn.processes))
            stopped = [json.loads(line)['name'] for line in out.getvalue().splitlines()
                       if json.loads(line)['event'] == 'client_stopped']
            self.assertEqual(stopped, ['psiphon-at', 'psiphon-at'])


class PusherTests(unittest.TestCase):
    def pusher(self):
        sent = Sent()
        return supervisor.Pusher('psiphon', 'http://routes:18889/', send=sent), sent

    def test_the_list_goes_on_a_change_and_again_every_push_interval(self):
        pusher, sent = self.pusher()
        routes = [{'id': 'psiphon-00', 'upstream': 'http://psiphon:18100'}]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertTrue(pusher.push(routes, 0.0))
            self.assertFalse(pusher.push(list(routes), 2.0))
            self.assertTrue(pusher.push([], 4.0))
            self.assertFalse(pusher.push([], 4.0 + supervisor.PUSH_SECONDS - 1))
            self.assertTrue(pusher.push([], 4.0 + supervisor.PUSH_SECONDS))
        self.assertEqual(sent.lists, [routes, [], []])
        self.assertEqual(pusher.url, 'http://routes:18889/v1/providers/psiphon/routes')
        # A send that changes nothing is not logged: one line per change.
        self.assertEqual([json.loads(line)['routes'] for line in out.getvalue().splitlines()], [1, 0])

    def test_a_failed_send_is_logged_once_and_tried_again_soon(self):
        pusher, sent = self.pusher()
        sent.error = ConnectionRefusedError('routes is down')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertFalse(pusher.push([], 0.0))
            self.assertFalse(pusher.push([], 1.0))
            self.assertFalse(pusher.push([], supervisor.RETRY_SECONDS))
            sent.error = None
            self.assertTrue(pusher.push([], supervisor.RETRY_SECONDS * 2))
        events = [json.loads(line)['event'] for line in out.getvalue().splitlines()]
        self.assertEqual(events, ['routes_push_failed', 'routes_pushed'])

    def test_put_sends_the_list_and_reports_the_route_providers_reason(self):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        bodies = []

        class Routes(BaseHTTPRequestHandler):
            def do_PUT(self):
                bodies.append((self.path, json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                bad = bodies[-1][1]['routes'] and bodies[-1][1]['routes'][0]['id'] == 'bad'
                body = json.dumps({'error': 'invalid_upstream'} if bad else {'routes': 0}).encode()
                self.send_response(400 if bad else 200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = HTTPServer(('127.0.0.1', 0), Routes)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        pusher = supervisor.Pusher('hide_me', f'http://127.0.0.1:{server.server_address[1]}')
        self.assertEqual(pusher.put([]), {'routes': 0})
        with self.assertRaisesRegex(RuntimeError, '^HTTP 400 invalid_upstream$'):
            pusher.put([{'id': 'bad', 'upstream': 'http://x'}])
        self.assertEqual(bodies[0], ('/v1/providers/hide_me/routes', {'routes': []}))


class EntryPointTests(unittest.TestCase):
    def test_plan_prints_routes_and_fails_when_a_program_is_not_installed(self):
        def build(env, where):
            return supervisor.Plan(
                clients=[supervisor.Client('x', ['no-such-program-71']), supervisor.Client('py', [sys.executable])],
                routes=[{'id': 'x', 'upstream': f'http://{where.host}:1'}],
            )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = supervisor.main('x', 'x-host', build, argv=['--plan'])
        report = json.loads(out.getvalue())
        self.assertEqual(code, 1)
        self.assertEqual(report['clients'], ['x', 'py'])
        self.assertEqual(report['missing_programs'], ['no-such-program-71'])
        self.assertEqual(report['routes'][0]['upstream'], 'http://x-host:1')

    def test_plan_shows_and_checks_the_adapters_clients_and_routes_too(self):
        class Adapter:
            def clients(self):
                return [supervisor.Client('found', ['no-such-program-98'])]

            def routes(self):
                return [{'id': 'found', 'upstream': 'http://x-host:2'}]

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = supervisor.main('x', 'x-host', lambda env, where: supervisor.Plan(adapter=Adapter()),
                                   argv=['--plan'])
        report = json.loads(out.getvalue())
        self.assertEqual((code, report['clients'], report['missing_programs']), (1, ['found'], ['no-such-program-98']))
        self.assertEqual([r['id'] for r in report['routes']], ['found'])

    def test_place_reads_the_compose_environment(self):
        where = supervisor.place('hide-me', {'ROUTES_URL': 'http://r:1/', 'STATE_DIR': '/s', 'READY_FILE': '/t/ready'})
        self.assertEqual((where.host, where.routes_url, where.state_dir, where.ready_file),
                         ('hide-me', 'http://r:1', Path('/s'), Path('/t/ready')))
        self.assertEqual(supervisor.place('hide-me', {'PROVIDER_HOST': 'other'}).host, 'other')
        default = supervisor.place('warp', {})
        self.assertEqual((default.routes_url, default.ready_file), ('http://routes:18889', Path('/tmp/provider.ready')))


if __name__ == '__main__':
    unittest.main()
