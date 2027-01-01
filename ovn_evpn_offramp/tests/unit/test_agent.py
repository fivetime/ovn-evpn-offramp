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

import dataclasses
import io
import ipaddress
import logging
import os
import signal
import tempfile
import threading
import time
import unittest
from unittest import mock

from oslo_config import cfg
from oslo_config.sources import _uri
from oslo_log import formatters
from oslo_log import log

from ovn_evpn_offramp import agent
from ovn_evpn_offramp.backends import base
from ovn_evpn_offramp.cmd import main
from ovn_evpn_offramp import model
from ovn_evpn_offramp import reconciler
from ovn_evpn_offramp import state
from ovn_evpn_offramp.tests.unit import fakes
from ovn_evpn_offramp.tests.unit import nb_fixture
from ovn_evpn_offramp.tests.unit import test_config
from ovn_evpn_offramp.tests.unit import test_reconciler

DEVICE = nb_fixture.DEVICE
D = model.compute_desired(nb_fixture.real_shape(), nb_fixture.settings())
EMPTY = model.Snapshot((), {})
MAPPING = '%s:%s' % (nb_fixture.EXTERNAL_SWITCH, DEVICE)
TENANT = ', '.join(map(str, nb_fixture.settings().public_ipv6_prefixes))
ANNOUNCEMENTS = frozenset({'announcements'})
NEW_TENANT = '2001:db8:5::/48'
NEW_SUBNET = '2001:db8:5:1::/64'


def config_text(**options):
    """Return a configuration file with some options changed.

    None leaves an option out.
    """
    values = {
        'DEFAULT': {'mode': 'enforce', 'state_file': None,
                    'reconcile_interval': None,
                    'announcement_reconcile_interval': None,
                    'removal_hold_time': None,
                    'bulk_removal_hold_time': None,
                    'automatic_removal': None},
        'frr': {'bgp_as': 64500},
        'ovn': {'ovn_nb_connection': 'tcp:127.0.0.1:1',
                'ovn_nb_private_key': None, 'ovn_nb_certificate': None,
                'ovn_nb_ca_cert': None},
        'offramp': {'external_network_devices': MAPPING,
                    'public_ipv6_prefixes': TENANT,
                    'static_gateway_addresses': None,
                    'address_backend': None, 'route_backend': None,
                    'announcement_backend': None,
                    'aggregate_announcements': None,
                    'protected_prefixes': '10.0.0.0/8, fc00::/7'}}
    lines = []
    for group, defaults in values.items():
        lines.append('[%s]' % group)
        for name, value in defaults.items():
            value = options.pop(name, value)
            if value is not None:
                lines.append('%s = %s' % (name, value))
    assert not options, options
    return '\n'.join(lines) + '\n'


def with_subnet(snap, network):
    """Give the first router one more tenant subnet."""
    first, *others = snap.routers
    port = model.RouterPort('lrp-new', (network,))
    return dataclasses.replace(snap, routers=(
        dataclasses.replace(first, ports=first.ports + (port,)), *others))


def wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.005)
    return True


class FakeNb:

    def __init__(self, snap=None, synced_value=True):
        self.snap = nb_fixture.real_shape() if snap is None else snap
        self.connections = 0
        self.synced_value = synced_value
        self.started = self.stopped = 0

    def start(self):
        self.started += 1

    def stop(self):
        self.stopped += 1

    @property
    def synced_value(self):
        return self._synced

    @synced_value.setter
    def synced_value(self, value):
        self._synced = value
        self.connections += value

    def sync_id(self):
        return self.connections if self._synced else None

    def snapshot(self):
        if not self.synced_value:
            raise RuntimeError('not synchronised')
        return self.snap


class AgentTestCase(unittest.TestCase):

    def setUp(self):
        super().setUp()
        # Keep the output clean; assertLogs still sees everything.
        root = logging.getLogger()
        handlers, level = root.handlers[:], root.level
        root.handlers[:] = [logging.NullHandler()]

        def restore():
            root.handlers[:] = handlers
            root.setLevel(level)
        self.addCleanup(restore)

        tmp = tempfile.TemporaryDirectory(dir='/var/tmp')
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.path = os.path.join(self.dir, 'test.conf')
        self.state_file = os.path.join(self.dir, 'state.json')
        self.t = 1000
        self.loop_clock = time.monotonic
        self.nb = FakeNb()
        self.k = fakes.FakeKernel()
        self.f = fakes.FakeFrr()

    def _configure(self, **options):
        options.setdefault('state_file', self.state_file)
        with open(self.path, 'w') as f:
            f.write(config_text(**options))

    def _agent(self, **options):
        self._configure(**options)
        conf = test_config.make_conf(['--config-file', self.path])
        return agent.Agent(conf, nb=self.nb,
                           backends=fakes.mapping(self.k, self.f),
                           now=lambda: self.t, monotonic=lambda: self.t,
                           loop_clock=self.loop_clock)

    def _writes(self):
        return self.k.writes + self.f.writes

    def _clear_writes(self):
        self.k.writes.clear()
        self.f.writes.clear()

    def _converged(self, **options):
        """Return an agent that has added everything itself."""
        a = self._agent(**options)
        report = a.reconcile_once()
        self.assertEqual([], report.errors + report.conflicts)
        self._assert_complete()
        self._clear_writes()
        return a

    def _assert_complete(self):
        self.assertEqual(D.addresses, self.k.all_addresses)
        self.assertEqual(D.routes, self.k.all_routes)
        self.assertEqual(D.announcements, self.f.all_networks)

    def _start(self, a):
        """Run the loop in a thread that ends with the test."""
        thread = threading.Thread(target=a.run)

        def finish():
            a.stop()
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.addCleanup(finish)
        thread.start()
        return thread

    def _record_runs(self, a):
        """Return a list that gets, for every run, whether it is partial."""
        runs = []
        real = a.targets[0].reconciler.run

        def run(*args, **kwargs):
            report = real(*args, **kwargs)
            runs.append(kwargs['kinds'] is not None)
            return report
        a.targets[0].reconciler.run = run
        return runs


