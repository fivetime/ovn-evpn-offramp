# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import configparser
import contextlib
import datetime
import io
import ipaddress
import os
import re
import signal
import subprocess
from unittest import mock

from ovn_evpn_offramp import agent
from ovn_evpn_offramp import backends as backends_module
from ovn_evpn_offramp.cmd import main
from ovn_evpn_offramp import config
from ovn_evpn_offramp.backends import base
from ovn_evpn_offramp.backends import frr
from ovn_evpn_offramp.backends import kernel
from ovn_evpn_offramp import reconciler
from ovn_evpn_offramp.tests.unit import fakes
from ovn_evpn_offramp.tests.unit import nb_fixture
from ovn_evpn_offramp.tests.unit import test_agent
from ovn_evpn_offramp.tests.unit import test_config
from ovn_evpn_offramp.tests.unit import test_reconciler

ETC = os.path.join(os.path.dirname(__file__), '../../../etc')
SAMPLE = os.path.join(ETC, 'ovn-evpn-offramp.conf.sample')
UNIT = os.path.join(ETC, 'systemd/ovn-evpn-offramp.service')

LISTS = ('added', 'deleted', 'would_add', 'would_delete', 'held', 'refused',
         'manual', 'contested', 'covered', 'conflicts', 'errors',
         'problems')

DOCUMENTATION = [ipaddress.ip_network(prefix) for prefix in (
    '192.0.2.0/24', '198.51.100.0/24', '203.0.113.0/24', '2001:db8::/32')]


class MainTestCase(test_agent.AgentTestCase):

    def setUp(self):
        super().setUp()
        # Leave the signals and the logging of the test runner alone.
        for target, name in ((signal, 'signal'), (main.logging, 'setup')):
            patcher = mock.patch.object(target, name)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

    def _main(self, *args):
        """Run main() and return its result and its output."""
        # The real one would work on the network of this machine.
        assert 'status' in args or isinstance(main.agent.Agent, mock.Mock)
        out, err = io.StringIO(), io.StringIO()
        with (contextlib.redirect_stdout(out),
              contextlib.redirect_stderr(err)):
            result = main.main(['--config-file', self.path, *args])
        return result, out.getvalue(), err.getvalue()


