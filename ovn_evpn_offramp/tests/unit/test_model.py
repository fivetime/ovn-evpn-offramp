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
import ipaddress
import unittest

from ovn_evpn_offramp import model
from ovn_evpn_offramp.tests.unit import nb_fixture

DEVICE = nb_fixture.DEVICE
V4GW = nb_fixture.V4GW
V6GW = nb_fixture.V6GW

A4 = model.Address(DEVICE, '100.64.0.1/15')
A4B = model.Address(DEVICE, '203.0.113.1/24')
A6 = model.Address(DEVICE, V6GW + '/96')

N4 = '100.64.0.0/15'
N4B = '203.0.113.0/24'
N6 = '2001:db8:ef28:2a00:2:1::/96'

R1 = model.Route('2001:db8:ef28:2a00:2:2:1:0/112',
                 '2001:db8:ef28:2a00:2:1:0:1095', DEVICE)
R2 = model.Route('2001:db8:ef28:2a00:2:2:4:0/112',
                 '2001:db8:ef28:2a00:2:1:0:1258', DEVICE)


def networks(*prefixes):
    return tuple(ipaddress.ip_network(p) for p in prefixes)


def settings(**changes):
    return dataclasses.replace(nb_fixture.settings(), **changes)


def edit_router(snap, name, **changes):
    return dataclasses.replace(snap, routers=tuple(
        dataclasses.replace(r, **changes) if r.name == name else r
        for r in snap.routers))


def edit_port(snap, port_name, *port_networks):
    return dataclasses.replace(snap, routers=tuple(
        dataclasses.replace(r, ports=tuple(
            dataclasses.replace(p, networks=port_networks)
            if p.name == port_name else p for p in r.ports))
        for r in snap.routers))


def edit_nexthops(snap, name, old, new):
    router = next(r for r in snap.routers if r.name == name)
    return edit_router(snap, name, static_routes=tuple(
        dataclasses.replace(s, nexthop=new) if s.nexthop == old else s
        for s in router.static_routes))


def compute(snap=None, conf=None):
    return model.compute_desired(snap or nb_fixture.real_shape(),
                                 conf or nb_fixture.settings())