class TestReconcileOnce(AgentTestCase):

    def test_reconcile_once_enforce_converges(self):
        report = self._agent().reconcile_once()
        self.assertEqual(3, len(self.k.all_addresses))
        self.assertEqual(2, len(self.k.all_routes))
        self._assert_complete()
        self.assertEqual([], report.errors)
        self.assertTrue(report.enforce)

    def test_observe_is_default_and_writes_nothing(self):
        report = self._agent(mode=None).reconcile_once()
        self.assertFalse(report.enforce)
        self.assertEqual(8, len(report.would_add))
        self.assertEqual([], self._writes())

    def test_static_gateway_address_device_is_managed(self):
        report = self._agent(
            static_gateway_addresses='192.0.2.1/24:br-static').reconcile_once()
        self.assertEqual([], report.errors)
        self.assertIn(model.Address('br-static', '192.0.2.1/24'),
                      self.k.all_addresses)

    def test_announcements_only_leaves_the_kernel_alone(self):
        a = self._converged()
        self.k.wipe()
        self.f.all_networks.clear()
        a.reconcile_once(kinds=ANNOUNCEMENTS)
        self.assertEqual([], self.k.writes)
        self.assertEqual(D.announcements, self.f.all_networks)

    def test_announcements_only_uses_the_nb_data_of_the_last_full_run(self):
        # A new pool: its address must come before its announcement.
        a = self._converged()
        first, *others = self.nb.snap.routers
        port = model.RouterPort('lrp-pool', ('192.0.2.5/24',))
        route = model.StaticRoute('0.0.0.0/0', '192.0.2.1', True)
        self.nb.snap = model.Snapshot(
            (dataclasses.replace(
                first, ports=first.ports + (port,),
                static_routes=first.static_routes + (route,)), *others),
            {**self.nb.snap.port_switches,
             'lrp-pool': nb_fixture.EXTERNAL_SWITCH})
        report = a.reconcile_once(kinds=ANNOUNCEMENTS)
        self.assertTrue(report.nb_synced)
        self.assertEqual([], self._writes())
        a.reconcile_once()
        self.assertEqual(['add_address'], [n for n, _ in self.k.writes])
        self.assertEqual([('add_network', '192.0.2.0/24')], self.f.writes)

    def test_announcements_only_before_the_first_full_run_knows_nothing(self):
        report = self._agent().reconcile_once(kinds=ANNOUNCEMENTS)
        self.assertIsNone(report.desired)
        self.assertFalse(report.nb_synced)
        self.assertEqual([], self._writes())

    def test_announcements_only_after_nb_is_back_does_not_trust_old_data(self):
        a = self._converged()
        self.nb.synced_value = False
        a.reconcile_once()
        self.nb.synced_value = True
        self.assertFalse(a.reconcile_once(kinds=ANNOUNCEMENTS).nb_synced)
        a.reconcile_once()
        self.assertTrue(a.reconcile_once(kinds=ANNOUNCEMENTS).nb_synced)
        self.nb.synced_value = False
        self.assertFalse(a.reconcile_once(kinds=ANNOUNCEMENTS).nb_synced)

    def test_announcements_only_after_a_reconnect_distrusts_old_data(self):
        a = self._converged()
        self.assertTrue(a.reconcile_once(kinds=ANNOUNCEMENTS).nb_synced)
        # Lost and back before any run has noticed.
        self.nb.synced_value = False
        self.nb.synced_value = True
        self.assertFalse(a.reconcile_once(kinds=ANNOUNCEMENTS).nb_synced)
        self.assertTrue(a.reconcile_once().nb_synced)
        self.assertTrue(a.reconcile_once(kinds=ANNOUNCEMENTS).nb_synced)

    def test_announcements_only_after_a_failed_full_run_is_not_synced(self):
        a = self._converged()
        with mock.patch.object(a.targets[0].reconciler, 'run',
                               side_effect=RuntimeError('boom')):
            self.assertRaises(RuntimeError, a.reconcile_once)
        self.assertFalse(a.reconcile_once(kinds=ANNOUNCEMENTS).nb_synced)

    def test_nb_never_synced_does_nothing(self):
        self._converged()
        self.nb.synced_value = False
        self.nb.snap = EMPTY
        report = self._agent().reconcile_once()
        self.assertFalse(report.nb_synced)
        self.assertIsNone(report.desired)
        self.assertEqual([], self._writes())

    def test_restart_while_nb_down_only_restores_owned(self):
        # One address was there before the agent, so it is not owned.
        foreign, lost, *_ = sorted(D.addresses, key=repr)
        self.k.all_addresses.add(foreign)
        self._converged()
        self.nb.synced_value = False
        self.k.all_addresses -= {foreign, lost}
        a = self._agent()
        self.t += 3600
        a.reconcile_once()
        self.t += 3600
        a.reconcile_once()
        self.assertEqual([('add_address', lost)], self._writes())

    def test_nb_lost_keeps_last_desired_and_never_deletes(self):
        a = self._converged()
        self.nb.synced_value = False
        self.nb.snap = EMPTY
        self.t += 3600
        report = a.reconcile_once()
        self.assertFalse(report.nb_synced)
        self.assertIsNotNone(report.desired)
        self.assertEqual([], self._writes())

        lost = min(self.k.all_addresses, key=repr)
        self.k.all_addresses.discard(lost)
        a.reconcile_once()
        self.assertEqual([('add_address', lost)], self._writes())
        self._assert_complete()

    def test_nb_lost_between_synced_and_snapshot(self):
        a = self._converged()
        self.nb.snapshot = mock.Mock(side_effect=RuntimeError('lost'))
        report = a.reconcile_once()
        self.assertFalse(report.nb_synced)
        self.assertIsNotNone(report.desired)

    def test_nb_back_with_empty_data_still_honours_hold_and_bulk(self):
        a = self._converged()
        self.nb.synced_value = False
        a.reconcile_once()
        self.nb.synced_value = True
        self.nb.snap = EMPTY
        self.assertEqual(8, len(a.reconcile_once().held))
        self.t += 31
        self.assertEqual(8, len(a.reconcile_once().refused))
        self.assertEqual([], self._writes())
        self._assert_complete()

    def test_restart_writes_nothing(self):
        self._converged()
        report = self._agent().reconcile_once()
        self.assertTrue(report.nb_synced)
        self.assertEqual([], self._writes())

    def test_guard_gap_follows_intervals(self):
        for options, expected in (
                ({}, reconciler.GUARD_GAP),
                ({'reconcile_interval': 300}, 900),
                ({'announcement_reconcile_interval': 400}, 1200)):
            with self.subTest(options=options):
                a = self._agent(**options)
                with mock.patch.object(a.targets[0].reconciler, 'run') as run:
                    a.reconcile_once()
                self.assertEqual(expected, run.call_args.kwargs['guard_gap'])

    def test_delete_timers_survive_a_long_interval(self):
        a = self._converged(reconcile_interval=300)
        gone = 'r2'
        self.nb.snap = dataclasses.replace(self.nb.snap, routers=tuple(
            r for r in self.nb.snap.routers if r.name != gone))
        self.assertEqual(1, len(a.reconcile_once().held))
        self.t += 300
        self.assertEqual(1, len(a.reconcile_once().deleted))

    def test_reconciles_do_not_overlap(self):
        a = self._agent()
        inside = threading.Event()
        proceed = threading.Event()
        runs = []

        def run(*args, **kwargs):
            runs.append(threading.current_thread())
            inside.set()
            proceed.wait(5)
        a.targets[0].reconciler.run = run
        threads = [threading.Thread(target=a.reconcile_once)
                   for _ in range(2)]
        for thread in threads:
            thread.start()
            self.addCleanup(thread.join, 5)
        self.addCleanup(proceed.set)
        self.assertTrue(inside.wait(5))
        time.sleep(0.05)
        self.assertEqual(1, len(runs))
        proceed.set()
        self.assertTrue(wait_for(lambda: len(runs) == 2))