class TestRun(MainTestCase):

    def _assert_refused(self, text, **options):
        self._configure(**options)
        with mock.patch.object(main.agent, 'Agent') as cls:
            result, out, err = self._main()
        self.assertEqual(2, result)
        self.assertEqual('', out)
        self.assertEqual(1, len(err.splitlines()), err)
        self.assertIn(text, err)
        cls.assert_not_called()

    def test_invalid_config_returns_2(self):
        self._assert_refused('garbage', public_ipv6_prefixes='garbage')
        self._assert_refused('mode', mode='delete-everything')
        self._assert_refused('reconcile_interval', reconcile_interval=0)
        self._assert_refused('bulk_removal_hold_time',
                             bulk_removal_hold_time=-1)
        self._assert_refused('automatic_removal',
                             automatic_removal='routes, everything')
        self._assert_refused('ovn_nb_connection', ovn_nb_connection='nohost')
        self._assert_refused('static_gateway_addresses',
                             external_network_devices=None)

    def test_automatic_removal_of_addresses_needs_the_other_kinds(self):
        for kinds in test_reconciler.INVALID_REMOVAL:
            with self.subTest(kinds=kinds):
                self._assert_refused(
                    '[DEFAULT] automatic_removal: addresses can only be '
                    'listed together with routes and announcements',
                    automatic_removal=', '.join(kinds))
        for kinds in test_reconciler.VALID_REMOVAL:
            with (self.subTest(kinds=kinds),
                  mock.patch.object(main.agent, 'Agent') as cls):
                self._configure(automatic_removal=', '.join(kinds))
                self.assertEqual((0, '', ''), self._main())
                cls.assert_called_once()

    def test_missing_config_file_returns_2(self):
        with mock.patch.object(main.agent, 'Agent') as cls:
            result, _, err = self._main()
        cls.assert_not_called()
        self.assertEqual(2, result)
        self.assertIn(self.path, err)

    def test_missing_bgp_as_returns_2(self):
        self._assert_refused('[frr] bgp_as', bgp_as=None)

    def test_backend_that_cannot_be_used_returns_2(self):
        self._assert_refused('[offramp] address_backend: unknown backend',
                             address_backend='nosuch')
        self._assert_refused('[offramp] announcement_backend: the kernel',
                             announcement_backend='kernel')

    def test_default_route_as_aggregate_returns_2(self):
        for entry in ('0.0.0.0/0', '::/0'):
            with self.subTest(entry=entry):
                self._assert_refused(
                    'invalid entry "%s" in [offramp] aggregate_announcements'
                    % entry, aggregate_announcements=entry)

    def test_backend_that_does_not_list_per_device_returns_2(self):
        class Unscoped(base.Backend):
            name = 'unscoped'
            kinds = frozenset({'routes'})

        with mock.patch.dict(backends_module._REGISTRY,
                             {'unscoped': Unscoped}):
            self._assert_refused('[offramp] route_backend: the unscoped',
                                 route_backend='unscoped')

    def test_backend_that_lists_announcements_per_device_returns_2(self):
        class Scoped(base.Backend):
            name = 'scoped'
            kinds = frozenset({'announcements'})
            capabilities = base.Capabilities(scoped=kinds)

        with mock.patch.dict(backends_module._REGISTRY, {'scoped': Scoped}):
            self._assert_refused('[offramp] announcement_backend: the scoped',
                                 announcement_backend='scoped')

    def test_bgp_as_is_only_required_by_the_frr_backend(self):
        class Other(base.Backend):
            name = 'other'
            kinds = frozenset({'announcements'})

        self._configure(bgp_as=None, announcement_backend='other')
        with (mock.patch.dict(backends_module._REGISTRY, {'other': Other}),
              mock.patch.object(main.agent, 'Agent') as cls):
            self.assertEqual((0, '', ''), self._main())
        cls.assert_called_once()

    def test_each_selected_backend_checks_its_configuration_once(self):
        self._configure()
        with (mock.patch.object(kernel.Kernel, 'check_config') as kernel_check,
              mock.patch.object(frr.Frr, 'check_config') as frr_check,
              mock.patch.object(main.agent, 'Agent')):
            self.assertEqual((0, '', ''), self._main())
        kernel_check.assert_called_once()
        frr_check.assert_called_once()

    def test_missing_nb_connection_returns_2(self):
        self._assert_refused('ovn_nb_connection', ovn_nb_connection=None)

    def test_ssl_needs_three_readable_files(self):
        files = {}
        for name in ('ovn_nb_private_key', 'ovn_nb_certificate',
                     'ovn_nb_ca_cert'):
            files[name] = os.path.join(self.dir, name + '.pem')
            with open(files[name], 'w'):
                pass
        # Any of the remotes may need them.
        ssl = {'ovn_nb_connection': 'tcp:192.0.2.1:6641, ssl:192.0.2.2:6641'}
        for name in files:
            for value in (None, os.path.join(self.dir, 'missing'), self.dir):
                with self.subTest(name=name, value=value):
                    self._assert_refused(name, **ssl,
                                         **{**files, name: value})
        with mock.patch.object(main.agent, 'Agent') as cls:
            self._configure(**ssl, **files)
            self.assertEqual((0, '', ''), self._main())
            cls.assert_called_once()
            # Without ssl they are not looked at.
            self._configure(ovn_nb_ca_cert='/missing')
            self.assertEqual((0, '', ''), self._main())

    def _run_until(self, signum):
        self._configure()

        def deliver():
            handlers = {call.args[0]: call.args[1]
                        for call in self.signal.call_args_list}
            handlers[signum](signum, None)
        self.nb.start = deliver

        real = agent.Agent

        def create(conf):
            return real(conf, nb=self.nb,
                        backends=fakes.mapping(self.k, self.f))
        with mock.patch.object(main.agent, 'Agent', side_effect=create):
            return self._main()

    def test_normal_stop_returns_0(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum=signum):
                self.assertEqual((0, '', ''), self._run_until(signum))
        self.assertEqual([], self._writes())

    def test_sighup_during_startup_is_not_lost(self):
        # Without a handler it would end the process for good.
        a = mock.Mock()

        def create(conf):
            signum, handler = self.signal.call_args.args
            self.assertEqual(signal.SIGHUP, signum)
            handler(signum, None)
            return a
        self._configure()
        with mock.patch.object(main.agent, 'Agent', side_effect=create):
            self.assertEqual(0, self._main()[0])
        self.assertEqual([mock.call.request_reload(), mock.call.run()],
                         a.method_calls)

    def test_agent_builds_the_real_backends(self):
        self._configure()
        conf = test_config.make_conf(['--config-file', self.path])
        a = agent.Agent(conf)
        backends = a.targets[0].backends
        self.assertIsInstance(backends['routes'], kernel.Kernel)
        self.assertIs(backends['addresses'], backends['routes'])
        self.assertIsInstance(backends['announcements'], frr.Frr)
        self.assertEqual(64500, backends['announcements'].bgp_as)


