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
"""Functional tests of the kernel backend.

They change devices, addresses and routes, so they only run in a throwaway
network namespace::

    unshare -n python -m unittest ovn_evpn_offramp.tests.functional.test_kernel
"""

import dataclasses
import errno
import os
import subprocess
import tempfile
import unittest
from unittest import mock

import pyroute2
from pyroute2.netlink.exceptions import NetlinkDecodeError
from pyroute2.netlink.exceptions import NetlinkError

from ovn_evpn_offramp.backends import kernel
from ovn_evpn_offramp import model
from ovn_evpn_offramp import reconciler
from ovn_evpn_offramp import state
from ovn_evpn_offramp.tests.unit import fakes

DEVICE = 'edge0'
V4 = model.Address(DEVICE, '100.64.0.1/15')
V6 = model.Address(DEVICE, '2001:db8:ef28:2a00:2:1:0:1/96')
DST = '2001:db8:ef28:2a00:2:2:1:0/112'
VIA = '2001:db8:ef28:2a00:2:1:0:1095'
OTHER_VIA = '2001:db8:ef28:2a00:2:1:0:1096'
ROUTE = model.Route(DST, VIA, DEVICE)


def setUpModule():
    """Skip everything unless this is a fresh network namespace.

    This is what keeps the tests away from the network of the host.
    """
    with pyroute2.IPRoute() as ipr:
        links = [link.get_attr('IFLA_IFNAME') for link in ipr.get_links()]
        defaults = [r for r in ipr.get_default_routes(table=254)]
    if links != ['lo'] or defaults:
        raise unittest.SkipTest('not in a fresh network namespace, run the '
                                'tests under "unshare -n"')