class TestTargets(AgentTestCase):

    def test_one_target_with_the_state_file(self):
        a = self._agent()
        target, = a.targets
        self.assertEqual('default', target.name)
        self.assertEqual(self.state_file, target.state.path)
        self.assertEqual(a.options.settings, target.settings)

    def test_reload_changes_the_settings_of_the_target(self):
        a = self._agent()
        self._configure(public_ipv6_prefixes=NEW_TENANT)
        a.reload()
        self.assertEqual(a.options.settings, a.targets[0].settings)
        self.assertEqual((ipaddress.ip_network(NEW_TENANT),),
                         a.targets[0].settings.public_ipv6_prefixes)


class TestReload(AgentTestCase):

    def test_reload_picks_up_new_tenant_prefix(self):
        self.nb.snap = with_subnet(self.nb.snap, '2001:db8:5:1::1/64')
        a = self._converged()
        self._configure(public_ipv6_prefixes='%s, %s' % (TENANT, NEW_TENANT))
        a.reload()
        self.assertEqual({NEW_SUBNET}, {route.dst for route in
                                        self.k.all_routes - D.routes})
        self.assertEqual(['add_route'], [name for name, _ in self._writes()])

    def test_reload_keeps_state_and_reconciler(self):
        a = self._converged()
        target = a.targets[0]
        before = target.reconciler, target.reconciler.state
        self._configure(mode='observe')
        a.reload()
        self.assertEqual(before, (target.reconciler, target.reconciler.state))
        self.assertEqual([], self._writes())

    def test_reload_with_bad_config_keeps_old_settings(self):
        a = self._converged()
        before = a.reconcile_once()
        self._configure(public_ipv6_prefixes='garbage')
        with self.assertLogs('ovn_evpn_offramp.agent', 'ERROR') as logs:
            a.reload()
        self.assertIn('garbage', logs.output[0])
        self.assertEqual(before, a.reconcile_once())
        self.assertEqual([], self._writes())

    def test_reload_is_all_or_nothing(self):
        a = self._agent(mode='observe')
        before = a.options
        new = {'mode': 'enforce', 'reconcile_interval': 7,
               'announcement_reconcile_interval': 3, 'removal_hold_time': 1,
               'bulk_removal_hold_time': 5, 'automatic_removal': 'routes'}
        for bad in ({'public_ipv6_prefixes': 'garbage'},
                    {'reconcile_interval': 0},
                    {'mode': 'delete-everything'},
                    {'bulk_removal_hold_time': -1},
                    {'automatic_removal': 'routes, everything'},
                    # Nothing left to manage: the agent would not start.
                    {'external_network_devices': None}):
            with self.subTest(bad=bad):
                self._configure(**{**new, **bad})
                with self.assertLogs('ovn_evpn_offramp.agent', 'ERROR'):
                    a.reload()
                self.assertEqual(before, a.options)
                self.assertFalse(a.reconcile_once().enforce)
        with self.subTest('no file'):
            os.unlink(self.path)
            with self.assertLogs('ovn_evpn_offramp.agent', 'ERROR'):
                a.reload()
            self.assertEqual(before, a.options)
        self.assertEqual([], self._writes())

        # A good file is still accepted afterwards.
        self._configure(**new)
        a.reload()
        self.assertEqual(
            (True, 7, 3, 1, 5, {'routes'}),
            (a.options.enforce, a.options.reconcile_interval,
             a.options.announcement_reconcile_interval, a.options.hold_time,
             a.options.bulk_hold_time, a.options.automatic_removal))
        self._assert_complete()

    def test_rejected_reload_leaves_no_trace(self):
        a = self._agent(mode='enforce', bulk_removal_hold_time=600)
        for bad in ({'bulk_removal_hold_time': -5},
                    {'bulk_removal_hold_time': 1,
                     'automatic_removal': 'addresses'},
                    {'bulk_removal_hold_time': 1,
                     'public_ipv6_prefixes': 'garbage'},
                    {'bulk_removal_hold_time': 1,
                     'bgp_as': 'garbage'}):
            with self.subTest(bad=bad):
                self._configure(mode='observe', **bad)
                with self.assertLogs(level='INFO') as logs:
                    a.reload()
                self.assertEqual(1, len(logs.output), logs.output)
                self.assertIn('reload rejected, previous configuration stays '
                              'in effect: ', logs.output[0])
                self.assertEqual('enforce', a.conf.mode)
                self.assertEqual(600, a.conf.bulk_removal_hold_time)
        # The next one is compared with what is in effect.
        self._configure(bulk_removal_hold_time=20)
        with self.assertLogs('oslo_config', 'INFO') as logs:
            a.reload()
        self.assertEqual(1, len(logs.output), logs.output)
        self.assertIn('bulk_removal_hold_time changed from [600] to [20]',
                      logs.output[0])

    def test_reload_with_aggregates(self):
        a = self._converged()
        n6, = (prefix for prefix in D.announcements if ':' in prefix)
        aggregate = '2001:db8:ef28:2a00:2::/80'
        self.f.all_networks.add(aggregate)
        a.reconcile_once()
        before = a.options
        # All or nothing.
        self._configure(aggregate_announcements='%s, ::/0' % aggregate,
                        removal_hold_time=1)
        with self.assertLogs('ovn_evpn_offramp.agent', 'ERROR') as logs:
            a.reload()
        self.assertIn('aggregate_announcements', logs.output[0])
        self.assertEqual(before, a.options)

        self._configure(aggregate_announcements=aggregate)
        a.reload()
        self.assertEqual([], self._writes())
        self.t += 29
        a.reconcile_once(ANNOUNCEMENTS)
        self.assertEqual([], self._writes())
        self.t += 1
        a.reconcile_once(ANNOUNCEMENTS)
        self.assertEqual([('del_network', n6)], self._writes())
        # And back.
        self._configure()
        a.reload()
        self.assertEqual([('del_network', n6), ('add_network', n6)],
                         self._writes())
        self._clear_writes()

    def test_reload_keeps_values_from_the_environment(self):
        values = {'OS_DEFAULT__REMOVAL_HOLD_TIME': '300',
                  'OS_OFFRAMP__PUBLIC_IPV6_PREFIXES': NEW_TENANT}
        with mock.patch.dict(os.environ, values):
            a = self._agent(public_ipv6_prefixes=None)
            before = a.options
            self.assertEqual(300, before.hold_time)
            self.assertEqual([NEW_TENANT], list(map(
                str, before.settings.public_ipv6_prefixes)))
            with self.assertLogs('ovn_evpn_offramp.agent', 'INFO') as logs:
                a.reload()
        self.assertIn('configuration reloaded', logs.output[0])
        self.assertEqual(before, a.options)

    def test_reload_keeps_values_from_a_config_source(self):
        remote = ('[DEFAULT]\nremoval_hold_time = 300\n'
                  '[offramp]\npublic_ipv6_prefixes = %s\n' % NEW_TENANT)
        self._configure(public_ipv6_prefixes=None)
        with open(self.path) as f:
            text = f.read()
        with open(self.path, 'w') as f:
            f.write(text.replace(
                '[DEFAULT]', '[DEFAULT]\nconfig_source = remote') +
                '\n[remote]\ndriver = remote_file\n'
                'uri = http://192.0.2.1/offramp.conf\n')
        # Nothing is fetched from the network.
        with mock.patch.object(_uri.URIConfigurationSource, '_fetch_uri',
                               return_value=remote):
            conf = test_config.make_conf(['--config-file', self.path])
            a = agent.Agent(conf, nb=self.nb,
                            backends=fakes.mapping(self.k, self.f))
            before = a.options
            self.assertEqual(300, before.hold_time)
            self.assertEqual([NEW_TENANT], list(map(
                str, before.settings.public_ipv6_prefixes)))
            with self.assertLogs('ovn_evpn_offramp.agent', 'INFO') as logs:
                a.reload()
        self.assertIn('configuration reloaded', logs.output[0])
        self.assertEqual(before, a.options)

    def test_rejected_reload_logs_the_reason_once(self):
        # oslo.log itself adds an exception that is being handled.
        a = self._agent()
        conf = cfg.ConfigOpts()
        log.register_options(conf)
        conf([], default_config_files=[], default_config_dirs=[])
        output = io.StringIO()
        handler = logging.StreamHandler(output)
        handler.setFormatter(formatters.ContextFormatter(config=conf))
        logger = logging.getLogger('ovn_evpn_offramp.agent')
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)

        def garbage():
            with open(self.path, 'w') as f:
                f.write('garbage\n')
        for reason, change in (
                ('reconcile_interval',
                 lambda: self._configure(reconcile_interval=0)),
                ('garbage', garbage),
                (self.path, lambda: os.unlink(self.path)),
                ('everything',
                 lambda: self._configure(automatic_removal='everything'))):
            with self.subTest(reason=reason):
                output.seek(0)
                output.truncate()
                change()
                a.reload()
                text = output.getvalue()
                self.assertEqual(1, text.count('reload rejected'), text)
                self.assertEqual(1, text.count(reason), text)

    def test_reload_checks_the_options_of_the_log(self):
        a = self._agent()
        with open(self.path) as f:
            text = f.read()
        with open(self.path, 'w') as f:
            f.write(text.replace('[DEFAULT]', '[DEFAULT]\ndebug = maybe'))
        with self.assertLogs('ovn_evpn_offramp.agent', 'ERROR') as logs:
            a.reload()
        self.assertIn('debug', logs.output[0])

    def test_reload_checks_the_kinds_to_remove(self):
        a = self._converged(automatic_removal='routes')
        before = a.options
        for kinds in test_reconciler.INVALID_REMOVAL:
            with self.subTest(kinds=kinds):
                self._configure(automatic_removal=', '.join(kinds),
                                removal_hold_time=1)
                with self.assertLogs('ovn_evpn_offramp.agent',
                                     'ERROR') as logs:
                    a.reload()
                self.assertIn('[DEFAULT] automatic_removal', logs.output[0])
                self.assertEqual(before, a.options)
        for kinds in test_reconciler.VALID_REMOVAL:
            with self.subTest(kinds=kinds):
                self._configure(automatic_removal=', '.join(kinds))
                a.reload()
                self.assertEqual(set(kinds), a.options.automatic_removal)
        self.assertEqual([], self._writes())

    def test_reload_changes_what_is_removed_and_when(self):
        a = self._converged(automatic_removal='')
        self.nb.snap = EMPTY
        a.reconcile_once()
        self.t += 31
        self.assertEqual(8, len(a.reconcile_once().manual))

        self._configure(automatic_removal='routes, routes')
        a.reload()
        report = a.reconcile_once()
        self.assertEqual((2, 6), (len(report.refused), len(report.manual)))
        self.assertEqual([], self._writes())

        self._configure(automatic_removal='routes', bulk_removal_hold_time=0)
        a.reload()
        self.assertEqual(['del_route'] * 2,
                         [name for name, _ in self._writes()])

    def test_reload_switches_observe_to_enforce(self):
        a = self._agent(mode='observe')
        a.reconcile_once()
        self.assertEqual([], self._writes())
        self._configure(mode='enforce')
        a.reload()
        self._assert_complete()

    def test_reload_ignores_immutable_options_with_warning(self):
        a = self._converged()
        other = os.path.join(self.dir, 'other.json')
        self._configure(state_file=other)
        with self.assertLogs(level='WARNING') as logs:
            a.reload()
        self.assertEqual(1, len(logs.output), logs.output)
        self.assertIn('state_file', logs.output[0])
        self.assertEqual(self.state_file, a.targets[0].reconciler.state.path)
        self.assertFalse(os.path.exists(other))
        self.assertEqual([], self._writes())

    def test_reload_applies_to_the_last_known_nb_data(self):
        # A prefix protected while the NB is away must not be restored.
        a = self._converged()
        self.nb.synced_value = False
        self._configure(public_ipv6_prefixes='2001:db8:ffff::/48')
        a.reload()
        self.k.wipe()
        a.reconcile_once()
        self.assertEqual(D.addresses, self.k.all_addresses)
        self.assertEqual(set(), self.k.all_routes)