class TestLock(MainTestCase):

    def setUp(self):
        super().setUp()
        self.lock_file = self.state_file + '.lock'

    def test_second_instance_is_refused(self):
        self._configure()
        with main.take_lock(self.state_file):
            self.assertRaises(ValueError, main.take_lock, self.state_file)
            with mock.patch.object(main.agent, 'Agent') as cls:
                result, out, err = self._main()
            cls.assert_not_called()
        self.assertEqual((2, ''), (result, out))
        self.assertEqual(1, len(err.splitlines()), err)
        self.assertIn('another ovn-evpn-offramp is running (lock %s)'
                      % self.lock_file, err)

    def test_lock_is_held_while_the_agent_runs(self):
        self._configure()
        a = mock.Mock()
        a.run.side_effect = lambda: self.assertRaises(
            ValueError, main.take_lock, self.state_file)
        with mock.patch.object(main.agent, 'Agent', return_value=a):
            self.assertEqual((0, '', ''), self._main())
        a.run.assert_called_once_with()
        self.assertEqual(0o600, os.stat(self.lock_file).st_mode & 0o777)
        # A file left behind is no lock.
        main.take_lock(self.state_file).close()

    def test_lock_creates_the_directory_of_the_state_file(self):
        path = os.path.join(self.dir, 'new', 'state.json')
        main.take_lock(path).close()
        self.assertEqual(['state.json.lock'],
                         os.listdir(os.path.dirname(path)))

    def test_lock_file_that_cannot_be_opened_returns_2(self):
        self._configure()
        os.mkdir(self.lock_file)
        with mock.patch.object(main.agent, 'Agent') as cls:
            result, out, err = self._main()
        cls.assert_not_called()
        self.assertEqual((2, ''), (result, out))
        self.assertEqual(1, len(err.splitlines()), err)
        self.assertIn(self.lock_file, err)

    def test_status_works_while_the_lock_is_held(self):
        self._converged()
        with main.take_lock(self.state_file):
            result, out, err = self._main('status')
        self.assertEqual((0, ''), (result, err))
        self.assertIn('owned: 8', out)


