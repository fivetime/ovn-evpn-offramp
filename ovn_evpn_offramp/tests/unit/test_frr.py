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

import subprocess
import unittest
from unittest import mock

from ovn_evpn_offramp.backends import frr

AS = 4200000001

SAMPLE = """\
router bgp 4200000001
 bgp router-id 100.64.0.14
 neighbor LEAF peer-group
 !
 address-family ipv4 unicast
  network 100.64.0.0/15
  network 203.0.113.0/24 route-map RM-X
  neighbor LEAF activate
 exit-address-family
 !
 address-family ipv6 unicast
  network 2001:db8:ef28:2a00:2::/80
 exit-address-family
 !
 address-family l2vpn evpn
  advertise-all-vni
 exit-address-family
exit
!
router bgp 4200000001 vrf red
 address-family ipv4 unicast
  network 192.0.2.0/24
 exit-address-family
exit
!
router bgp 65000
 address-family ipv4 unicast
  network 198.51.100.0/24
 exit-address-family
exit
"""


def section(router_line, prefix='192.0.2.0/24'):
    return ('%s\n address-family ipv4 unicast\n  network %s\n'
            ' exit-address-family\nexit\n' % (router_line, prefix))


class ParseNetworksTestCase(unittest.TestCase):

    def test_parse_networks(self):
        self.assertEqual(
            {'100.64.0.0/15', '203.0.113.0/24', '2001:db8:ef28:2a00:2::/80'},
            frr.parse_networks(SAMPLE, AS))

    def test_parse_ignores_other_as_and_vrf(self):
        networks = frr.parse_networks(SAMPLE, AS)
        self.assertNotIn('192.0.2.0/24', networks)
        self.assertNotIn('198.51.100.0/24', networks)
        for line in ('router bgp 4200000001 view x',
                     'router bgp 4200000001 vrf red as-notation dot'):
            self.assertEqual(set(), frr.parse_networks(section(line), AS))

    def test_parse_empty_config(self):
        self.assertEqual(set(), frr.parse_networks('', AS))

    def test_parse_skips_unparsable_network_and_normalises(self):
        config = ('router bgp %d\n'
                  '    address-family ipv6 unicast\n'
                  '        network\n'
                  '        network bogus/99\n'
                  '        network fe80::%%eth0/64\n'
                  '        network 2001:DB8:0:0::1/64\n'
                  '    exit-address-family\n'
                  'exit\n' % AS)
        self.assertEqual({'2001:db8::/64'}, frr.parse_networks(config, AS))

    def test_parse_only_unicast_address_families(self):
        config = ('router bgp %d\n'
                  ' network 192.0.2.0/24\n'
                  ' address-family ipv4 vpn\n'
                  '  network 198.51.100.0/24\n'
                  ' exit-address-family\n'
                  'exit\n' % AS)
        self.assertEqual(set(), frr.parse_networks(config, AS))

    def test_parse_empty_line_does_not_end_the_block(self):
        config = ('router bgp %d\n'
                  ' address-family ipv4 unicast\n'
                  '  network 192.0.2.0/24\n'
                  '\n'
                  '  network 198.51.100.0/24\n'
                  ' exit-address-family\n'
                  'exit\n' % AS)
        self.assertEqual({'192.0.2.0/24', '198.51.100.0/24'},
                         frr.parse_networks(config, AS))

    def test_parse_ignores_network_after_exit_address_family(self):
        config = ('router bgp %d\n'
                  ' address-family ipv4 unicast\n'
                  '  network 192.0.2.0/24\n'
                  ' exit-address-family\n'
                  ' network 198.51.100.0/24\n'
                  'exit\n' % AS)
        self.assertEqual({'192.0.2.0/24'}, frr.parse_networks(config, AS))

    def test_parse_asdot(self):
        asdot = '%d.%d' % (AS >> 16, AS & 0xffff)
        for line in ('router bgp %s' % asdot,
                     'router bgp %s as-notation dot' % asdot,
                     'router bgp %s as-notation dot+' % asdot,
                     'router bgp %d as-notation plain' % AS):
            self.assertEqual({'192.0.2.0/24'},
                             frr.parse_networks(section(line), AS), line)