class TestLoop(AgentTestCase):

    def test_stop_writes_nothing(self):
        a = self._agent()
        thread = self._start(a)
        self.assertTrue(wait_for(lambda: len(self._writes()) == 8))
        # Something to do, but nobody may do it any more.
        self.k.all_addresses.clear()
        before = self._writes()
        started = time.monotonic()
        a.stop()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(before, self._writes())
        self.assertEqual((1, 1), (self.nb.started, self.nb.stopped))

    def test_stop_ends_a_run_that_is_under_way(self):
        a = self._agent()
        handlers = {}
        with mock.patch.object(signal, 'signal', handlers.__setitem__):
            main.install_signal_handlers(a)
        real = self.k.add_address

        def add_address(address):
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            return real(address)
        self.k.add_address = add_address
        a.run()
        self.assertEqual(1, len(self._writes()))
        self.assertEqual(self.k.all_addresses,
                         state.State.load(self.state_file).addresses)

    def test_stop_drops_a_requested_reload(self):
        a = self._agent(mode='observe')
        self._configure(mode='enforce')
        a.request_reload()
        a.stop()
        a.run()
        self.assertEqual([], self._writes())

    def test_stop_during_a_reload_prevents_its_reconcile(self):
        a = self._agent(mode='observe')
        self._configure(mode='enforce')
        a.stop()
        a.reload()
        self.assertEqual([], self._writes())

    def test_stop_while_connecting(self):
        self._configure()
        conf = test_config.make_conf(['--config-file', self.path])
        # The real client, with nothing listening on port 1.
        a = agent.Agent(conf, backends=fakes.mapping(self.k, self.f))
        runs = self._record_runs(a)
        thread = self._start(a)
        self.assertTrue(wait_for(lambda: runs))
        a.stop()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertNotIn('nb-client',
                         [t.name for t in threading.enumerate()])

    def _stepping(self):
        """Return an agent after its first full run, and its list of runs."""
        a = self._agent()
        runs = self._record_runs(a)
        a._step()
        self.assertEqual([False], runs)
        runs.clear()
        return a, runs

    def _notify_and_step(self, a):
        a.notify()
        with mock.patch.object(agent, 'DEBOUNCE', 0):
            a._step()

    def test_change_that_leaves_the_snapshot_equal_is_skipped(self):
        a, runs = self._stepping()
        for _ in range(3):
            self._notify_and_step(a)
        self.assertEqual([], runs)
        self.assertIsNone(a.pending.nb_since)
        self.nb.snap = with_subnet(self.nb.snap, NEW_SUBNET)
        self._notify_and_step(a)
        self.assertEqual([False], runs)
        self._notify_and_step(a)
        self.assertEqual([False], runs)

    def test_periodic_run_is_never_skipped(self):
        a, runs = self._stepping()
        self._notify_and_step(a)
        a.targets[0].last_full -= a.options.reconcile_interval
        a._step()
        self.assertEqual([False], runs)
        # Also when there was a change at the same time.
        a.targets[0].last_full -= a.options.reconcile_interval
        self._notify_and_step(a)
        self.assertEqual([False, False], runs)

    def test_change_is_not_skipped_when_the_sync_state_has_changed(self):
        a, runs = self._stepping()
        self.nb.synced_value = False
        self._notify_and_step(a)
        self.assertEqual([False], runs)
        self.nb.synced_value = True
        self._notify_and_step(a)
        self.assertEqual([False] * 2, runs)
        self.nb.synced_value = False
        self.nb.synced_value = True
        self._notify_and_step(a)
        self.assertEqual([False] * 3, runs)

    def test_change_is_not_skipped_after_a_failed_run(self):
        a, runs = self._stepping()
        a.targets[0].last_full -= a.options.reconcile_interval
        with (mock.patch.object(a.targets[0].reconciler, 'run',
                                side_effect=RuntimeError('boom')),
              self.assertLogs('ovn_evpn_offramp.agent', 'ERROR')):
            a._step()
        self._notify_and_step(a)
        self.assertEqual([False], runs)

    def test_notify_is_debounced(self):
        a = self._agent()
        runs = self._record_runs(a)
        with mock.patch.object(agent, 'DEBOUNCE', 0.05):
            self._start(a)
            self.assertTrue(wait_for(lambda: runs))
            runs.clear()
            self.nb.snap = with_subnet(self.nb.snap, NEW_SUBNET)
            for _ in range(20):
                a.notify()
                time.sleep(0.0005)
            self.assertEqual([], runs)
            time.sleep(0.3)
            self.assertEqual([False], runs)

    def test_continuous_changes_do_not_starve_the_loop(self):
        a = self._agent()
        runs = self._record_runs(a)
        with mock.patch.object(agent, 'DEBOUNCE', 0.05):
            self._start(a)
            self.assertTrue(wait_for(lambda: runs))
            runs.clear()

            def notified():
                self.nb.snap = with_subnet(nb_fixture.real_shape(),
                                           '2001:db8:5:%x::/64' % len(runs))
                a.notify()
                return len(runs) >= 3
            self.assertTrue(wait_for(notified))

    def test_periodic_full_and_announcements_reconcile(self):
        a = self._agent()
        a.options = dataclasses.replace(
            a.options, reconcile_interval=0.1,
            announcement_reconcile_interval=0.03)
        runs = self._record_runs(a)
        self._start(a)
        self.assertTrue(wait_for(lambda: runs.count(False) >= 3 and
                                 runs.count(True) >= 3))
        self.assertFalse(runs[0])

    def test_unexpected_exception_does_not_kill_loop(self):
        a = self._agent()
        a.options = dataclasses.replace(a.options, reconcile_interval=0.05)
        target = a.targets[0]
        before = target.reconciler, target.reconciler.state
        real = self.k.addresses
        self.k.addresses = mock.Mock(
            side_effect=[RuntimeError('boom'), *[real(DEVICE)] * 1000])
        with self.assertLogs('ovn_evpn_offramp.agent', 'ERROR') as logs:
            self._start(a)
            self.assertTrue(wait_for(lambda: len(self._writes()) >= 8))
        self.assertIn('Traceback', logs.output[0])
        self.assertIn('boom', logs.output[0])
        self.assertEqual(before, (target.reconciler, target.reconciler.state))

    def test_sighup_sets_flag_and_loop_reloads(self):
        a = self._agent(mode='observe')
        with mock.patch.object(signal, 'signal') as install:
            main.install_signal_handlers(a)
        handlers = {call.args[0]: call.args[1]
                    for call in install.call_args_list}
        self.assertEqual({signal.SIGHUP, signal.SIGTERM, signal.SIGINT},
                         set(handlers))
        threads = []
        real = a.reload

        def reload():
            threads.append(threading.current_thread())
            real()
        a.reload = reload

        self._configure(mode='enforce')
        handlers[signal.SIGHUP](signal.SIGHUP, None)
        self.assertEqual([], threads)
        thread = self._start(a)
        self.assertTrue(wait_for(lambda: len(self._writes()) == 8))
        # Also when the loop is already waiting.
        handlers[signal.SIGHUP](signal.SIGHUP, None)
        self.assertTrue(wait_for(lambda: len(threads) == 2))
        self.assertEqual({thread}, set(threads))
        handlers[signal.SIGTERM](signal.SIGTERM, None)
        thread.join(2)
        self.assertFalse(thread.is_alive())


