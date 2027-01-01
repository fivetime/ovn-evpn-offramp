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

import ipaddress
import os
import tempfile
import unittest
from unittest import mock

from oslo_config import cfg

from ovn_evpn_offramp import backends
from ovn_evpn_offramp.backends import base
from ovn_evpn_offramp.backends import frr
from ovn_evpn_offramp.backends import kernel
from ovn_evpn_offramp import config
from ovn_evpn_offramp import model


def make_conf(argv):
    conf = cfg.ConfigOpts()
    config.register_opts(conf)
    # Never pick up a configuration file installed on the test machine.
    conf(args=argv, default_config_files=[], default_config_dirs=[])
    return conf


def make_conf_from_text(text):
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'test.conf')
        with open(path, 'w') as f:
            f.write(text)
        return make_conf(['--config-file', path])


class TestConfig(unittest.TestCase):

    def test_defaults(self):
        conf = make_conf([])
        self.assertEqual('observe', conf.mode)
        self.assertEqual(60, conf.reconcile_interval)
        self.assertEqual(15, conf.announcement_reconcile_interval)
        self.assertEqual(30, conf.removal_hold_time)
        self.assertEqual(600, conf.bulk_removal_hold_time)
        self.assertEqual(['addresses', 'routes', 'announcements'],
                         conf.automatic_removal)
        self.assertIsNone(conf.frr.bgp_as)
        self.assertEqual('/var/lib/ovn-evpn-offramp/state.json',
                         conf.state_file)
        for name in ('ovn_nb_private_key', 'ovn_nb_certificate',
                     'ovn_nb_ca_cert'):
            self.assertIsNone(conf.ovn[name])

    def test_load_settings(self):
        conf = make_conf_from_text("""
[offramp]
external_network_devices = neutron-ext:br-ext
public_ipv6_prefixes = 2001:db8:ef28:2a00:2:2::/96
static_gateway_addresses = 203.0.113.1/24:br-ext
protected_prefixes = 10.0.0.0/8, fc00::/7
""")
        s = config.load_settings(conf)
        self.assertEqual({'neutron-ext': 'br-ext'},
                         s.external_network_devices)
        self.assertEqual(
            (ipaddress.ip_network('2001:db8:ef28:2a00:2:2::/96'),),
            s.public_ipv6_prefixes)
        self.assertEqual((), s.allowed_pool_prefixes)
        self.assertEqual((model.Address('br-ext', '203.0.113.1/24'),),
                         s.static_gateway_addresses)
        self.assertEqual(2, len(s.protected_prefixes))
        self.assertEqual((), s.aggregate_announcements)

        # IPv6 static gateway addresses are stored in canonical form.
        s = config.load_settings(make_conf_from_text(
            '[offramp]\n'
            'static_gateway_addresses = 2001:DB8:0:0:2:1:0:1/96:br-ext\n'))
        self.assertEqual(
            (model.Address('br-ext', '2001:db8::2:1:0:1/96'),),
            s.static_gateway_addresses)

    def test_load_settings_rejects_bad_entries(self):
        for option, entry in (
                ('external_network_devices', 'nodevice'),
                ('external_network_devices', ':br-ext'),
                ('external_network_devices', 'neutron-a:'),
                ('public_ipv6_prefixes', '2001:db8::/200'),
                ('allowed_pool_prefixes', '203.0.113.1/24'),  # host bits set
                ('protected_prefixes', 'garbage'),
                ('aggregate_announcements', 'garbage'),
                ('aggregate_announcements', '203.0.113.1/24'),
                # no aggregates of pools
                ('aggregate_announcements', '0.0.0.0/0'),
                ('aggregate_announcements', '::/0'),
                # device missing
                ('static_gateway_addresses', '203.0.113.1/24'),
                ('static_gateway_addresses', '2001:db8::1/96'),
                # prefix missing
                ('static_gateway_addresses', '203.0.113.1:br-ext'),
                # network and broadcast addresses, not hosts
                ('static_gateway_addresses', '203.0.113.0/24:br-ext'),
                ('static_gateway_addresses', '203.0.113.255/24:br-ext')):
            with self.subTest(option=option, entry=entry):
                conf = make_conf_from_text(
                    '[offramp]\n%s = %s\n' % (option, entry))
                with self.assertRaises(ValueError) as ctx:
                    config.load_settings(conf)
                self.assertIn(option, str(ctx.exception))
                self.assertIn(entry, str(ctx.exception))

        # Tenant routes are for global unicast IPv6 only: unique local,
        # link-local and multicast ranges are never routed by the gateway.
        for entry in ('fd00:1::/48', 'fc00::/7', 'fe80::/10', 'ff00::/8',
                      '::/0', '192.0.2.0/24'):
            with self.subTest(entry=entry):
                conf = make_conf_from_text(
                    '[offramp]\nexternal_network_devices = net:br-a\n'
                    'public_ipv6_prefixes = 2001:db8:2::/48, %s\n' % entry)
                with self.assertRaises(ValueError) as ctx:
                    config.load_settings(conf)
                self.assertIn('public_ipv6_prefixes', str(ctx.exception))
                self.assertIn(entry, str(ctx.exception))
                self.assertIn('global unicast', str(ctx.exception))

        # One network cannot be attached to two devices.
        conf = make_conf_from_text(
            '[offramp]\nexternal_network_devices = net:br-a, net:br-b\n')
        self.assertRaisesRegex(ValueError, 'net:br-b',
                               config.load_settings, conf)

    def test_aggregate_announcements(self):
        self.assertEqual([], make_conf([]).offramp.aggregate_announcements)
        conf = make_conf_from_text(
            '[offramp]\nexternal_network_devices = net:br-a\n'
            'aggregate_announcements = 198.51.100.0/24, 2001:DB8:1:0::/48,'
            '198.51.100.0/24,, 2001:db8:1::/48, 192.0.2.0/25\n')
        self.assertEqual(
            ('198.51.100.0/24', '2001:db8:1::/48', '192.0.2.0/25'),
            tuple(map(str,
                      config.load_settings(conf).aggregate_announcements)))

    def test_mode_choices(self):
        conf = make_conf_from_text('[DEFAULT]\nmode = delete-everything')
        with self.assertRaises(cfg.ConfigFileValueError):
            conf.mode

    def test_bulk_removal_hold_time(self):
        for value in (0, 7200):
            conf = make_conf_from_text(
                '[DEFAULT]\nbulk_removal_hold_time = %d\n' % value)
            self.assertEqual(value, conf.bulk_removal_hold_time)
        for value in ('-1', 'never'):
            conf = make_conf_from_text(
                '[DEFAULT]\nbulk_removal_hold_time = %s\n' % value)
            with self.assertRaisesRegex(cfg.ConfigFileValueError,
                                        'bulk_removal_hold_time'):
                conf.bulk_removal_hold_time

    def test_automatic_removal(self):
        for value, expected in (
                ('', []), ('routes', ['routes']),
                ('announcements , routes', ['announcements', 'routes'])):
            with self.subTest(value=value):
                conf = make_conf_from_text(
                    '[DEFAULT]\nautomatic_removal = %s\n' % value)
                self.assertEqual(expected, conf.automatic_removal)
        for value in ('route', 'routes, all', 'Routes'):
            with self.subTest(value=value):
                conf = make_conf_from_text(
                    '[DEFAULT]\nautomatic_removal = %s\n' % value)
                with self.assertRaisesRegex(cfg.ConfigFileValueError,
                                            'automatic_removal'):
                    conf.automatic_removal

    def test_load_settings_needs_something_to_manage(self):
        conf = make_conf_from_text(
            '[offramp]\npublic_ipv6_prefixes = 2001:db8::/48\n')
        self.assertRaisesRegex(
            ValueError,
            'external_network_devices and static_gateway_addresses',
            config.load_settings, conf)

    def test_mutable_options(self):
        # Everything else needs a restart.
        self.assertEqual(
            {'mode', 'reconcile_interval', 'announcement_reconcile_interval',
             'removal_hold_time', 'bulk_removal_hold_time',
             'automatic_removal'},
            {opt.name for opt in config.default_opts if opt.mutable})
        self.assertEqual([], [opt.name for opt in config.ovn_opts
                              if opt.mutable])
        self.assertEqual(
            {'external_network_devices', 'public_ipv6_prefixes',
             'allowed_pool_prefixes', 'static_gateway_addresses',
             'protected_prefixes', 'aggregate_announcements'},
            {opt.name for opt in config.offramp_opts if opt.mutable})

    def test_default_backends(self):
        self.assertEqual({'addresses': kernel.Kernel, 'routes': kernel.Kernel,
                          'announcements': frr.Frr},
                         config.selected_backends(make_conf([])))

    def test_selected_backends_takes_a_registered_one(self):
        class Other(base.Backend):
            name = 'other'
            kinds = frozenset({'announcements'})

        conf = make_conf_from_text('[offramp]\nannouncement_backend = other\n')
        with mock.patch.dict(backends._REGISTRY, {'other': Other}):
            self.assertIs(Other,
                          config.selected_backends(conf)['announcements'])

    def test_selected_backends_need_to_list_per_device(self):
        class Unscoped(base.Backend):
            name = 'unscoped'
            kinds = frozenset(base.KINDS)

        with mock.patch.dict(backends._REGISTRY, {'unscoped': Unscoped}):
            for option, kind in (('address_backend', 'addresses'),
                                 ('route_backend', 'routes')):
                with self.subTest(option=option):
                    conf = make_conf_from_text(
                        '[offramp]\n%s = unscoped\n' % option)
                    self.assertRaisesRegex(
                        ValueError,
                        r'^\[offramp\] %s: the unscoped backend does not list '
                        '%s per device$' % (option, kind),
                        config.selected_backends, conf)
            # There are no devices for announcements.
            conf = make_conf_from_text(
                '[offramp]\nannouncement_backend = unscoped\n')
            self.assertIs(Unscoped,
                          config.selected_backends(conf)['announcements'])

    def test_selected_backends_must_not_list_announcements_per_device(self):
        class Scoped(base.Backend):
            name = 'scoped'
            kinds = frozenset(base.KINDS)
            capabilities = base.Capabilities(scoped=kinds)

        conf = make_conf_from_text(
            '[offramp]\nannouncement_backend = scoped\n')
        with mock.patch.dict(backends._REGISTRY, {'scoped': Scoped}):
            self.assertRaisesRegex(
                ValueError, r'^\[offramp\] announcement_backend: the scoped '
                'backend lists announcements per device$',
                config.selected_backends, conf)

    def test_selected_backends_rejects(self):
        for option, name, reason in (
                ('address_backend', 'nosuch', 'unknown backend "nosuch"'),
                ('route_backend', 'frr', 'the frr backend has no routes'),
                ('announcement_backend', 'kernel',
                 'the kernel backend has no announcements')):
            with self.subTest(option=option, name=name):
                conf = make_conf_from_text(
                    '[offramp]\n%s = %s\n' % (option, name))
                self.assertRaisesRegex(
                    ValueError, r'^\[offramp\] %s: %s$' % (option, reason),
                    config.selected_backends, conf)

    def test_frr_options(self):
        self.assertEqual([('bgp_as', False)],
                         [(opt.name, opt.mutable) for opt in config.frr_opts])
        conf = make_conf_from_text('[frr]\nbgp_as = 4200000000\n')
        self.assertEqual(4200000000, conf.frr.bgp_as)
        conf = make_conf_from_text('[frr]\nbgp_as = 0\n')
        with self.assertRaises(cfg.ConfigFileValueError):
            conf.frr.bgp_as

    def test_ovn_option_names(self):
        conf = make_conf([])
        self.assertEqual({'ovn_nb_connection', 'ovn_nb_private_key',
                          'ovn_nb_certificate', 'ovn_nb_ca_cert'},
                         set(conf.ovn))