class TestComputeDesired(unittest.TestCase):

    def test_real_shape_equals_todays_manual_config(self):
        d = compute()
        self.assertEqual({A4, A4B, A6}, d.addresses)
        self.assertEqual({R1, R2}, d.routes)
        self.assertEqual({N4, N4B, N6}, d.announcements)
        self.assertEqual((), d.problems)

    def test_ipv4_tenant_subnets_never_routed(self):
        # Even when IPv4 networks are listed in public_ipv6_prefixes.
        conf = settings(public_ipv6_prefixes=(
            nb_fixture.settings().public_ipv6_prefixes +
            networks('192.168.0.0/16', '172.16.0.0/12', '10.0.0.0/8')))
        d = compute(conf=conf)
        self.assertEqual({R1, R2}, d.routes)
        # r3 and r7 have subnets inside a protected range: no problem.
        self.assertEqual((), d.problems)

    def test_router_on_unmapped_switch_ignored(self):
        snap = nb_fixture.real_shape()
        ports = dict(snap.port_switches)
        ports['lrp-r1-ext'] = 'neutron-other'
        snap = dataclasses.replace(snap, port_switches=ports)
        d = compute(snap)
        self.assertEqual({R2}, d.routes)
        self.assertEqual({A4, A4B, A6}, d.addresses)

        only_r1 = dataclasses.replace(snap, routers=snap.routers[:1])
        self.assertEqual(
            model.Desired(frozenset(), frozenset(), frozenset(), ()),
            compute(only_r1))

    def test_tenant_prefix_outside_allowlist_skipped(self):
        snap = edit_port(nb_fixture.real_shape(), 'lrp-r1-int1',
                         '2001:db8::1/64')
        d = compute(snap)
        self.assertEqual({R2}, d.routes)
        self.assertEqual((), d.problems)

    def test_empty_public_ipv6_prefixes_means_no_tenant_routes(self):
        d = compute(conf=settings(public_ipv6_prefixes=()))
        self.assertEqual(frozenset(), d.routes)
        self.assertEqual({A4, A4B, A6}, d.addresses)
        self.assertEqual((), d.problems)

    def test_tenant_prefix_overlapping_protected_rejected(self):
        conf = settings(public_ipv6_prefixes=(
            nb_fixture.settings().public_ipv6_prefixes + networks('fc00::/7')))
        snap = edit_port(nb_fixture.real_shape(), 'lrp-r1-int1',
                         'fd00:1::1/64')
        d = compute(snap, conf)
        self.assertEqual({R2}, d.routes)
        self.assertEqual(1, len(d.problems))
        self.assertIn('fd00:1::/64', d.problems[0])
        self.assertIn('protected', d.problems[0])

    def test_tenant_prefix_overlapping_pool_rejected(self):
        conf = settings(
            public_ipv6_prefixes=networks('2001:db8:ef28:2a00::/64'))
        snap = edit_port(nb_fixture.real_shape(), 'lrp-r1-int1',
                         '2001:db8:ef28:2a00:2:1:5:1/112')
        d = compute(snap, conf)
        self.assertEqual({R2}, d.routes)
        self.assertEqual(1, len(d.problems))
        self.assertIn('2001:db8:ef28:2a00:2:1:5:0/112', d.problems[0])
        self.assertIn('pool', d.problems[0])

    def test_two_routers_claiming_overlapping_prefix_get_neither(self):
        snap = edit_port(nb_fixture.real_shape(), 'lrp-r3-int0',
                         '2001:db8:ef28:2a00:2:2:1:1/113')
        d = compute(snap)
        self.assertEqual({R2}, d.routes)
        self.assertEqual(1, len(d.problems))
        self.assertIn('r1', d.problems[0])
        self.assertIn('r3', d.problems[0])
        # What each of them would have had, for those who own a route.
        self.assertEqual(
            {R1, model.Route('2001:db8:ef28:2a00:2:2:1:0/113',
                             '2001:db8:ef28:2a00:2:1:0:1300', DEVICE)},
            d.contested)

    def test_contested_only_holds_usable_routes(self):
        self.assertEqual(frozenset(), compute().contested)
        # The other claimant has no next hop, but is in the way all the same.
        snap = edit_port(nb_fixture.real_shape(), 'lrp-r3-int0',
                         '2001:db8:ef28:2a00:2:2:1:1/113')
        snap = edit_port(snap, 'lrp-r3-ext', '100.64.1.64/15')
        d = compute(snap)
        self.assertEqual({R2}, d.routes)
        self.assertEqual({R1}, d.contested)

    def test_pool_outside_the_allowed_prefixes_rejected(self):
        conf = settings(allowed_pool_prefixes=networks(N4, N6))
        d = compute(conf=conf)
        self.assertEqual({A4, A6}, d.addresses)
        self.assertEqual({N4, N6}, d.announcements)
        self.assertEqual(1, len(d.problems))
        self.assertIn(N4B, d.problems[0])

        # IPv4 ranges only: the IPv6 pool is outside them as well.
        d = compute(conf=settings(allowed_pool_prefixes=networks(N4)))
        self.assertEqual({A4}, d.addresses)
        self.assertEqual({N4}, d.announcements)
        # Its next hops cannot be reached, so there are no routes either.
        self.assertEqual(frozenset(), d.routes)
        for route in (R1, R2):
            self.assertTrue(any(route.dst in p and N6 in p
                                for p in d.problems), d.problems)

    def test_no_route_through_a_disallowed_pool(self):
        # Not even if no router has a gateway in the pool.
        snap = nb_fixture.real_shape()
        for router in snap.routers:
            snap = edit_router(snap, router.name, static_routes=())
        self.assertEqual({R1, R2}, compute(snap).routes)
        d = compute(snap, settings(allowed_pool_prefixes=networks(N4)))
        self.assertEqual(frozenset(), d.routes)
        self.assertEqual(2, len(d.problems))

    def test_no_contested_route_through_a_rejected_pool(self):
        snap = edit_port(nb_fixture.real_shape(), 'lrp-r3-int0',
                         '2001:db8:ef28:2a00:2:2:1:1/113')
        self.assertEqual(2, len(compute(snap).contested))
        d = compute(snap, settings(allowed_pool_prefixes=networks(N4)))
        self.assertEqual(frozenset(), d.contested)

    def test_pool_overlapping_protected_rejected(self):
        snap = edit_port(nb_fixture.real_shape(), 'lrp-r7-ext',
                         '10.1.0.5/16')
        snap = edit_nexthops(snap, 'r7', '203.0.113.1', '10.1.0.1')
        d = compute(snap)
        self.assertEqual({A4, A6}, d.addresses)
        self.assertEqual({N4, N6}, d.announcements)
        self.assertEqual(1, len(d.problems))
        self.assertIn('10.1.0.0/16', d.problems[0])
        self.assertIn('protected', d.problems[0])

    def test_prefix_without_gateway_gets_no_address(self):
        snap = nb_fixture.real_shape()
        for router in snap.routers:
            snap = edit_router(snap, router.name, static_routes=tuple(
                s for s in router.static_routes if s.nexthop != V6GW))
        d = compute(snap)
        self.assertEqual({A4, A4B}, d.addresses)
        self.assertEqual({N4, N4B}, d.announcements)

        # A route that is not the external gateway does not count.
        snap = edit_router(nb_fixture.real_shape(), 'r7', static_routes=(
            model.StaticRoute('0.0.0.0/0', '203.0.113.1', False),))
        self.assertEqual({A4, A6}, compute(snap).addresses)

    def test_static_gateway_address_counts_as_a_pool(self):
        static = model.Address(DEVICE, '192.0.2.1/24')
        d = compute(conf=settings(static_gateway_addresses=(static,)))
        self.assertEqual({A4, A4B, A6, static}, d.addresses)
        self.assertEqual({N4, N4B, N6, '192.0.2.0/24'}, d.announcements)
        self.assertEqual((), d.problems)

    def test_static_gateway_address_conflicting_with_nb_drops_pool(self):
        static = model.Address(DEVICE, '203.0.113.9/24')
        d = compute(conf=settings(static_gateway_addresses=(static,)))
        self.assertEqual({A4, A6}, d.addresses)
        self.assertEqual({N4, N6}, d.announcements)
        self.assertEqual(1, len(d.problems))
        self.assertIn(N4B, d.problems[0])

    def test_two_gateways_for_one_prefix_drops_prefix(self):
        snap = edit_nexthops(nb_fixture.real_shape(), 'r2', V6GW,
                             '2001:db8:ef28:2a00:2:1:0:2')
        d = compute(snap)
        self.assertEqual({A4, A4B}, d.addresses)
        self.assertEqual({N4, N4B}, d.announcements)
        self.assertEqual(frozenset(), d.routes)
        # The pool itself and the two routes through it.
        self.assertEqual(3, len(d.problems))
        for problem in d.problems:
            self.assertIn(N6, problem)

    def test_malformed_rows_are_skipped_not_fatal(self):
        snap = nb_fixture.real_shape()
        snap = edit_port(snap, 'lrp-r1-ext', 'garbage')
        snap = edit_nexthops(snap, 'r2', V4GW, 'discard')
        snap = edit_port(snap, 'lrp-r3-ext')
        snap = edit_port(snap, 'lrp-r4-int0', '172.16.5.1/99')
        d = compute(snap)
        self.assertEqual({A4, A4B, A6}, d.addresses)
        self.assertEqual({R2}, d.routes)
        self.assertEqual({N4, N4B, N6}, d.announcements)
        for bad in ('garbage', 'discard', '172.16.5.1/99',
                    'lrp-r3-ext: no networks'):
            self.assertTrue(any(bad in p for p in d.problems), bad)

    def test_address_spellings_are_normalised(self):
        snap = edit_nexthops(nb_fixture.real_shape(), 'r2', V6GW,
                             '2001:db8:ef28:2A00:2:1::1')
        snap = edit_port(snap, 'lrp-r1-ext', '100.64.0.245/15',
                         '2001:db8:ef28:2A00:0002:0001::1095/96')
        d = compute(snap)
        self.assertEqual({A4, A4B, A6}, d.addresses)
        self.assertEqual({R1, R2}, d.routes)
        self.assertEqual((), d.problems)

    def test_host_bits_in_tenant_network_are_masked(self):
        snap = edit_port(nb_fixture.real_shape(), 'lrp-r2-int1',
                         '2001:db8:ef28:2a00:2:2:4:1/112')
        self.assertEqual({R1, R2}, compute(snap).routes)

    def test_link_local_ignored(self):
        conf = settings(public_ipv6_prefixes=(
            nb_fixture.settings().public_ipv6_prefixes +
            networks('fe80::/10')))
        snap = edit_port(nb_fixture.real_shape(), 'lrp-r3-int0',
                         'fe80::1/64')
        snap = edit_port(snap, 'lrp-r4-ext', '100.64.2.167/15',
                         'fe80::2/64')
        snap = edit_router(snap, 'r4', static_routes=(
            model.StaticRoute('::/0', 'fe80::1', True),))
        d = compute(snap, conf)
        self.assertEqual({A4, A4B, A6}, d.addresses)
        self.assertEqual({R1, R2}, d.routes)
        self.assertEqual({N4, N4B, N6}, d.announcements)
        self.assertEqual((), d.problems)

    def test_next_hop_is_smallest_usable_external_address(self):
        # Sorted as addresses, not as strings: ":999" is below ":1095".
        snap = edit_port(nb_fixture.real_shape(), 'lrp-r1-ext',
                         '2001:db8:ef28:2a00:2:1:0:1095/96',
                         '2001:db8:ef28:2a00:2:1:0:999/96',
                         'fd00::1/64')
        d = compute(snap)
        self.assertIn(
            model.Route(R1.dst, '2001:db8:ef28:2a00:2:1:0:999', DEVICE),
            d.routes)

        # No usable IPv6 external address: no route, but say so.
        snap = edit_port(snap, 'lrp-r1-ext', 'fd00::1/64')
        d = compute(snap)
        self.assertEqual({R2}, d.routes)
        self.assertEqual(1, len(d.problems))
        self.assertIn(R1.dst, d.problems[0])

    def test_empty_snapshot_is_empty_desired(self):
        d = compute(model.Snapshot((), {}))
        self.assertEqual(
            model.Desired(frozenset(), frozenset(), frozenset(), ()), d)