class FakeTime:
    """A clock that makes calls at set times while somebody spends time."""

    def __init__(self):
        self.now = 1000.0
        self._calls = []

    def __call__(self):
        return self.now

    def at(self, when, call):
        self._calls.append((when, call))
        self._calls.sort(key=lambda item: item[0])

    def _make_calls(self):
        while self._calls and self._calls[0][0] <= self.now:
            self._calls.pop(0)[1]()

    def spend(self, seconds):
        """Let time pass, with the calls that are due in it."""
        end = self.now + seconds
        while self._calls and self._calls[0][0] <= end:
            self.now = self._calls[0][0]
            self._make_calls()
        self.now = end

    def wait(self, timeout):
        """Stand in for Pending.wait(): the next call ends it."""
        assert 0 < timeout <= agent.MAX_WAIT, timeout
        end = self.now + timeout
        if self._calls and self._calls[0][0] <= end:
            self.now = self._calls[0][0]
            self._make_calls()
        else:
            self.now = end


class TestLoopOrder(AgentTestCase):
    """The loop in fake time."""

    ROUTES = frozenset({'routes'})

    def setUp(self):
        super().setUp()
        self.time = self.loop_clock = FakeTime()
        # Of each run: when it started and its kinds, None for a full run.
        self.runs = []
        self.reports = []
        self.run_time = 0
        self.a = self._agent()
        self.target = self.a.targets[0]
        self.a.pending.wait = self.time.wait
        self.real_run = self.target.reconciler.run
        self.target.reconciler.run = self._run
        self.a._step()
        self.assertEqual([None], self._kinds())
        self.start = self.time.now
        self.runs.clear()

    def _run(self, *args, **kwargs):
        self.runs.append((self.time.now, kwargs['kinds']))
        self.time.spend(self.run_time)
        report = self.real_run(*args, **kwargs)
        self.reports.append(report)
        return report

    def _kinds(self):
        return [kinds for _, kinds in self.runs]

    def _times(self, kinds):
        """When runs for these kinds started, since the start."""
        return [when - self.start for when, run in self.runs if run == kinds]

    def _loop(self, seconds):
        """Run the loop until so many seconds after the start."""
        while self.time.now < self.start + seconds:
            self.a._step()

    def _routes_changed(self):
        self.a.target_changed('default', self.ROUTES)

    def _every_second(self, seconds, call, offset=0.0):
        for i in range(seconds):
            self.time.at(self.start + offset + i, call)

    def test_first_thing_due_goes_first(self):
        steps = []
        self.a.reload = lambda: steps.append('reload')
        self.a._check_nb = lambda: (steps.append('nb'),
                                    self.a.pending.take_nb())
        self.a._try_reconcile = lambda target, kinds=None: steps.append(kinds)
        self.a.request_reload()
        self.a.notify()
        self._routes_changed()
        self.time.now += agent.DEBOUNCE
        self.target.last_full -= 60
        self.target.last_announcements -= 15
        self.a._step()
        self.a._step()
        # What the full run would do, but for the other things due.
        self.target.last_full += 60
        for _ in range(3):
            self.a._step()
        self.target.last_announcements = self.time.now
        before = self.time.now
        self.a._step()
        self.assertEqual(['reload', None, 'nb', self.ROUTES, ANNOUNCEMENTS],
                         steps)
        self.assertEqual(before + agent.MAX_WAIT, self.time.now)

    def test_idle_wakeups_do_nothing(self):
        self._loop(14.5)
        self.assertEqual([], self.runs)
        self._loop(61)
        self.assertEqual([15, 30, 45], self._times(ANNOUNCEMENTS))
        self.assertEqual([60], self._times(None))

    def test_events_every_second_do_not_delay_the_announcements(self):
        self._every_second(60, self._routes_changed)
        self._loop(59.5)
        self.assertEqual([15, 30, 45], self._times(ANNOUNCEMENTS))
        partial = self._times(self.ROUTES)
        self.assertGreater(len(partial), 25)
        for first, second in zip(partial, partial[1:]):
            self.assertGreaterEqual(second - first, agent.DEBOUNCE)
        # Nor the full run, which is the next one with the announcements.
        self._loop(60.5)
        self.assertEqual([60], self._times(None))

    def test_slow_runs_for_events_do_not_delay_the_others(self):
        # Another run for events is always due as soon as one has finished.
        for source in ('kinds', 'nb', 'both'):
            with self.subTest(source=source):
                self.setUp()
                self.run_time = 2.5
                if source != 'nb':
                    self._every_second(200, self._routes_changed, 0.1)
                if source != 'kinds':
                    self._every_second(200, self.a.notify, 0.2)
                    compare = self.a._is_reconciled

                    def slow(target):
                        self.time.spend(self.run_time)
                        return compare(target)
                    self.a._is_reconciled = slow
                self._loop(200)
                # One thing of each kind may be in progress or go first.
                late = self.run_time * (2 if source == 'both' else 1)
                last_full = last_guards = self.start
                full = 0
                for when, kinds in self.runs:
                    if kinds is None:
                        self.assertLessEqual(when - last_full, 60 + late)
                        last_full = when + self.run_time
                        full += 1
                    if kinds != self.ROUTES:
                        self.assertLessEqual(when - last_guards, 15 + late)
                        last_guards = when + self.run_time
                self.assertGreaterEqual(full, 3)
                self.assertLess(self.start + 200 - last_guards, 15 + late)

    def test_event_during_a_run_causes_another_run(self):
        for kinds, event in ((None, self._routes_changed),
                             (self.ROUTES, self._routes_changed)):
            with self.subTest(kinds=kinds):
                self.setUp()
                real, events = self.k.routes, [event]

                def routes(device):
                    if events:
                        events.pop()()
                    return real(device)
                self.k.routes = routes
                self.a._try_reconcile(self.target, kinds)
                self.assertEqual([], events)
                self._loop(5)
                self.assertEqual([kinds, self.ROUTES], self._kinds())

    def test_nb_change_during_a_run_causes_another_run(self):
        real, changes = self.k.routes, [NEW_SUBNET]

        def routes(device):
            if changes:
                self.nb.snap = with_subnet(self.nb.snap, changes.pop())
                self.a.notify()
            return real(device)
        self.k.routes = routes
        # A run for a change, in which there is another one.
        self.nb.snap = with_subnet(self.nb.snap, '2001:db8:5:2::/64')
        self.a.notify()
        self._loop(5)
        self.assertEqual([1, 2], self._times(None))
        self.assertEqual(2, len(self.runs))

    def test_new_connection_with_the_same_data_causes_a_full_run(self):
        self.nb.synced_value = False
        self.a._try_reconcile(self.target, ANNOUNCEMENTS)
        self.assertFalse(self.reports[-1].nb_synced)
        self.nb.synced_value = True
        self.runs.clear()
        self.a.notify()
        self._loop(3)
        self.assertEqual([None], self._kinds())
        self.assertTrue(self.reports[-1].nb_synced)
        self._loop(17)
        self.assertEqual([None, ANNOUNCEMENTS], self._kinds())
        self.assertTrue(self.reports[-1].nb_synced)

    def test_same_data_and_connection_cause_no_run(self):
        self.a.notify()
        self._routes_changed()
        self._loop(1.5)
        # The kinds have not been taken without a run.
        self.assertEqual([self.ROUTES], self._kinds())
        self.assertIsNone(self.a.pending.nb_since)

    def test_error_while_comparing_the_nb_data_causes_a_full_run(self):
        real = self.nb.snapshot
        for error, level in ((KeyError('x'), 'WARNING'),
                             (RuntimeError('lost'), 'DEBUG')):
            with self.subTest(error=error):
                self.setUp()
                self.nb.snapshot = mock.Mock(side_effect=[error, real()])
                self.a.notify()
                with self.assertLogs('ovn_evpn_offramp.agent',
                                     'DEBUG') as logs:
                    self._loop(3)
                self.assertEqual([1], self._times(None))
                self.assertEqual(
                    [level], [record.levelname for record in logs.records])

    def test_debounce_counts_from_the_first_event(self):
        for i in range(20):
            self.time.at(self.start + i * 0.5, self._routes_changed)
        self._loop(1.2)
        self.assertEqual([1], self._times(self.ROUTES))

        self.setUp()
        self.nb.snap = with_subnet(self.nb.snap, NEW_SUBNET)
        for i in range(20):
            self.time.at(self.start + i * 0.5, self.a.notify)
        self._loop(1.2)
        self.assertEqual([1], self._times(None))

    def test_run_takes_the_pending_kinds_it_looks_at(self):
        everything = {'addresses', 'routes', 'announcements'}
        for kinds, left in ((None, None),
                            (self.ROUTES, {'addresses', 'announcements'}),
                            (ANNOUNCEMENTS, {'addresses', 'routes'})):
            with self.subTest(kinds=kinds):
                self.a.target_changed('default', everything)
                self.a._try_reconcile(self.target, kinds)
                pending = self.a.pending.kinds_since('default')
                self.assertEqual(left, pending and pending[0])

    def test_timers_follow_what_a_run_looked_at(self):
        for kinds, full, announcements in (
                (self.ROUTES, False, False),
                (ANNOUNCEMENTS, False, True),
                (frozenset({'routes', 'announcements'}), False, True),
                (None, True, True)):
            with self.subTest(kinds=kinds):
                self.time.now += 1
                self.a._try_reconcile(self.target, kinds)
                self.assertEqual(
                    (full, announcements),
                    (self.target.last_full == self.time.now,
                     self.target.last_announcements == self.time.now))

    def test_periodic_full_run_leaves_the_nb_change_pending(self):
        self.a.notify()
        self.a._try_reconcile(self.target)
        self.assertEqual(self.start, self.a.pending.nb_since)

    def test_reload_causes_a_full_run_only_if_it_succeeds(self):
        options = self.a.options
        self._configure(reconcile_interval=0)
        self.a.request_reload()
        with self.assertLogs('ovn_evpn_offramp.agent', 'ERROR'):
            self.a._step()
        self._loop(5)
        self.assertEqual([], self.runs)
        self.assertEqual(options, self.a.options)

        self._configure(reconcile_interval=7)
        self.a.request_reload()
        before = self.time.now
        self.a._step()
        self.assertEqual([(before, None)], self.runs)
        self.assertEqual(7, self.a.options.reconcile_interval)

    def test_reload_requested_during_a_reload_is_not_lost(self):
        real, requests = self.a.conf.mutate_config_files, [1]

        def mutate():
            if requests:
                requests.pop()
                self.a.request_reload()
            return real()
        with mock.patch.object(self.a.conf, 'mutate_config_files', mutate):
            self.a.request_reload()
            self._loop(3)
        self.assertEqual([None, None], self._kinds())

    def test_failed_runs_are_logged_and_wait_for_the_next_interval(self):
        def fail(*args, **kwargs):
            self.runs.append((self.time.now, kwargs['kinds']))
            raise RuntimeError('boom')
        self.target.reconciler.run = fail
        self._routes_changed()
        with self.assertLogs('ovn_evpn_offramp.agent', 'ERROR') as logs:
            self._loop(76)
        self.assertEqual([1], self._times(self.ROUTES))
        # The failed full run has not looked at the announcements.
        self.assertEqual([15, 30, 45, 60, 75], self._times(ANNOUNCEMENTS))
        self.assertEqual([60], self._times(None))
        self.assertEqual(7, len(logs.output))
        self.assertIn('boom', logs.output[0])

    def test_failing_full_runs_do_not_starve_the_announcements(self):
        self.a.options = dataclasses.replace(self.a.options,
                                             reconcile_interval=10)

        def run(*args, **kwargs):
            if kwargs['kinds'] is None:
                raise RuntimeError('boom')
            return self._run(*args, **kwargs)
        self.target.reconciler.run = run
        with self.assertLogs('ovn_evpn_offramp.agent', 'ERROR'):
            self._loop(61)
        self.assertEqual([15, 30, 45, 60], self._times(ANNOUNCEMENTS))

    def test_unknown_names_in_a_notification_are_dropped(self):
        for target, kinds, pending in (
                ('other', {'routes'}, None),
                ('default', {'routes', 'neighbours', 'links'}, self.ROUTES),
                ('default', {'neighbours'}, None)):
            with self.subTest(target=target, kinds=kinds):
                with self.assertLogs('ovn_evpn_offramp.agent',
                                     'WARNING') as logs:
                    self.a.target_changed(target, kinds)
                self.assertEqual(1, len(logs.output), logs.output)
                self.assertEqual(('default',) if pending else (),
                                 self.a.pending.targets())
                self.assertEqual(pending or frozenset(),
                                 self.a.pending.take_kinds('default'))