class KernelTestCase(unittest.TestCase):

    def setUp(self):
        with pyroute2.IPRoute() as ipr:
            ipr.link('set', index=ipr.link_lookup(ifname='lo')[0],
                     state='up')
            ipr.link('add', ifname=DEVICE, kind='dummy')
            ipr.link('set', index=ipr.link_lookup(ifname=DEVICE)[0],
                     state='up')
        self.addCleanup(self._delete_device)
        self.kernel = kernel.Kernel()

    def _delete_device(self):
        with pyroute2.IPRoute() as ipr:
            ipr.link('del', index=ipr.link_lookup(ifname=DEVICE)[0])

    def _ip(self, *args):
        return subprocess.check_output(('ip',) + args, text=True)

    def test_add_list_del_address_v4_v6(self):
        self.kernel.add_address(V4)
        self.kernel.add_address(V6)
        self.assertEqual({V4, V6}, self.kernel.addresses(DEVICE))
        self.kernel.del_address(V4)
        self.assertEqual({V6}, self.kernel.addresses(DEVICE))
        self.kernel.del_address(V6)
        self.assertEqual(set(), self.kernel.addresses(DEVICE))

    def test_add_address_twice_is_noop(self):
        for address in (V4, V6, V4, V6):
            self.kernel.add_address(address)
        self.assertEqual({V4, V6}, self.kernel.addresses(DEVICE))

    def test_add_address_v4_sets_the_broadcast_address(self):
        # As "ip address add ... brd +" and systemd-networkd do.
        self.kernel.add_address(model.Address(DEVICE, '198.51.100.1/24'))
        self.assertIn('inet 198.51.100.1/24 brd 198.51.100.255 ',
                      self._ip('-4', 'address', 'show', 'dev', DEVICE))

    def test_add_address_v4_without_room_for_a_broadcast_address(self):
        for cidr in ('198.51.100.8/31', '198.51.100.9/32'):
            self.kernel.add_address(model.Address(DEVICE, cidr))
        out = self._ip('-4', 'address', 'show', 'dev', DEVICE)
        self.assertIn('inet 198.51.100.8/31 scope', out)
        self.assertIn('inet 198.51.100.9/32 scope', out)

    def test_del_missing_address_is_noop(self):
        self.kernel.del_address(V4)
        self.kernel.del_address(V6)
        self.assertEqual(set(), self.kernel.addresses(DEVICE))

    def test_address_listed_in_normal_form(self):
        self.kernel.add_address(
            model.Address(DEVICE, '2001:db8:ef28:2A00:2:1::1/96'))
        self.assertEqual({V6}, self.kernel.addresses(DEVICE))

    def test_link_local_not_listed(self):
        self._ip('addr', 'add', '169.254.0.1/16', 'dev', DEVICE)
        self._ip('addr', 'add', 'fe80::1234/64', 'dev', DEVICE)
        self.assertEqual(set(), self.kernel.addresses(DEVICE))

    def test_route_replace_list_del(self):
        self.kernel.add_address(V4)
        self.kernel.add_address(V6)
        v4_route = model.Route('203.0.113.0/24', '100.64.0.2', DEVICE)
        self.kernel.replace_route(ROUTE)
        self.kernel.replace_route(v4_route)
        self.assertEqual({ROUTE, v4_route}, self.kernel.routes(DEVICE))
        self.kernel.del_route(ROUTE)
        self.kernel.del_route(v4_route)
        self.assertEqual(set(), self.kernel.routes(DEVICE))

    def test_route_has_our_proto(self):
        self.kernel.add_address(V6)
        self.kernel.replace_route(ROUTE)
        self.assertEqual(201, kernel.ROUTE_PROTO)
        self.assertIn(DST, self._ip('-6', 'route', 'show', 'proto', '201'))

    def test_replace_route_changes_nexthop(self):
        self.kernel.add_address(V6)
        self.kernel.replace_route(ROUTE)
        self.kernel.replace_route(model.Route(DST, OTHER_VIA, DEVICE))
        self.assertEqual({model.Route(DST, OTHER_VIA, DEVICE)},
                         self.kernel.routes(DEVICE))
        self.assertEqual(1, len(self._ip('-6', 'route', 'show',
                                         DST).splitlines()))

    def test_del_missing_route_is_noop(self):
        self.kernel.del_route(ROUTE)
        self.kernel.add_address(V6)
        self.kernel.replace_route(ROUTE)
        # Another next hop is another route: ours stays.
        self.kernel.del_route(model.Route(DST, OTHER_VIA, DEVICE))
        self.assertEqual({ROUTE}, self.kernel.routes(DEVICE))

    def test_multipath_route_lists_every_next_hop(self):
        self.kernel.add_address(V6)
        self._ip('route', 'add', DST, 'nexthop', 'via', VIA, 'dev', DEVICE,
                 'nexthop', 'via', OTHER_VIA, 'dev', DEVICE)
        self.assertEqual({ROUTE, model.Route(DST, OTHER_VIA, DEVICE)},
                         self.kernel.routes(DEVICE))

    def test_add_and_replace_tell_whether_they_changed_anything(self):
        for address in (V4, V6):
            self.assertIs(True, self.kernel.add_address(address))
            self.assertIs(False, self.kernel.add_address(address))
        self.assertIs(True, self.kernel.add_route(ROUTE))
        self.assertIs(False, self.kernel.add_route(ROUTE))
        self.assertIs(False, self.kernel.replace_route(ROUTE))
        other = model.Route(DST, OTHER_VIA, DEVICE)
        self.assertIs(True, self.kernel.replace_route(other))
        self.assertIs(False, self.kernel.replace_route(other))
        self.kernel.del_route(other)
        self.assertIs(True, self.kernel.replace_route(ROUTE))
        self.kernel.del_route(ROUTE)

        # Added by somebody else.
        self._ip('route', 'add', DST, 'via', VIA, 'dev', DEVICE)
        before = self._show(DST)
        self.assertIs(False, self.kernel.add_route(ROUTE))
        self.assertIs(False, self.kernel.replace_route(ROUTE))
        self.assertEqual(before, self._show(DST))

    def test_add_route_that_appears_meanwhile_changes_nothing(self):
        self.kernel.add_address(V6)
        real = kernel._refuse_other_routes
        looks = []

        def look(*args):
            result = real(*args)
            if not looks:
                self._ip('route', 'add', DST, 'via', VIA, 'dev', DEVICE,
                         'metric', '1024')
            looks.append(result)
            return result
        with mock.patch.object(kernel, '_refuse_other_routes', look):
            self.assertIs(False, self.kernel.add_route(ROUTE))
        self.assertEqual([False, True], looks)

    def _many(self, count):
        """Return the desired state with this many routes."""
        return model.Desired(
            frozenset({V6}),
            frozenset(model.Route('2001:db8:1:%x::/64' % i, VIA, DEVICE)
                      for i in range(1, count + 1)), frozenset(), ())

    def test_a_run_reads_the_table_a_few_times_for_any_number_of_routes(self):
        dumps = []
        real = kernel._main_routes

        def count_dumps(ipr, family):
            dumps.append(family)
            return real(ipr, family)
        tmp = tempfile.TemporaryDirectory(dir='/var/tmp')
        self.addCleanup(tmp.cleanup)
        r = reconciler.Reconciler(
            fakes.mapping(self.kernel, fakes.FakeFrr()),
            state.State(os.path.join(tmp.name, 'state.json')))
        args = {'devices': {DEVICE}, 'nb_synced': True, 'enforce': True,
                'hold_time': 30}
        changed = {model.Route(route.dst, OTHER_VIA, DEVICE)
                   for route in self._many(20).routes}
        self.kernel.add_address(V6)
        with mock.patch.object(kernel, '_main_routes', count_dumps):
            # Both families for the list, and one for all that is added, but
            # one for each that is changed.
            for desired, count in (
                    (self._many(20), 3), (self._many(40), 3),
                    (dataclasses.replace(
                        self._many(20), routes=frozenset(changed)), 22)):
                dumps.clear()
                report = r.run(desired, **args)
                self.assertEqual(20, len(report.added))
                self.assertEqual([], report.errors + report.conflicts)
                self.assertEqual(count, len(dumps))
        self.assertLessEqual(changed, self.kernel.routes(DEVICE))

    def test_batch_notices_its_own_changes(self):
        other = model.Route(DST, OTHER_VIA, DEVICE)
        with self.kernel.batch():
            self.kernel.add_address(V6)
            self.assertIs(True, self.kernel.add_route(ROUTE))
            self.assertIs(False, self.kernel.add_route(ROUTE))
            self.assertRaises(kernel.RouteExists, self.kernel.add_route,
                              other)
            self.assertIs(True, self.kernel.replace_route(other))
            self.assertIs(True, self.kernel.replace_route(ROUTE))
            self.kernel.del_route(ROUTE)
            self.assertIs(True, self.kernel.add_route(other))
            self.kernel.add_address(V4)
            v4_route = model.Route('203.0.113.0/24', '100.64.0.2', DEVICE)
            for dst in ('203.0.113.0/24', '192.0.2.0/24'):
                self.assertIs(True, self.kernel.add_route(
                    dataclasses.replace(v4_route, dst=dst)))
            # This takes the routes along.
            self.kernel.del_address(V4)
            self.kernel.add_address(V4)
            self.assertIs(True, self.kernel.add_route(v4_route))
        self.assertEqual({other, v4_route}, self.kernel.routes(DEVICE))

    def test_batch_refuses_foreign_routes(self):
        v6, v4 = self._v4_and_v6_routes()
        self._ip('route', 'add', DST, 'via', OTHER_VIA, 'dev', DEVICE,
                 'metric', '100')
        self._ip('route', 'add', 'blackhole', v4.dst)
        self.addCleanup(self._ip, 'route', 'del', 'blackhole', v4.dst)
        with self.kernel.batch():
            for _ in range(2):
                for route in (v6, v4):
                    self._assert_add_refused(route)
                    self.assertRaises(kernel.RouteExists,
                                      self.kernel.replace_route, route)
        # A later batch looks again.
        self._ip('route', 'del', DST, 'metric', '100')
        with self.kernel.batch():
            self.assertIs(True, self.kernel.add_route(v6))

    def test_batch_does_not_add_to_a_route_that_appears(self):
        self.kernel.add_address(V6)
        with self.kernel.batch():
            self.kernel.add_route(model.Route('2001:db8:1::/64', VIA, DEVICE))
            # The table has been read by now.
            self._ip('route', 'add', DST, 'via', OTHER_VIA, 'dev', DEVICE,
                     'metric', '1024', 'proto', 'static')
            before = self._show(DST)
            self.assertRaises(kernel.RouteExists, self.kernel.add_route,
                              ROUTE)
            self.assertEqual(before, self._show(DST))

    def test_batch_never_changes_a_route_that_was_taken_over(self):
        self.kernel.add_address(V6)
        self.kernel.add_route(ROUTE)
        with self.kernel.batch():
            self.kernel.add_route(model.Route('2001:db8:1::/64', VIA, DEVICE))
            # The table has been read by now, with our route in it.
            self._ip('-6', 'route', 'replace', DST, 'via',
                     '2001:db8:ef28:2a00:2:1:0:99', 'dev', DEVICE,
                     'proto', 'static')
            before = self._show(DST)
            self.assertIn('proto static', before)
            self.assertRaises(kernel.RouteExists, self.kernel.replace_route,
                              model.Route(DST, OTHER_VIA, DEVICE))
            self.assertEqual(before, self._show(DST))
            # Nor is it deleted, or replaced in two steps.
            for via in (VIA, '2001:db8:ef28:2a00:2:1:0:99'):
                self.kernel.del_route(model.Route(DST, via, DEVICE))
            self.assertRaises(kernel.RouteExists, self.kernel.add_route,
                              model.Route(DST, OTHER_VIA, DEVICE))
            self.assertEqual(before, self._show(DST))

    def test_batch_adds_beside_a_route_with_another_metric_that_appears(self):
        """The accepted weakness of reading the table once, see README."""
        self.kernel.add_address(V6)
        with self.kernel.batch():
            self.kernel.add_route(model.Route('2001:db8:1::/64', VIA, DEVICE))
            self._ip('-6', 'route', 'add', DST, 'via', OTHER_VIA, 'dev',
                     DEVICE, 'metric', '100', 'proto', 'static')
            foreign = self._show(DST).strip()
            self.assertIs(True, self.kernel.add_route(ROUTE))
        self.assertIn(foreign, self._show(DST))
        self.assertEqual(1, self._show_numeric(DST).count('proto 201'))
        self.assertEqual({ROUTE, model.Route(DST, OTHER_VIA, DEVICE)},
                         {route for route in self.kernel.routes(DEVICE)
                          if route.dst == DST})
        # The next one notices.
        with self.kernel.batch():
            self.assertRaises(kernel.RouteExists, self.kernel.add_route,
                              ROUTE)

    def _show(self, dst, *options):
        return self._ip(*options, '-d', '-6' if ':' in dst else '-4',
                        'route', 'show', dst)

    def _show_numeric(self, dst):
        # The host may have a name for our protocol.
        return self._show(dst, '-N')

    def _assert_add_refused(self, route):
        before = self._show(route.dst)
        self.assertRaises(kernel.RouteExists, self.kernel.add_route, route)
        self.assertEqual(before, self._show(route.dst))

    def _v4_and_v6_routes(self):
        self.kernel.add_address(V4)
        self.kernel.add_address(V6)
        return (ROUTE,
                model.Route('203.0.113.0/24', '100.64.0.2', DEVICE))

    def test_add_route_twice_is_noop(self):
        routes = self._v4_and_v6_routes()
        for route in routes + routes:
            self.kernel.add_route(route)
        self.assertEqual(set(routes), self.kernel.routes(DEVICE))
        for route in routes:
            self.assertIn('proto 201', self._show_numeric(route.dst))

    def test_add_route_refuses_when_other_nexthop_exists(self):
        v6, v4 = self._v4_and_v6_routes()
        for route, other in ((v6, OTHER_VIA), (v4, '100.64.0.3')):
            self.kernel.add_route(route)
            self._assert_add_refused(model.Route(route.dst, other, DEVICE))

    def test_add_route_refuses_blackhole_or_other_device_route(self):
        v6, v4 = self._v4_and_v6_routes()
        with pyroute2.IPRoute() as ipr:
            ipr.link('add', ifname='edge1', kind='dummy')
            ipr.link('set', index=ipr.link_lookup(ifname='edge1')[0],
                     state='up')
        self.addCleanup(self._ip, 'link', 'del', 'edge1')
        self._ip('addr', 'add', '2001:db8::1/64', 'dev', 'edge1')
        self._ip('addr', 'add', '192.0.2.1/24', 'dev', 'edge1')
        for route, other in ((v6, '2001:db8::2'), (v4, '192.0.2.2')):
            for existing in (('blackhole', route.dst),
                             (route.dst, 'via', other, 'dev', 'edge1'),
                             (route.dst, 'dev', DEVICE)):
                with self.subTest(existing=existing):
                    self._ip('route', 'add', *existing)
                    self._assert_add_refused(route)
                    self._ip('route', 'del', *existing)
        # The blackhole route outlives the dummy devices.
        self._ip('route', 'add', 'blackhole', DST)
        self.addCleanup(self._ip, 'route', 'del', 'blackhole', DST)
        self._assert_add_refused(v6)

    def test_add_route_refuses_when_route_with_other_metric_exists(self):
        v6, v4 = self._v4_and_v6_routes()
        # The kernel would add ours beside each of these: below 1024 (IPv6)
        # the foreign route stays preferred, otherwise ours takes over.
        for route, other, metric in ((v4, '100.64.0.3', '100'),
                                     (v6, OTHER_VIA, '100'),
                                     (v6, OTHER_VIA, '2000')):
            with self.subTest(dst=route.dst, metric=metric):
                existing = (route.dst, 'via', other, 'dev', DEVICE,
                            'metric', metric)
                self._ip('route', 'add', *existing)
                self._assert_add_refused(route)
                self._ip('route', 'del', *existing)

    def test_add_route_refuses_when_create_loses_a_race(self):
        self.kernel.add_address(V6)
        with mock.patch.object(pyroute2.IPRoute, 'route', create=True,
                               side_effect=NetlinkError(errno.EEXIST)):
            self.assertRaises(kernel.RouteExists, self.kernel.add_route,
                              ROUTE)

    def test_netlink_errors_surface_as_kernel_error(self):
        unreachable = model.Route(DST, '2001:db8::2', DEVICE)
        for method in (self.kernel.add_route, self.kernel.replace_route):
            with self.subTest(method=method.__name__):
                self.assertRaisesRegex(kernel.KernelError, DEVICE, method,
                                       unreachable)
        self.kernel.add_address(V6)
        self.kernel.add_route(ROUTE)
        for error in (NetlinkError(errno.EPERM),
                      NetlinkDecodeError(ValueError('truncated')),
                      OSError(errno.EMFILE, 'Too many open files')):
            for name, method, arg in (
                    ('get_addr', self.kernel.addresses, DEVICE),
                    ('get_routes', self.kernel.routes, DEVICE),
                    ('link_lookup', self.kernel.routes, DEVICE),
                    ('addr', self.kernel.add_address, V4),
                    ('addr', self.kernel.del_address, V4),
                    ('get_routes', self.kernel.add_route, ROUTE),
                    ('get_routes', self.kernel.replace_route, ROUTE),
                    ('route', self.kernel.replace_route,
                     model.Route(DST, OTHER_VIA, DEVICE)),
                    ('route', self.kernel.del_route, ROUTE)):
                with self.subTest(method=method.__name__, failing=name,
                                  error=type(error).__name__):
                    # create: pyroute2 resolves some of them in __getattr__.
                    with mock.patch.object(pyroute2.IPRoute, name,
                                           create=True,
                                           side_effect=error) as failing:
                        self.assertRaises(kernel.KernelError, method, arg)
                    failing.assert_called()
        with mock.patch.object(pyroute2, 'IPRoute',
                               side_effect=OSError(errno.EMFILE, 'no')):
            self.assertRaises(kernel.KernelError, self.kernel.routes, DEVICE)

    def _cases(self):
        """Return (our route, another next hop) for IPv4 and IPv6."""
        v6, v4 = self._v4_and_v6_routes()
        return ((v4, '100.64.0.3'), (v6, OTHER_VIA))

    def _clear(self, dst):
        """Delete every route to dst."""
        command = ('ip', '-6' if ':' in dst else '-4', 'route', 'del', dst)
        for _ in range(10):
            if subprocess.run(command, capture_output=True).returncode:
                break
        self.assertEqual('', self._show(dst))

    def _add_foreign(self, verb, route, *extra):
        self._ip('route', verb, route.dst, *extra)
        self.addCleanup(self._clear, route.dst)

    def _multipath(self, route, other):
        return ('proto', 'static', 'metric', '50',
                'nexthop', 'via', route.via, 'dev', DEVICE,
                'nexthop', 'via', other, 'dev', DEVICE)

    def test_del_route_keeps_foreign_multipath_route(self):
        for route, other in self._cases():
            with self.subTest(dst=route.dst):
                self._add_foreign('add', route,
                                  *self._multipath(route, other))
                before = self._show(route.dst)
                for via in (route.via, other):
                    self.kernel.del_route(
                        model.Route(route.dst, via, DEVICE))
                self.assertEqual(before, self._show(route.dst))

    def test_del_route_keeps_foreign_route_with_same_next_hop(self):
        for route, _ in self._cases():
            with self.subTest(dst=route.dst):
                self._add_foreign('add', route, 'via', route.via, 'dev',
                                  DEVICE, 'proto', 'static', 'metric', '50')
                before = self._show(route.dst)
                self.kernel.del_route(route)
                self.assertEqual(before, self._show(route.dst))

    def test_del_route_removes_only_ours_beside_a_foreign_one(self):
        for route, _ in self._cases():
            with self.subTest(dst=route.dst):
                self.kernel.add_route(route)
                self._add_foreign('add', route, 'via', route.via, 'dev',
                                  DEVICE, 'proto', 'static', 'metric', '50')
                before = self._show(route.dst).splitlines(True)
                foreign = [x for x in before if 'proto static' in x]
                self.assertEqual(2, len(before))
                self.assertEqual(1, len(foreign))
                self.kernel.del_route(route)
                self.assertEqual(foreign[0], self._show(route.dst))

    def test_del_route_removes_ours_at_another_metric(self):
        for route, _ in self._cases():
            with self.subTest(dst=route.dst):
                self._add_foreign('add', route, 'via', route.via, 'dev',
                                  DEVICE, 'proto', '201', 'metric', '50')
                self.kernel.del_route(route)
                self.assertEqual('', self._show(route.dst))

    def _assert_replace_refused(self, route):
        before = self._show(route.dst)
        self.assertRaises(kernel.RouteExists, self.kernel.replace_route, route)
        self.assertEqual(before, self._show(route.dst))

    def test_replace_route_refuses_when_a_foreign_route_exists(self):
        for route, other in self._cases():
            new = model.Route(route.dst, other, DEVICE)
            foreign = ('via', route.via, 'dev', DEVICE, 'proto', 'static')
            with self.subTest(dst=route.dst, existing='ours and foreign'):
                self.kernel.add_route(route)
                self._add_foreign('append', route, 'via', other, 'dev',
                                  DEVICE, 'proto', 'static')
                self._assert_replace_refused(new)
                self._clear(route.dst)
            for existing in (foreign, foreign + ('metric', '50'),
                             self._multipath(route, other),
                             ('proto', '201') + self._multipath(route,
                                                                other)[2:]):
                with self.subTest(dst=route.dst, existing=existing):
                    self._add_foreign('add', route, *existing)
                    self._assert_replace_refused(new)
                    self._clear(route.dst)

    def test_replace_route_keeps_the_metric_of_ours(self):
        for route, other in self._cases():
            with self.subTest(dst=route.dst):
                self._add_foreign('add', route, 'via', route.via, 'dev',
                                  DEVICE, 'proto', '201', 'metric', '50')
                self.kernel.replace_route(
                    model.Route(route.dst, other, DEVICE))
                shown = self._show(route.dst)
                self.assertEqual(1, len(shown.splitlines()))
                self.assertIn(other, shown)
                self.assertIn('metric 50', shown)

    def test_route_exists_when_the_device_in_the_way_vanished(self):
        self.kernel.add_address(V6)
        self._ip('route', 'add', DST, 'dev', DEVICE)
        with mock.patch.object(pyroute2.IPRoute, 'get_links', create=True,
                               side_effect=NetlinkError(errno.ENODEV)):
            self.assertRaisesRegex(kernel.RouteExists, r'dev #\d+',
                                   self.kernel.add_route, ROUTE)

    def _promote_secondaries(self, device, everywhere):
        for name, value in ((DEVICE, device), ('all', everywhere)):
            with open('/proc/sys/net/ipv4/conf/%s/promote_secondaries'
                      % name, 'w') as f:
                f.write(value)

    def test_del_address_refuses_to_take_secondaries_along(self):
        self._promote_secondaries('0', '0')
        secondary = model.Address(DEVICE, '100.64.0.9/15')
        self.kernel.add_address(V4)
        self.kernel.add_address(secondary)
        self.assertRaisesRegex(kernel.KernelError, '100.64.0.9/15',
                               self.kernel.del_address, V4)
        self.assertEqual({V4, secondary}, self.kernel.addresses(DEVICE))
        # A secondary takes nothing along, nor does another prefix length.
        other = model.Address(DEVICE, '100.64.0.10/24')
        self.kernel.add_address(other)
        self.kernel.del_address(secondary)
        self.kernel.del_address(V4)
        self.assertEqual({other}, self.kernel.addresses(DEVICE))

    def test_del_address_with_promote_secondaries(self):
        secondary = model.Address(DEVICE, '100.64.0.9/15')
        for device, everywhere in (('1', '0'), ('0', '1')):
            with self.subTest(device=device, all=everywhere):
                self._promote_secondaries(device, everywhere)
                self.kernel.add_address(V4)
                self.kernel.add_address(secondary)
                self.kernel.del_address(V4)
                self.assertEqual({secondary}, self.kernel.addresses(DEVICE))
                self.kernel.del_address(secondary)

    def test_add_address_refuses_another_prefix_length(self):
        other = model.Address(DEVICE, '2001:db8:ef28:2a00:2:1:0:1/64')
        self.kernel.add_address(other)
        self.assertRaisesRegex(kernel.KernelError, other.cidr,
                               self.kernel.add_address, V6)
        self.assertEqual({other}, self.kernel.addresses(DEVICE))

    def test_connected_routes_not_listed(self):
        self.kernel.add_address(V4)
        self.kernel.add_address(V6)
        self.assertIn('100.64.0.0/15', self._ip('route', 'show'))
        self.assertEqual(set(), self.kernel.routes(DEVICE))

    def test_missing_device_raises(self):
        address = model.Address('nosuchdev', V4.cidr)
        route = model.Route(DST, VIA, 'nosuchdev')
        self.assertTrue(issubclass(kernel.DeviceNotFound,
                                   kernel.KernelError))
        for method, arg in ((self.kernel.add_route, route),
                            (self.kernel.addresses, 'nosuchdev'),
                            (self.kernel.routes, 'nosuchdev'),
                            (self.kernel.add_address, address),
                            (self.kernel.del_address, address),
                            (self.kernel.replace_route, route),
                            (self.kernel.del_route, route)):
            with self.subTest(method=method.__name__):
                self.assertRaises(kernel.DeviceNotFound, method, arg)


if __name__ == '__main__':
    unittest.main()