class TestStatus(MainTestCase):

    def test_status_prints_last_report(self):
        self._converged()
        before = os.stat(self.state_file)
        result, out, err = self._main('status')
        self.assertEqual((0, ''), (result, err))
        self.assertIn(DEVICE_CIDR, out)
        self.assertIn(nb_fixture.DEVICE, out)
        self.assertIn(datetime.datetime.fromtimestamp(
            self.t).astimezone().isoformat(timespec='seconds'), out)
        self.assertIn('mode: enforce', out)
        self.assertIn('nb_synced: true', out)
        self.assertIn('added: 8', out)
        self.assertIn('owned: 8', out)
        # Reading only: neither replaced nor changed.
        after = os.stat(self.state_file)
        self.assertEqual((before.st_ino, before.st_mtime_ns),
                         (after.st_ino, after.st_mtime_ns))
        self.assertEqual({'test.conf', 'state.json'},
                         set(os.listdir(self.dir)))

    def test_status_lists_what_is_to_be_removed_by_hand(self):
        a = self._converged(automatic_removal='routes, announcements')
        self.assertIn('\nmanual: 0\n', self._main('status')[1])
        self.nb.snap = test_agent.EMPTY
        a.reconcile_once()
        self.t += 31
        a.reconcile_once()
        self.assertRegex(
            self._main('status')[1],
            r'(?m)^manual: 3\n(  - Address\(.*\): unwanted, to be removed by '
            r'hand \(automatic_removal\)\n){3}')

    def test_status_does_not_need_a_valid_agent_configuration(self):
        self._converged()
        self._configure(bgp_as=None, ovn_nb_connection=None,
                        public_ipv6_prefixes='garbage')
        self.assertEqual(0, self._main('status')[0])

    def test_status_without_state_file_returns_1(self):
        self._configure()
        result, out, err = self._main('status')
        self.assertEqual((1, ''), (result, out))
        self.assertIn(self.state_file, err)
        self.assertFalse(os.path.exists(self.state_file))

    def test_status_with_corrupt_state_returns_1(self):
        self._configure()
        with open(self.state_file, 'w') as f:
            f.write('{"version": 1')
        result, out, err = self._main('status')
        self.assertEqual((1, ''), (result, out))
        self.assertIn(self.state_file, err)
        with open(self.state_file) as f:
            self.assertEqual('{"version": 1', f.read())

    def test_status_shows_partial_runs(self):
        a = self._converged()
        self.assertNotIn('partial run', self._main('status')[1])
        self.t += 15
        self.f.down = True
        a.reconcile_once(kinds=test_agent.ANNOUNCEMENTS)
        _, out, _ = self._main('status')
        check = out[out.index('partial run for announcements:'):]
        self.assertIn(datetime.datetime.fromtimestamp(
            self.t).astimezone().isoformat(timespec='seconds'), check)
        self.assertIn('frr is down', check)

        # FRR has restarted and forgotten an announcement.
        self.f.down = False
        lost = min(self.f.all_networks)
        self.f.all_networks.discard(lost)
        a.reconcile_once(kinds=test_agent.ANNOUNCEMENTS)
        _, out, _ = self._main('status')
        check = out[out.index('partial run for announcements:'):]
        self.assertRegex(check, r'(?m)^  added: 1\n +- %s$' % re.escape(lost))
        self.assertIn('  mode: enforce\n  nb_synced: true\n', check)
        for name in LISTS:
            self.assertIn('  %s: ' % name, check)

        a.reconcile_once(kinds={'addresses', 'routes'})
        _, out, _ = self._main('status')
        self.assertLess(out.index('owned: '),
                        out.index('\npartial run for addresses, routes: '))
        self.assertIn('\npartial run for announcements: ', out)
        a.reconcile_once()
        self.assertNotIn('partial run', self._main('status')[1])

    def test_format_status_shows_conflicts_errors_and_pending(self):
        report = {'time': 1000, 'enforce': False, 'nb_synced': False,
                  'desired': None, 'actual': {}}
        report.update({name: ['one %s' % name, 'two %s' % name]
                       for name in LISTS})
        text = main.format_status(report, 1042)
        self.assertIn('(42 s ago)', text)
        self.assertIn('mode: observe', text)
        self.assertIn('nb_synced: false', text)
        for name in LISTS:
            self.assertRegex(text, r'(?m)^%s: 2\n.*one %s\n.*two %s$'
                             % (name, name, name))

    def test_format_status_shows_an_incomplete_run(self):
        report = reconciler.Report(time=1000, enforce=True, nb_synced=True)
        self.assertNotIn('incomplete',
                         main.format_status(report.to_dict(), 1042))
        report.incomplete = 'told to stop'
        self.assertIn('incomplete: told to stop',
                      main.format_status(report.to_dict(), 1042))

    def test_format_status_without_a_report(self):
        for report in ({}, {'partial': {}}, {'partial': {'routes': {}}}):
            self.assertIn('no report', main.format_status(report, 0))

    def test_format_status_with_missing_fields(self):
        # Written by another version of the agent.
        text = main.format_status(
            {'time': 1000, 'errors': ['boom'],
             'partial': {'announcements': {'added': ['a prefix']}}}, 1042)
        self.assertIn('(42 s ago)', text)
        self.assertIn('mode: unknown', text)
        self.assertIn('nb_synced: unknown', text)
        self.assertIn('added: 0', text)
        self.assertIn('contested: 0', text)
        self.assertIn('- boom', text)
        self.assertIn('partial run for announcements: unknown', text)
        self.assertIn('- a prefix', text)
        self.assertIn('mode: observe',
                      main.format_status({'enforce': False}, 0))


DEVICE_CIDR = nb_fixture.V4GW + '/15'