class TestWatch(AgentTestCase):

    def setUp(self):
        super().setUp()
        self.calls = []
        self.nb.start = lambda: self.calls.append('start')
        self.nb.stop = lambda: self.calls.append('stop')
        # Both are watched, to see what is done for each backend.
        self.f.capabilities = base.Capabilities(notifies=True)
        for backend in (self.k, self.f):
            self._record(backend, 'watch')
            self._record(backend, 'close')

    def _record(self, backend, method):
        real = getattr(backend, method)

        def call(*args):
            self.calls.append((method, backend.name))
            return real(*args)
        setattr(backend, method, call)

    def _watched(self, **options):
        """Run an agent and return it with the recorded watch arguments."""
        a = self._agent(**options)
        self._start(a)
        self.assertTrue(wait_for(lambda: len(self._writes()) == 8))
        (notify, devices), = self.k.watches
        return a, notify, devices

    def test_each_backend_is_watched_and_closed_once(self):
        a = self._agent()
        a.stop()
        a.run()
        self.assertEqual(
            ['start', ('watch', 'kernel'), ('watch', 'frr'),
             'stop', ('close', 'kernel'), ('close', 'frr')], self.calls)
        self.assertEqual([], self._writes())

    def test_backend_that_does_not_notify_is_not_watched(self):
        self.f.capabilities = base.Capabilities()
        a = self._agent()
        a.stop()
        a.run()
        self.assertEqual(
            ['start', ('watch', 'kernel'),
             'stop', ('close', 'kernel'), ('close', 'frr')], self.calls)

    def test_backends_are_closed_whatever_fails(self):
        self.nb.stop = mock.Mock(side_effect=RuntimeError('stop'))
        self.k.close = mock.Mock(side_effect=RuntimeError('close'))
        a = self._agent()
        a.stop()
        with self.assertLogs('ovn_evpn_offramp.agent', 'ERROR') as logs:
            self.assertRaisesRegex(RuntimeError, 'stop', a.run)
        self.assertEqual(1, len(logs.output))
        self.k.close.assert_called_once_with()
        self.assertIn(('close', 'frr'), self.calls)

    def test_agent_runs_without_a_watch_that_fails(self):
        self.k.watch = mock.Mock(side_effect=RuntimeError('no watch'))
        a = self._agent()
        with self.assertLogs('ovn_evpn_offramp.agent', 'ERROR') as logs:
            thread = self._start(a)
            self.assertTrue(wait_for(lambda: len(self._writes()) == 8))
        self.assertIn('no watch', logs.output[0])
        self.assertIn(('watch', 'frr'), self.calls)
        a.stop()
        thread.join(5)
        self.assertIn(('close', 'kernel'), self.calls)

    def test_notification_causes_a_run_for_its_kinds(self):
        a = self._agent()
        kinds = []
        real = a.targets[0].reconciler.run

        def run(*args, **kwargs):
            report = real(*args, **kwargs)
            kinds.append(kwargs['kinds'])
            return report
        a.targets[0].reconciler.run = run
        with mock.patch.object(agent, 'DEBOUNCE', 0.01):
            self._start(a)
            self.assertTrue(wait_for(lambda: kinds))
            self.k.watches[0][0](frozenset({'routes'}))
            self.assertTrue(wait_for(lambda: len(kinds) > 1))
        self.assertEqual([None, frozenset({'routes'})], kinds)

    def test_watched_devices_follow_a_reload(self):
        a, _, devices = self._watched()
        self.assertEqual({DEVICE}, devices())
        self._configure(static_gateway_addresses='192.0.2.1/24:br-static')
        a.request_reload()
        self.assertTrue(wait_for(
            lambda: devices() == {DEVICE, 'br-static'}))

    def test_notification_repairs_but_does_not_delete(self):
        a = self._agent()
        runs = self._record_runs(a)
        with mock.patch.object(agent, 'DEBOUNCE', 0.01):
            self._start(a)
            self.assertTrue(wait_for(lambda: runs == [False]))
            # One route is not wanted any more, and then due to be deleted.
            self.nb.snap = dataclasses.replace(self.nb.snap, routers=tuple(
                r for r in self.nb.snap.routers if r.name != 'r2'))
            a.notify()
            self.assertTrue(wait_for(lambda: runs == [False, False]))
            self.t += 31
            self._clear_writes()
            lost = min(self.k.all_addresses, key=repr)
            self.k.all_addresses.discard(lost)
            self.k.watches[0][0](frozenset({'addresses', 'routes'}))
            self.assertTrue(wait_for(lambda: runs == [False, False, True]))
            self.assertEqual([('add_address', lost)], self._writes())
            a.request_reload()
            self.assertTrue(wait_for(lambda: len(runs) == 4))
        self.assertEqual(['add_address', 'del_route'],
                         [name for name, _ in self._writes()])


class TestOptions(AgentTestCase):

    def test_devices(self):
        a = self._agent(static_gateway_addresses='192.0.2.1/24:br-static')
        self.assertEqual({DEVICE, 'br-static'},
                         agent.configured_devices(a.targets[0].settings))
        self.assertIn(ipaddress.ip_network('10.0.0.0/8'),
                      a.options.settings.protected_prefixes)