class FrrTestCase(unittest.TestCase):

    def setUp(self):
        super().setUp()
        self.calls = []
        self.output = ''
        self.frr = frr.Frr(AS, run=self._run)

    def _run(self, argv):
        self.calls.append(argv)
        return self.output

    def test_networks_reads_running_config(self):
        self.output = SAMPLE
        self.assertIn('100.64.0.0/15', self.frr.networks())
        self.assertEqual([['vtysh', '-c', 'show running-config']], self.calls)

    def test_networks_of_an_instance_without_networks(self):
        self.output = 'router bgp %d\n bgp router-id 192.0.2.1\nexit\n' % AS
        self.assertEqual(set(), self.frr.networks())

    def test_networks_without_instance_raises(self):
        for output in ('',
                       'Building configuration...\n!\nend\n',
                       '% Can\'t connect to bgpd\n',
                       section('router bgp 65000'),
                       section('router bgp %d vrf red' % AS)):
            self.output = output
            with self.assertRaises(frr.FrrError, msg=output):
                self.frr.networks()

    def test_failure_text_has_only_stderr_and_error_lines(self):
        stdout = ('router bgp %d\n'
                  ' neighbor LEAF password s3cret\n'
                  '%% bgpd failed\n'
                  ' neighbor 192.0.2.1 password hunter2\n' % AS)
        failure = subprocess.CalledProcessError(
            1, ['vtysh'], output=stdout, stderr='connection lost\n')
        f = frr.Frr(AS, run=mock.Mock(side_effect=failure))
        with self.assertRaises(frr.FrrError) as error:
            f.networks()
        text = str(error.exception)
        self.assertIn('connection lost', text)
        self.assertIn('% bgpd failed', text)
        for secret in ('password', 's3cret', 'hunter2'):
            self.assertNotIn(secret, text)

    def test_failed_change_shows_all_that_vtysh_said(self):
        failure = subprocess.CalledProcessError(
            1, ['vtysh'], stderr='\nconnection lost\n',
            output='BGP instance name and AS number mismatch\n'
                   'BGP instance is already running; AS is 64496\n')
        f = frr.Frr(AS, run=mock.Mock(side_effect=failure))
        for change in (f.add_network, f.del_network):
            with self.assertRaises(frr.FrrError) as error:
                change('192.0.2.0/24')
            self.assertIn('connection lost; BGP instance name and AS number '
                          'mismatch; BGP instance is already running; AS is '
                          '64496', str(error.exception))
        failure.output *= 100
        with self.assertRaises(frr.FrrError) as error:
            f.add_network('192.0.2.0/24')
        self.assertLess(len(str(error.exception)), 2300)

    def test_error_lines_are_quoted_first(self):
        text = 'noise\n' * 1000 + '% first\nmore\n % second\n'
        self.output = text
        failure = subprocess.CalledProcessError(1, ['vtysh'], output=text,
                                                stderr='lost\n')
        for f, rest in ((self.frr, 'noise'),
                        (frr.Frr(AS, run=mock.Mock(side_effect=failure)),
                         'lost; noise')):
            with self.assertRaises(frr.FrrError) as error:
                f.add_network('192.0.2.0/24')
            self.assertIn(': % first; % second; ' + rest,
                          str(error.exception))

    def test_failure_text_is_truncated(self):
        failure = subprocess.CalledProcessError(
            1, ['vtysh'], output='% x\n' * 1000, stderr='y' * 10000)
        f = frr.Frr(AS, run=mock.Mock(side_effect=failure))
        with self.assertRaises(frr.FrrError) as error:
            f.networks()
        self.assertLess(len(str(error.exception)), 2200)

    def test_add_network_v4_command(self):
        self.frr.add_network('192.0.2.0/24')
        self.assertEqual(
            [['vtysh', '-c', 'configure terminal',
              '-c', 'router bgp 4200000001',
              '-c', 'address-family ipv4 unicast',
              '-c', 'network 192.0.2.0/24']], self.calls)

    def test_del_network_v6_command(self):
        self.frr.del_network('2001:DB8::5/64')
        self.assertEqual(
            [['vtysh', '-c', 'configure terminal',
              '-c', 'router bgp 4200000001',
              '-c', 'address-family ipv6 unicast',
              '-c', 'no network 2001:db8::/64']], self.calls)

    def test_bad_prefix_is_rejected_before_vtysh(self):
        for prefix in ('', 'bogus', '192.0.2.0/33',
                       '192.0.2.0/24\nwrite memory',
                       'fe80::%x\nwrite memory/64'):
            for change in (self.frr.add_network, self.frr.del_network):
                self.assertRaises(frr.FrrError, change, prefix)
        self.assertEqual([], self.calls)

    def test_error_line_with_exit_status_zero_raises(self):
        self.output = 'something\n% Unknown command: network\n'
        for change in (self.frr.add_network, self.frr.del_network):
            error = self.assertRaises(frr.FrrError)
            with error:
                change('192.0.2.0/24')
            self.assertIn('% Unknown command: network; something',
                          str(error.exception))

    def _rejecting(self, listing):
        """Return an Frr that rejects changes; ``listing`` is what it shows.

        An exception as ``listing`` is raised instead.
        """
        def run(argv):
            self.calls.append(argv)
            if argv[-1] != 'show running-config':
                return '% Can\'t find static route specified\n'
            if isinstance(listing, Exception):
                raise listing
            return listing
        return frr.Frr(AS, run=run)

    def test_remove_of_an_absent_prefix_is_no_error(self):
        f = self._rejecting(section('router bgp %d' % AS))
        f.remove('announcements', '198.51.100.0/24')
        self.assertEqual(2, len(self.calls))

    def test_remove_rejected_for_a_present_prefix_raises(self):
        f = self._rejecting(section('router bgp %d' % AS))
        # Compared as networks, not as text.
        self.assertRaisesRegex(frr.FrrError, 'vtysh rejected',
                               f.remove, 'announcements', '192.0.2.7/24')

    def test_remove_raises_the_first_error_if_listing_fails(self):
        failure = subprocess.CalledProcessError(
            1, ['vtysh'], output=' neighbor LEAF password s3cret\n')
        for listing in (failure, section('router bgp 65000') +
                        ' neighbor LEAF password s3cret\n'):
            f = self._rejecting(listing)
            error = self.assertRaises(frr.FrrError)
            with error:
                f.remove('announcements', '198.51.100.0/24')
            text = str(error.exception)
            self.assertIn('vtysh rejected "no network 198.51.100.0/24"', text)
            self.assertNotIn('s3cret', text)

    def test_remove_of_a_bad_prefix_raises(self):
        f = self._rejecting(section('router bgp %d' % AS))
        self.assertRaisesRegex(frr.FrrError, 'invalid prefix',
                               f.remove, 'announcements', 'bogus')

    def test_run_failure_raises_frr_error(self):
        for failure in (
                subprocess.CalledProcessError(1, ['vtysh'], output='boom'),
                FileNotFoundError(2, 'No such file', 'vtysh'),
                subprocess.TimeoutExpired(['vtysh'], 10)):
            f = frr.Frr(AS, run=mock.Mock(side_effect=failure))
            self.assertRaises(frr.FrrError, f.networks)
            self.assertRaises(frr.FrrError, f.add_network, '192.0.2.0/24')
            self.assertRaises(frr.FrrError, f.del_network, '192.0.2.0/24')

    @mock.patch.object(subprocess, 'run')
    def test_default_run(self, mock_run):
        mock_run.return_value.stdout = SAMPLE
        self.assertIn('100.64.0.0/15', frr.Frr(AS).networks())
        mock_run.assert_called_once_with(
            ['vtysh', '-c', 'show running-config'], check=True,
            capture_output=True, text=True, errors='replace', timeout=10)