class TestSamples(test_agent.AgentTestCase):

    def _read(self, path):
        # Not everything is text.
        with open(path, encoding='utf-8', errors='replace') as f:
            return f.read()

    def _package_files(self):
        """Return the files to publish; docs/ has site data on purpose."""
        top = os.path.abspath(os.path.join(ETC, '..'))
        try:
            out = subprocess.run(
                ['git', '-C', top, 'ls-files', '-z'], check=True,
                capture_output=True, text=True, timeout=10).stdout
            names = [name for name in out.split('\0')
                     if name and not name.startswith('docs/')]
        except (OSError, subprocess.SubprocessError):
            names = []
        if names:
            return [path for name in names
                    if os.path.isfile(path := os.path.join(top, name))]
        # Not a checkout, or no git.
        paths = [os.path.join(top, name) for name in os.listdir(top)]
        paths = [path for path in paths if os.path.isfile(path)]
        for name in ('etc', 'ovn_evpn_offramp'):
            for directory, _, names in os.walk(os.path.join(top, name)):
                paths += [os.path.join(directory, name) for name in names
                          if not name.endswith('.pyc')]
        return paths

    def test_sample_config_loads_and_has_no_real_addresses(self):
        # This host may have the TLS files of the sample, so look for them in
        # a directory that does not.
        path = os.path.join(self.dir, 'sample.conf')
        with open(path, 'w') as f:
            f.write(self._read(SAMPLE).replace('/etc/ovn-evpn-offramp',
                                               self.dir))
        conf = test_config.make_conf(['--config-file', path])
        self.assertRaisesRegex(ValueError, 'ovn_nb_private_key',
                               main.check_config, conf)
        for name in ('ovn_nb_private_key', 'ovn_nb_certificate',
                     'ovn_nb_ca_cert'):
            conf.set_override(name, SAMPLE, 'ovn')
        main.check_config(conf)
        settings = config.load_settings(conf)
        self.assertEqual('observe', conf.mode)
        self.assertTrue(settings.external_network_devices and
                        settings.static_gateway_addresses and
                        settings.public_ipv6_prefixes and
                        settings.allowed_pool_prefixes and
                        settings.protected_prefixes)
        self.assertIn(conf.frr.bgp_as, range(64496, 64512))

        text = self._read(SAMPLE)
        found = [ipaddress.ip_interface(token) for token in re.findall(
            r'\d+(?:\.\d+){3}(?:/\d+)?'
            r'|(?<![\w:])[0-9a-fA-F]{1,4}:[0-9a-fA-F:]*:[0-9a-fA-F:]*'
            r'(?<=[0-9a-fA-F:])(?:/\d+)?', text)]
        self.assertGreater(len(found), 5)
        for interface in found:
            self.assertTrue(any(
                interface.version == prefix.version and
                interface.network.subnet_of(prefix)
                for prefix in DOCUMENTATION), interface)

    def test_no_site_addresses_in_package(self):
        # In two parts each, as this file is looked at too.
        site = re.compile('2400:' '2410|42389' '29166', re.IGNORECASE)
        found = self._package_files()
        with mock.patch.object(subprocess, 'run', side_effect=OSError):
            fallback = self._package_files()
        for paths in (found, fallback):
            self.assertIn(os.path.abspath(SAMPLE), paths)
            self.assertIn(os.path.abspath(nb_fixture.__file__), paths)
        for path in found:
            with self.subTest(path=path):
                self.assertIsNone(site.search(self._read(path)))

    def test_binary_files_can_be_read(self):
        path = os.path.join(self.dir, '.coverage')
        with open(path, 'wb') as f:
            f.write(b'SQLite\x00\xff\xfe')
        self.assertIn('SQLite', self._read(path))

    def test_route_protocol_name(self):
        text = self._read(os.path.join(
            ETC, 'iproute2/rt_protos.d/ovn-evpn-offramp.conf'))
        entries = [line.split() for line in text.splitlines()
                   if line and not line.startswith('#')]
        self.assertEqual([[str(kernel.ROUTE_PROTO), 'ovn-evpn-offramp']],
                         entries)

    def test_sample_config_has_every_option_with_a_comment(self):
        lines = self._read(SAMPLE).splitlines()
        for opt in (config.default_opts + config.ovn_opts +
                    config.offramp_opts):
            with self.subTest(opt.name):
                index = [i for i, line in enumerate(lines)
                         if re.match(r'%s\s*=' % opt.name, line)]
                self.assertEqual(1, len(index))
                self.assertTrue(lines[index[0] - 1].startswith('# '))

    def test_unit_file_has_no_stop_or_binding_directives(self):
        unit = configparser.ConfigParser(interpolation=None)
        unit.optionxform = str
        unit.read_string(self._read(UNIT))
        self.assertEqual({
            'Unit': {'Description': 'OVN EVPN off-ramp',
                     'After': 'frr.service network-online.target',
                     'Wants': 'network-online.target'},
            'Service': {
                'Type': 'simple',
                'ExecStart': '/opt/ovn-evpn-offramp/bin/ovn-evpn-offramp '
                             '--config-file '
                             '/etc/ovn-evpn-offramp/ovn-evpn-offramp.conf',
                'ExecReload': '/bin/kill -HUP $MAINPID',
                'Restart': 'on-failure',
                'User': 'root',
                'SupplementaryGroups': 'frrvty',
                'CapabilityBoundingSet': 'CAP_NET_ADMIN',
                'AmbientCapabilities': 'CAP_NET_ADMIN',
                'NoNewPrivileges': 'yes',
                'StateDirectory': 'ovn-evpn-offramp',
                'KillMode': 'mixed',
                'RestartForceExitStatus': 'SIGHUP'},
            'Install': {'WantedBy': 'multi-user.target'}},
            {name: dict(unit[name]) for name in unit.sections()})
