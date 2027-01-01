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

import contextlib
import copy
import dataclasses
import ipaddress
import itertools
import json
import logging
import os
import tempfile
import unittest
from unittest import mock

from ovn_evpn_offramp.backends import base
from ovn_evpn_offramp.backends import frr
from ovn_evpn_offramp.backends import kernel
from ovn_evpn_offramp import model
from ovn_evpn_offramp import reconciler
from ovn_evpn_offramp import state
from ovn_evpn_offramp.tests.unit import fakes
from ovn_evpn_offramp.tests.unit import nb_fixture

DEVICE = nb_fixture.DEVICE
D = model.compute_desired(nb_fixture.real_shape(), nb_fixture.settings())
NOTHING = model.Desired(frozenset(), frozenset(), frozenset(), ())

N4 = '100.64.0.0/15'
N4B = '203.0.113.0/24'
N6 = '2001:db8:ef28:2a00:2:1::/96'
AGGREGATE = '2001:db8:ef28:2a00:2::/80'
# Foreign statements that contain the prefixes of pools.
BROADER = ({'0.0.0.0/0'}, {'::/0'}, {AGGREGATE},
           {'100.64.0.0/14', '203.0.112.0/23', AGGREGATE},
           {'0.0.0.0/0', '::/0'})

# What is announced by hand today, and broader than that for each pool.
TODAY = (N4, N4B, AGGREGATE)
WIDE = ('100.64.0.0/14', '203.0.112.0/23', AGGREGATE)
# A pool within another one.
INNER = '2001:db8:ef28:2a00:2:1:8000:0/97'

A4 = model.Address(DEVICE, '100.64.0.1/15')
A6 = model.Address(DEVICE, nb_fixture.V6GW + '/96')
R1, R2 = sorted(D.routes, key=repr)
OTHER_VIA = '2001:db8:ef28:2a00:2:1:0:9999'
R3_VIA = '2001:db8:ef28:2a00:2:1:0:1300'
# All of the tenant prefix.
COVERING = '2001:db8:ef28:2a00:2:2::/96'

ANNOUNCEMENTS = frozenset({'announcements'})
# What a kernel event is about.
DEVICE_KINDS = frozenset({'addresses', 'routes'})
# What automatic_removal can be, the full set last, and what it cannot be.
VALID_REMOVAL = ((), ('announcements',), ('routes',),
                 ('routes', 'announcements'), base.KINDS)
INVALID_REMOVAL = (('addresses',), ('addresses', 'routes'),
                   ('addresses', 'announcements'))
# All sets of kinds but the full one.
SUBSETS = [frozenset(kinds) for size in (1, 2)
           for kinds in itertools.combinations(base.KINDS, size)]


def today():
    """The gateway as it is configured by hand."""
    return (fakes.FakeKernel(D.addresses, D.routes),
            fakes.FakeFrr({N4, N4B, AGGREGATE}))


def claimed(network, *, victim=True):
    """Compute the desired state with a tenant network of r3 added.

    :param victim: whether r1 still has the network that R1 leads to.
    """
    ports = {'lrp-r3-int0': (network,)}
    if not victim:
        ports['lrp-r1-int1'] = ('192.168.77.1/24',)
    snap = nb_fixture.real_shape()
    snap = dataclasses.replace(snap, routers=tuple(
        dataclasses.replace(r, ports=tuple(
            dataclasses.replace(p, networks=ports.get(p.name, p.networks))
            for p in r.ports)) for r in snap.routers))
    return model.compute_desired(snap, nb_fixture.settings())


def without(desired, *objects):
    """Return desired without some addresses, routes or announcements."""
    return dataclasses.replace(
        desired,
        addresses=desired.addresses - set(objects),
        routes=desired.routes - set(objects),
        announcements=desired.announcements - set(objects))


class TestReconciler(unittest.TestCase):

    def setUp(self):
        super().setUp()
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        tmp = tempfile.TemporaryDirectory(dir='/var/tmp')
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, 'state.json')
        self.t = 0
        # What the wall clock is ahead of the time that has passed.
        self.step = 0
        self._use(fakes.FakeKernel(), fakes.FakeFrr())

    def _use(self, kernel_, frr_, st=None):
        self.k = kernel_
        self.f = frr_
        self.st = st or state.State(self.path)
        self.r = reconciler.Reconciler(fakes.mapping(self.k, self.f), self.st,
                                       now=lambda: self.t + self.step,
                                       monotonic=lambda: self.t)

    def _run(self, desired=D, at=None, **kwargs):
        if at is not None:
            self.t = at
        args = {'devices': {DEVICE}, 'nb_synced': True, 'enforce': True,
                'hold_time': 30}
        args.update(kwargs)
        if 'aggregates' in args:
            args['aggregates'] = tuple(map(ipaddress.ip_network,
                                           args['aggregates']))
        return self.r.run(desired, **args)

    def _run_through(self, desired, start, end, **kwargs):
        """Run every minute from start on and at end; return the last."""
        for t in [*range(start, end, 60), end]:
            report = self._run(desired, at=t, **kwargs)
        return report

    def _run_until_persistent(self, desired, **kwargs):
        """Run up to when even a bulk delete is done; return the last."""
        self._run_through(desired, 0, 629, **kwargs)
        return self._run(desired, at=630, **kwargs)

    def _restart(self):
        self._use(self.k, self.f, state.State.load(self.path))

    def _converge(self):
        """Let the agent add everything itself, then forget the writes."""
        report = self._run()
        self.assertEqual([], report.errors + report.conflicts)
        self.assertEqual(8, len(self._owned()))
        self._clear_writes()

    def _clear_writes(self):
        self.k.writes.clear()
        self.f.writes.clear()

    def _owned(self):
        return self.st.addresses | self.st.routes | self.st.announcements

    def _writes(self):
        return self.k.writes + self.f.writes

    def _names(self):
        return [name for name, _ in self._writes()]

    def _assert_mentions(self, text, entries):
        self.assertTrue(any(text in entry for entry in entries),
                        '%s not in %s' % (text, entries))

    # Adding

    def test_todays_config_only_lacks_the_announcement_of_a_pool(self):
        self._use(*today())
        report = self._run()
        # The IPv6 pool is only a part of what is announced by hand.
        self.assertEqual([('add_network', N6)], self._writes())
        self.assertEqual({N6}, self._owned())
        self.assertEqual([N6], report.added)
        self.assertEqual([], report.deleted + report.conflicts +
                         report.errors + report.problems)

    def test_empty_gateway_gets_everything_in_order(self):
        calls = mock.Mock()
        for fake, names in ((self.k, ('add_address', 'add_route')),
                            (self.f, ('add_network',))):
            for name in names:
                wrapped = mock.Mock(side_effect=getattr(fake, name))
                calls.attach_mock(wrapped, name)
                setattr(fake, name, wrapped)
        report = self._run()
        self.assertEqual(
            ['add_address'] * 3 + ['add_route'] * 2 + ['add_network'] * 3,
            [call[0] for call in calls.mock_calls])
        self.assertEqual(D.addresses, self.st.addresses)
        self.assertEqual(D.routes, self.st.routes)
        self.assertEqual(D.announcements, self.st.announcements)
        self.assertEqual(8, len(report.added))
        self.assertEqual(D.addresses, self.k.all_addresses)
        self.assertEqual(D.routes, self.k.all_routes)
        self.assertEqual(D.announcements, self.f.all_networks)

    def test_new_route_uses_add_route_not_replace(self):
        self._run()
        self.assertEqual([('add_route', R1), ('add_route', R2)],
                         [w for w in self.k.writes if 'route' in w[0]])

    def test_broader_foreign_statement_does_not_replace_ours(self):
        for foreign in BROADER:
            with self.subTest(foreign=foreign):
                self._use(fakes.FakeKernel(), fakes.FakeFrr(foreign))
                report = self._run(at=0)
                self.assertEqual([], report.held + report.errors)
                self.assertEqual(D.announcements, self.st.announcements)
                self.assertEqual(D.announcements | foreign,
                                 self.f.all_networks)
                self._clear_writes()
                self._run_through(D, 15, 900)
                self.assertEqual([], self._writes())
                # It is never ours either.
                self._run_through(NOTHING, 960, 1590)
                self.assertEqual(foreign, self.f.all_networks)

    def test_broader_foreign_statement_added_later_withdraws_nothing(self):
        for foreign in BROADER:
            with self.subTest(foreign=foreign):
                self.t = 0
                self._use(fakes.FakeKernel(), fakes.FakeFrr())
                self._converge()
                self.f.all_networks |= foreign
                for t in range(0, 901, 15):
                    report = self._run(at=t, kinds=None if t % 60 == 0
                                       else ANNOUNCEMENTS)
                    self.assertEqual([], report.held + report.refused)
                self.assertEqual([], self._writes())
                self.assertEqual({}, self.st.missing_since)
                # One that gets lost is added again beside it.
                self.f.all_networks.discard(N4)
                self._run(kinds=ANNOUNCEMENTS)
                self.assertEqual([('add_network', N4)], self._writes())

    def test_todays_config_with_its_aggregates_needs_no_writes(self):
        for enforce in (False, True):
            with self.subTest(enforce=enforce):
                self._use(*today())
                for t in (0, 60, 900):
                    report = self._run(at=t, enforce=enforce,
                                       aggregates=TODAY)
                    self.assertEqual([], self._writes())
                    self.assertEqual(set(), self._owned())
                    self.assertEqual(
                        [], report.added + report.deleted +
                        report.would_add + report.would_delete +
                        report.held + report.conflicts + report.errors +
                        report.problems)

    def test_pools_within_a_listed_aggregate_are_not_announced(self):
        for enforce in (False, True):
            for aggregates, left in (
                    (WIDE, set()), (TODAY, set()), ((N6,), {N4, N4B}),
                    ((AGGREGATE,), {N4, N4B}), (WIDE[:1], {N4B, N6}),
                    # Smaller than the pool, or next to it.
                    (('100.64.0.0/16', '100.66.0.0/15'), D.announcements)):
                with self.subTest(enforce=enforce, aggregates=aggregates):
                    # The default route covers the tenant routes.
                    statements = {'::/0', *aggregates}
                    self._use(fakes.FakeKernel(), fakes.FakeFrr(statements))
                    report = self._run(enforce=enforce,
                                       aggregates=aggregates)
                    self.assertEqual([], report.problems + report.held)
                    self.assertEqual(sorted(D.announcements),
                                     report.desired['announcements'])
                    self.assertEqual(
                        D.announcements - left,
                        {entry.split(': ')[0] for entry in report.covered})
                    if enforce:
                        self.assertEqual(left, self.st.announcements)
                        self.assertEqual(left | statements,
                                         self.f.all_networks)
                    else:
                        self.assertEqual(left, D.announcements &
                                         set(report.would_add))
                        self.assertEqual([], self._writes())

    def test_listed_aggregate_without_a_statement_covers_nothing(self):
        for kinds in (None, ANNOUNCEMENTS):
            with self.subTest(kinds=kinds):
                self._use(fakes.FakeKernel(D.addresses, D.routes),
                          # A broader one that is not listed does not count.
                          fakes.FakeFrr({'0.0.0.0/0', '::/0', AGGREGATE}))
                report = self._run(kinds=kinds, aggregates=WIDE[:2])
                self.assertEqual(D.announcements, self.st.announcements)
                self.assertEqual(2, len(report.problems))
                for aggregate in WIDE[:2]:
                    self._assert_mentions(
                        aggregate + ': listed in aggregate_announcements, '
                        'but it has no "network" statement', report.problems)

    def test_missing_aggregate_is_logged_once(self):
        logging.disable(logging.NOTSET)
        self._use(fakes.FakeKernel(D.addresses, D.routes),
                  fakes.FakeFrr({'::/0', N4, N4B, N6}))
        with self.assertLogs('ovn_evpn_offramp.reconciler') as logs:
            for t in (0, 60, 120):
                self._run(at=t, aggregates=(AGGREGATE,))
        self.assertEqual(1, len(logs.output), logs.output)
        self.assertIn(AGGREGATE, logs.output[0])

    def _own_an_aggregate(self):
        """Let the agent own a pool that is then listed as an aggregate.

        :returns: the desired state, with another pool inside that one.
        """
        desired = dataclasses.replace(
            D, announcements=D.announcements | {INNER})
        self.f.all_networks.add('::/0')
        self._run(desired, at=0)
        self.assertLessEqual({N6, INNER}, self.st.announcements)
        self._clear_writes()
        return desired

    def test_own_statement_for_an_aggregate_covers_nothing(self):
        desired = self._own_an_aggregate()
        for t in range(0, 901, 60):
            report = self._run(desired, at=t, aggregates=(N6,))
            self.assertEqual([], report.held + report.refused +
                             report.covered)
            self.assertEqual(1, len(report.problems))
        self.assertEqual([], self._writes())
        self.assertEqual(desired.announcements, self.st.announcements)
        self.assertIn('belongs to the agent', report.problems[0])

    def test_aggregate_of_the_agent_is_handed_over(self):
        desired = self._own_an_aggregate()
        args = {'kinds': ANNOUNCEMENTS, 'aggregates': (N6,)}
        # Entered again before the agent has looked: still its own.
        self._run(desired, at=15, **args)
        self.assertIn(N6, self.st.announcements)
        self.f.all_networks.discard(N6)
        report = self._run(desired, at=30, **args)
        self.assertEqual([], self._writes())
        self.assertNotIn(N6, self.st.announcements)
        self._assert_mentions('pool with the same prefix is not announced',
                              report.problems)
        self.f.all_networks.add(N6)
        report = self._run(desired, at=45, **args)
        self.assertEqual([], report.problems)
        self._run(desired, at=75, **args)
        self.assertEqual([('del_network', INNER)], self._writes())
        # It is the operator's now, whatever becomes of the pool.
        self._run_through(NOTHING, 90, 1500, aggregates=(N6,))
        self.assertEqual({'::/0', N6}, self.f.all_networks)

    def test_aggregate_that_vanishes_during_a_run_is_not_added(self):
        self._converge()
        desired = without(D, N4, A4)
        args = {'aggregates': (N6,)}
        self._run_through(desired, 0, 629, **args)
        self.assertEqual([], self._writes())
        delete = self.f.del_network

        def vanish_as_well(prefix):
            delete(prefix)
            self.f.all_networks.discard(N6)

        with mock.patch.object(self.f, 'del_network', vanish_as_well):
            report = self._run(desired, at=630, **args)
        self.assertEqual([N4, repr(A4)], report.deleted)
        self.assertEqual([('del_address', A4), ('del_network', N4)],
                         self._writes())
        # It is no reason to delete it either; the next run gives it up.
        self.assertIn(N6, self.st.announcements)
        self._run(desired, at=645, **args)
        self.assertNotIn(N6, self.st.announcements)
        self.assertEqual(2, len(self._writes()))

    def test_aggregate_that_is_gone_counts_for_the_bulk_guard(self):
        prefixes = ['192.0.2.%d/32' % i for i in range(7)]
        every = dataclasses.replace(NOTHING,
                                    announcements=frozenset(prefixes))
        self._run(every, at=0)
        self.assertEqual(set(prefixes), self._owned())
        self._clear_writes()
        self.f.all_networks.discard(prefixes[0])
        desired = without(every, *prefixes[:4])
        args = {'aggregates': prefixes[:1]}
        self._run_through(desired, 60, 689, **args)
        self.assertEqual([], self._writes())
        report = self._run(desired, at=690, **args)
        self.assertEqual(prefixes[1:4], report.deleted)
        self.assertEqual(set(prefixes[4:]), self._owned())

    def test_aggregate_is_not_given_up_without_nb_data(self):
        self._own_an_aggregate()
        self.f.all_networks.discard(N6)
        args = {'nb_synced': False, 'aggregates': (N6,)}
        self._run(None, at=15, **args)
        self.assertIn(N6, self.st.announcements)
        self.assertEqual([], self._writes())
        self._run(at=30, **args)
        self.assertNotIn(N6, self.st.announcements)
        self.assertEqual([], self._writes())

    def test_observe_gives_up_no_aggregate(self):
        desired = self._own_an_aggregate()
        self.f.all_networks.discard(N6)
        report = self._run(desired, enforce=False, aggregates=(N6,))
        self.assertIn(N6, self.st.announcements)
        self.assertEqual([], report.would_add + report.would_delete)

    def test_pool_that_is_a_listed_aggregate_is_never_announced(self):
        desired = dataclasses.replace(
            D, announcements=D.announcements | {INNER})
        for args in ({}, {'enforce': False}, {'nb_synced': False},
                     {'kinds': ANNOUNCEMENTS}):
            with self.subTest(args=args):
                self._use(fakes.FakeKernel(D.addresses, D.routes),
                          fakes.FakeFrr({'::/0'}))
                report = self._run(desired, aggregates=(N6,), **args)
                left = desired.announcements - {N6}
                self.assertEqual(left, self.st.announcements |
                                 set(report.would_add))
                self.assertNotIn(('add_network', N6), self._writes())
                self.assertEqual(1, len(report.problems))
                self.assertIn('has no "network" statement',
                              report.problems[0])
                self.assertIn('pool with the same prefix is not announced',
                              report.problems[0])

    def test_pool_that_is_a_listed_aggregate_within_another_one(self):
        self._use(fakes.FakeKernel(D.addresses, D.routes),
                  fakes.FakeFrr({N4, N4B, AGGREGATE}))
        report = self._run(aggregates=(AGGREGATE, N6))
        self.assertEqual([], self._writes())
        self.assertEqual(['%s: covered by %s' % (N6, AGGREGATE)],
                         report.covered)
        self.assertEqual(1, len(report.problems))
        self.assertNotIn('not announced', report.problems[0])

    def test_aggregate_missing_before_there_is_nb_data(self):
        self._use(fakes.FakeKernel(), fakes.FakeFrr())
        report = self._run(None, nb_synced=False, aggregates=(AGGREGATE,))
        self.assertEqual(1, len(report.problems))
        self.assertIn('may be unannounced until there is data of the OVN NB '
                      'database', report.problems[0])
        report = self._run(nb_synced=False, aggregates=(AGGREGATE,))
        self.assertIn(('add_network', N6), self._writes())
        self.assertNotIn('may be unannounced', ''.join(report.problems))

    def test_aggregate_missing_while_the_state_cannot_be_saved(self):
        self._use(*today())
        self._run(at=0, aggregates=(AGGREGATE,))
        with mock.patch.object(self.st, 'save', side_effect=OSError('full')):
            self._run(at=60, aggregates=(AGGREGATE,))
            self.f.all_networks.discard(AGGREGATE)
            report = self._run(at=75, aggregates=(AGGREGATE,))
        self.assertEqual([], self._writes())
        self._assert_mentions('may be unannounced until the state file can '
                              'be saved', report.problems)

    def _assert_covered_time_starts_over(self, **args):
        """Interrupt the coverage in runs that do not evaluate the guards."""
        for restart in (False, True):
            for failing in (False, True):
                with self.subTest(restart=restart, failing=failing):
                    self._use(fakes.FakeKernel(), fakes.FakeFrr())
                    self.t = 0
                    self._converge()
                    self.f.all_networks.add(AGGREGATE)
                    self._run(at=0, aggregates=(AGGREGATE,))
                    self.assertEqual({repr(N6): 0}, self.st.missing_since)
                    self.f.down = failing
                    if not failing:
                        self.f.all_networks.discard(AGGREGATE)
                    for t in range(15, 151, 15):
                        self._run(**{'at': t, 'kinds': ANNOUNCEMENTS,
                                     'aggregates': (AGGREGATE,), **args})
                    self.assertEqual({}, self.st.missing_since)
                    self.f.down = False
                    self.f.all_networks.add(AGGREGATE)
                    if restart:
                        self._restart()
                    self._run(at=165, aggregates=(AGGREGATE,))
                    self._run(at=194, aggregates=(AGGREGATE,))
                    self.assertEqual([], self._writes())
                    self._run(at=195, aggregates=(AGGREGATE,))
                    self.assertEqual([('del_network', N6)], self._writes())

    def test_covered_time_starts_over_without_nb(self):
        self._assert_covered_time_starts_over(nb_synced=False)

    def test_covered_time_starts_over_without_nb_data(self):
        self._assert_covered_time_starts_over(desired=None, nb_synced=False)

    def test_covered_time_starts_over_in_observe(self):
        self._assert_covered_time_starts_over(enforce=False)

    def test_covered_time_starts_over_when_the_list_was_emptied(self):
        self._converge()
        self.f.all_networks.add(AGGREGATE)
        self._run(at=0, aggregates=(AGGREGATE,))
        self._run(at=15, nb_synced=False)
        self._run(at=30, aggregates=(AGGREGATE,))
        self.assertEqual([], self._writes())
        self.assertEqual({repr(N6): 30}, self.st.missing_since)

    def test_covered_time_goes_on_while_covered(self):
        for args in ({'nb_synced': False}, {'enforce': False},
                     {'desired': None, 'nb_synced': False}):
            with self.subTest(args=args):
                self._use(fakes.FakeKernel(), fakes.FakeFrr())
                self.t = 0
                self._converge()
                self.f.all_networks.add(AGGREGATE)
                self._run(at=0, aggregates=(AGGREGATE,))
                self._run(at=15, aggregates=(AGGREGATE,), **args)
                self._run(at=30, aggregates=(AGGREGATE,))
                self.assertEqual([('del_network', N6)], self._writes())

    def test_undesired_announcement_keeps_its_time_with_aggregates(self):
        gone = without(D, N4)
        for args in ({'nb_synced': False}, {'enforce': False}):
            for down in (False, True):
                with self.subTest(args=args, down=down):
                    self._use(fakes.FakeKernel(), fakes.FakeFrr())
                    self.t = 0
                    self._converge()
                    self._run(gone, at=0, aggregates=(AGGREGATE,))
                    self.f.down = down
                    self._run(gone, at=15, kinds=ANNOUNCEMENTS,
                              aggregates=(AGGREGATE,), **args)
                    self.assertEqual({repr(N4): 0}, self.st.missing_since)

    def test_covered_is_only_reported_by_runs_that_list_frr(self):
        logging.disable(logging.NOTSET)
        self._use(*today())
        entry = '%s: covered by %s' % (N6, AGGREGATE)
        args = {'aggregates': (AGGREGATE,)}
        with self.assertLogs('ovn_evpn_offramp.reconciler', 'INFO') as logs:
            for t in (0, 60):
                self.assertEqual([entry], self._run(at=t, **args).covered)
        self.assertEqual(1, len(logs.output), logs.output)
        report = self._run(at=75, kinds=ANNOUNCEMENTS, **args)
        self.assertEqual([entry], report.covered)
        full = report.desired
        report = self._run(at=90, kinds=DEVICE_KINDS, **args)
        self.assertEqual(([], full), (report.covered, report.desired))
        # That of the last full run is still there.
        self.assertEqual([entry], self.st.report['covered'])
        self.f.down = True
        report = self._run(at=120, **args)
        self.assertEqual(([], full), (report.covered, report.desired))
        self.assertEqual(sorted(D.announcements), full['announcements'])

    def test_own_announcement_goes_when_an_aggregate_appears(self):
        self._converge()
        self._run(at=90, aggregates=(AGGREGATE,))
        self.f.all_networks.add(AGGREGATE)
        report = self._run(at=100, aggregates=(AGGREGATE,))
        self.assertEqual(1, len(report.held))
        self.assertIn(N6, report.held[0])
        self._run(at=129, kinds=ANNOUNCEMENTS, aggregates=(AGGREGATE,))
        # A run for the kernel neither deletes it nor restarts the timer.
        self._run(at=130, kinds=DEVICE_KINDS, aggregates=(AGGREGATE,))
        self.assertEqual([], self._writes())
        report = self._run(at=130, kinds=ANNOUNCEMENTS,
                           aggregates=(AGGREGATE,))
        self.assertEqual([('del_network', N6)], self._writes())
        self.assertEqual([N6], report.deleted)
        self.assertEqual({N4, N4B}, self.st.announcements)

    def test_covered_announcements_go_through_the_bulk_guard(self):
        self._converge()
        self.f.all_networks |= set(WIDE)
        report = self._run_through(D, 0, 629, aggregates=WIDE)
        self.assertEqual(3, len(report.refused))
        self.assertEqual([], self._writes())
        report = self._run(at=630, aggregates=WIDE)
        self.assertEqual(sorted(D.announcements), report.deleted)
        self.assertEqual(set(WIDE), self.f.all_networks)
        self.assertEqual(D.addresses | D.routes, self._owned())

    def test_covered_announcement_still_there_after_its_removal(self):
        self._converge()
        self.f.all_networks.add(AGGREGATE)
        self._run(at=0, aggregates=(AGGREGATE,))
        with mock.patch.object(self.f, 'del_network'):
            report = self._run(at=30, aggregates=(AGGREGATE,))
        self._assert_mentions('still present after delete', report.errors)
        self.assertIn(N6, self.st.announcements)

    def test_covered_announcement_is_left_to_a_person(self):
        self._converge()
        self.f.all_networks.add(AGGREGATE)
        args = {'aggregates': (AGGREGATE,), 'automatic_removal': ('routes',)}
        report = self._run_through(D, 0, 1200, **args)
        self.assertEqual([], self._writes())
        self.assertEqual(1, len(report.manual))
        self.assertIn(N6, report.manual[0])
        self.assertIn(N6, self.st.announcements)

    def test_observe_reports_an_own_announcement_that_is_covered(self):
        self._converge()
        self.f.all_networks.add(AGGREGATE)
        report = self._run(enforce=False, aggregates=(AGGREGATE,))
        self.assertEqual(([N6], []), (report.would_delete, report.would_add))
        self.assertEqual([], self._writes())

    def test_pool_is_announced_when_its_aggregate_disappears(self):
        self._use(*today())
        self._run(at=0, aggregates=TODAY)
        self.f.all_networks.discard(AGGREGATE)
        report = self._run(at=15, kinds=ANNOUNCEMENTS, aggregates=TODAY)
        self.assertEqual([('add_network', N6)], self._writes())
        self.assertEqual({N6}, self._owned())
        self._assert_mentions(AGGREGATE, report.problems)

    def test_hold_time_starts_over_when_an_aggregate_was_gone(self):
        self._converge()
        self.f.all_networks.add(AGGREGATE)
        self._run(at=0, aggregates=(AGGREGATE,))
        self.f.all_networks.discard(AGGREGATE)
        self._run(at=15, aggregates=(AGGREGATE,))
        self.assertEqual({}, self.st.missing_since)
        self.f.all_networks.add(AGGREGATE)
        self._run(at=30, aggregates=(AGGREGATE,))
        self._run(at=59, aggregates=(AGGREGATE,))
        self.assertEqual([], self._writes())
        self._run(at=60, aggregates=(AGGREGATE,))
        self.assertEqual([('del_network', N6)], self._writes())

    def test_uncovered_pool_without_its_gateway_is_not_announced(self):
        self._use(fakes.FakeKernel(D.addresses - {A6}, D.routes),
                  fakes.FakeFrr({N4, N4B}))
        self.k.fail_writes = {'add_address'}
        report = self._run(aggregates=(AGGREGATE,))
        self.assertEqual([], self.f.writes)
        self._assert_mentions(N6, report.held)
        # Covered, there is nothing to hold.
        self.f.all_networks.add(AGGREGATE)
        report = self._run(aggregates=(AGGREGATE,))
        self.assertEqual([], self.f.writes + report.held)

    def test_nothing_is_concluded_about_aggregates_without_a_listing(self):
        for covered in (False, True):
            with self.subTest(covered=covered):
                self._use(fakes.FakeKernel(), fakes.FakeFrr())
                self.t = 0
                self._converge()
                if covered:
                    self.f.all_networks.add(AGGREGATE)
                self._run(at=0, aggregates=(AGGREGATE,))
                self.f.down = True
                for t in range(15, 901, 15):
                    report = self._run(at=t, aggregates=(AGGREGATE,),
                                       kinds=ANNOUNCEMENTS)
                    self.assertEqual([], report.problems + report.refused +
                                     report.held)
                    self.assertEqual(1, len(report.errors))
                self.assertEqual([], self._writes())
                self.assertIn(N6, self.st.announcements)
                # The outage does not count as time of being covered.
                self.f.down = False
                self._run(at=915, aggregates=(AGGREGATE,))
                self._run(at=944, aggregates=(AGGREGATE,))
                self.assertEqual([], self._writes())
                self._run(at=945, aggregates=(AGGREGATE,))
                self.assertEqual([('del_network', N6)] if covered else [],
                                 self._writes())

    def test_covered_announcement_is_not_restored(self):
        self._converge()
        self.f.all_networks = set(WIDE)
        self._restart()
        self._run(None, nb_synced=False, aggregates=WIDE)
        self.assertEqual([], self._writes())
        # The statement is gone: now it is.
        self.f.all_networks.discard(AGGREGATE)
        self._run(None, nb_synced=False, aggregates=WIDE)
        self.assertEqual([('add_network', N6)], self._writes())

    def test_report_of_uncovered_routes_does_not_depend_on_the_list(self):
        for aggregates in ((), (AGGREGATE,)):
            for networks, count in (({N4, N4B, AGGREGATE}, 0),
                                    ({N4, N4B}, 2)):
                with self.subTest(aggregates=aggregates, networks=networks):
                    self._use(fakes.FakeKernel(D.addresses, D.routes),
                              fakes.FakeFrr(networks))
                    report = self._run(aggregates=aggregates)
                    self.assertEqual(count, len(
                        [problem for problem in report.problems
                         if 'no BGP announcement covers' in problem]))

    def test_foreign_statement_for_the_same_prefix_wins(self):
        self._use(fakes.FakeKernel(), fakes.FakeFrr({N4, N6}))
        self._run()
        self.assertEqual([('add_network', N4B)], self.f.writes)
        self.assertEqual({N4B}, self.st.announcements)
        self._run_through(NOTHING, 60, 690)
        self.assertEqual({N4, N6}, self.f.all_networks)

    def test_announcement_gone_just_before_its_removal_is_no_error(self):
        self._converge()
        self._run(without(D, N6), at=100)
        delete = self.f.del_network

        def vanish_first(prefix):
            self.f.all_networks.discard(prefix)
            delete(prefix)

        with mock.patch.object(self.f, 'del_network', vanish_first):
            report = self._run(without(D, N6), at=130)
        self.assertEqual([], report.errors)
        self.assertEqual([N6], report.deleted)
        self.assertEqual({N4, N4B}, self.st.announcements)

    def test_preexisting_identical_object_is_not_owned(self):
        self._use(fakes.FakeKernel({A4}, {R1}), fakes.FakeFrr({N4}))
        self._run()
        self.assertEqual(5, len(self._writes()))
        self.assertEqual(
            (D.addresses | D.routes | D.announcements) - {A4, R1, N4},
            self._owned())

    def test_object_appearing_between_listing_and_add_is_not_owned(self):
        for obj in (A4, R1):
            with self.subTest(obj=obj):
                self._use(fakes.FakeKernel(), fakes.FakeFrr())
                self.k.appearing = {obj}
                report = self._run(at=0)
                self.assertEqual([], report.errors + report.conflicts)
                self.assertNotIn(repr(obj), report.added)
                self.assertEqual(7, len(self._owned()))
                self.assertNotIn(obj, self._owned())
                self._clear_writes()
                report = self._run_until_persistent(without(D, obj))
                self.assertEqual([], self._writes() + report.held)

    def test_next_hop_changed_by_somebody_else_is_not_owned(self):
        self._converge()
        new = dataclasses.replace(R1, via=OTHER_VIA)
        self.k.appearing = {new}
        report = self._run(dataclasses.replace(D, routes=frozenset({new, R2})))
        self.assertEqual([('replace_route', new)], self._writes())
        self.assertEqual([], report.added + report.conflicts + report.held)
        # Ours was replaced: it must not be restored later either.
        self.assertEqual({R2}, self.st.routes)

    def test_route_exists_is_conflict_and_not_owned(self):
        # On a device the agent does not look at.
        foreign = dataclasses.replace(R1, device='eth9')
        self._use(fakes.FakeKernel(routes={foreign}), fakes.FakeFrr())
        report = self._run()
        self.assertEqual({R2}, self.st.routes)
        self.assertEqual({foreign, R2}, self.k.all_routes)
        self.assertEqual(1, len(report.conflicts))
        self.assertIn(R1.dst, report.conflicts[0])
        self.assertEqual([], report.errors)
        self.assertEqual([('add_route', R1), ('add_route', R2)],
                         self.k.writes[-2:])

    def test_foreign_route_same_dst_other_nexthop_is_conflict(self):
        k, f = today()
        foreign = dataclasses.replace(R1, via=OTHER_VIA)
        k.all_routes = {foreign, R2}
        f.all_networks.add(N6)
        self._use(k, f)
        report = self._run()
        self.assertEqual([], self._writes())
        self.assertEqual(1, len(report.conflicts))
        self.assertIn(R1.dst, report.conflicts[0])
        self.assertEqual(set(), self._owned())

    def test_route_nexthop_change_replaces_owned_route(self):
        self._converge()
        new = dataclasses.replace(R1, via=OTHER_VIA)
        self._run(dataclasses.replace(D, routes=frozenset({new, R2})))
        self.assertEqual([('replace_route', new)], self._writes())
        self.assertEqual({new, R2}, self.st.routes)
        self.assertEqual({new, R2}, self.k.all_routes)

    def test_refused_replace_is_conflict_and_keeps_ownership(self):
        self._converge()
        # Somebody took the route over.
        self.k.owned_proto.discard(R1)
        new = dataclasses.replace(R1, via=OTHER_VIA)
        report = self._run(
            dataclasses.replace(D, routes=frozenset({new, R2})))
        self._assert_mentions(R1.dst, report.conflicts)
        self.assertEqual({R1, R2}, self.st.routes)
        self.assertEqual({R1, R2}, self.k.all_routes)

    def test_nexthop_change_of_lost_route_leaves_one_owner(self):
        # Else a restart without NB data could bring the old next hop back.
        self._converge()
        self.k.wipe()
        new = dataclasses.replace(R1, via=OTHER_VIA)
        self._run(dataclasses.replace(D, routes=frozenset({new, R2})))
        self.assertEqual({new, R2}, self.st.routes)
        self._clear_writes()
        report = self._run(None, nb_synced=False)
        self.assertEqual([], self._writes() + report.conflicts)

    # Backends

    def test_every_kind_needs_a_backend_that_serves_it(self):
        good = fakes.mapping(self.k, self.f)
        for kind in base.KINDS:
            missing = {k: b for k, b in good.items() if k != kind}
            wrong = {**good, kind: self.k if kind == 'announcements'
                     else self.f}
            for backends in (missing, wrong):
                with self.subTest(kind=kind, backends=backends), \
                        self.assertRaisesRegex(ValueError, kind):
                    reconciler.Reconciler(backends, self.st)

    def test_devices_are_listed_one_by_one(self):
        for kind in ('addresses', 'routes'):
            k = fakes.FakeKernel(capabilities=base.Capabilities(
                scoped=self.k.kinds - {kind}))
            with self.subTest(kind=kind), \
                    self.assertRaisesRegex(ValueError, kind):
                reconciler.Reconciler(fakes.mapping(k, self.f), self.st)

    def test_announcements_are_not_listed_per_device(self):
        self.f.capabilities = base.Capabilities(scoped=self.f.kinds)
        self.assertRaisesRegex(
            ValueError, 'the frr backend lists announcements per device',
            reconciler.Reconciler, fakes.mapping(self.k, self.f), self.st)

    def test_a_run_is_one_batch_of_each_backend(self):
        events = []
        for backend in (self.k, self.f):
            @contextlib.contextmanager
            def batch(name=backend.name):
                events.append('enter ' + name)
                try:
                    yield
                finally:
                    events.append('leave ' + name)
            backend.batch = batch
        expected = ['enter kernel', 'enter frr', 'leave frr', 'leave kernel']
        self._run()
        self.assertEqual(expected, events)
        events.clear()
        with mock.patch.object(self.k, 'routes', side_effect=RuntimeError):
            self.assertRaises(RuntimeError, self._run)
        self.assertEqual(expected, events)

    def test_no_or_unknown_kinds_are_refused(self):
        for kinds in (frozenset(), {'routes', 'bridges'}):
            with self.subTest(kinds=kinds):
                self.assertRaises(ValueError, self._run, kinds=kinds)
        self.assertEqual([], self._writes())
        self.assertFalse(os.path.exists(self.path))

    def test_list_errors_name_the_backend(self):
        self.k.fail_devices = {DEVICE}
        self.f.down = True
        self.assertEqual(['frr: frr is down',
                          'kernel: %s: no such device' % DEVICE],
                         self._run().errors)
        self.k.fail_devices = set()
        with mock.patch.object(self.k, 'routes',
                               side_effect=kernel.KernelError('boom')):
            report = self._run()
        self.assertEqual(['frr: frr is down', 'kernel: boom'], report.errors)
        self.assertEqual(D.addresses, self._owned())

    # Restoring

    def test_owned_object_readded_when_removed_externally(self):
        self._converge()
        self.k.wipe()
        self._run()
        self.assertEqual(['add_address'] * 3 + ['add_route'] * 2,
                         self._names())
        self.assertEqual(8, len(self._owned()))

    def test_owned_announcement_readded_after_frr_restart(self):
        self._converge()
        self.f.all_networks.clear()
        self._run(kinds=ANNOUNCEMENTS)
        self.assertEqual(D.announcements, self.f.all_networks)
        self.assertEqual(D.announcements, self.st.announcements)

    def test_desired_none_only_restores_owned(self):
        self.st.routes = {R1}
        for synced in (False, True):
            with self.subTest(nb_synced=synced):
                self.k.wipe()
                self._clear_writes()
                report = self._run(None, nb_synced=synced, at=self.t + 3600)
                self.assertEqual([('add_route', R1)], self._writes())
                self.assertEqual({R1}, self._owned())
                self.assertEqual({}, self.st.missing_since)
                self.assertIsNone(report.desired)

    # Deleting

    def test_foreign_objects_never_deleted(self):
        self._use(*today())
        for t in (0, 31, 1000):
            self._run(NOTHING, at=t)
        self.assertEqual([], self._writes())

    def test_no_delete_while_nb_unsynced(self):
        self._converge()
        for t in (0, 3600):
            report = self._run(without(D, R1), at=t, nb_synced=False)
            self.assertEqual([], self._writes() + report.deleted)
        self.assertIn(R1, self.st.routes)
        self.assertEqual({}, self.st.missing_since)

    def test_delete_waits_for_hold_time(self):
        self._converge()
        desired = without(D, R1)
        for t in (0, 29):
            report = self._run(desired, at=t)
            self._assert_mentions(repr(R1), report.held)
            self.assertEqual([], self._writes())
        report = self._run(desired, at=31)
        self.assertEqual([('del_route', R1)], self._writes())
        self.assertEqual([repr(R1)], report.deleted)
        self.assertEqual([], report.held)
        self.assertEqual({R2}, self.st.routes)
        self.assertEqual({}, self.st.missing_since)

    def test_reappearing_object_resets_hold(self):
        self._converge()
        desired = without(D, R1)
        self._run(desired, at=0)
        self._run(D, at=20)
        self._run(desired, at=25)
        report = self._run(desired, at=40)
        self.assertEqual([], self._writes())
        self._assert_mentions(repr(R1), report.held)

    def test_bulk_delete_refused_then_executed_after_persist(self):
        self._converge()
        self._run(NOTHING, at=0)
        for start, end in ((31, 600), (601, 629)):
            report = self._run_through(NOTHING, start, end)
            self.assertEqual(8, len(report.refused))
            self.assertEqual([], self._writes())
        report = self._run(NOTHING, at=31 + 600)
        self.assertEqual([], report.refused)
        self.assertEqual(8, len(report.deleted))
        self.assertEqual(set(), self._owned())
        self.assertEqual(set(), self.k.all_addresses | self.k.all_routes |
                         self.f.all_networks)

    def _own_more_routes(self):
        """Let the agent own five routes and have no other kind complete."""
        more = {model.Route('2001:db8:%d::/64' % i, OTHER_VIA, DEVICE)
                for i in range(3)}
        desired = dataclasses.replace(D, routes=D.routes | more)
        self._use(fakes.FakeKernel(D.addresses), fakes.FakeFrr())
        self._run(desired)
        self.assertEqual(8, len(self._owned()))
        self._clear_writes()
        return desired

    def test_small_bulk_allowed(self):
        desired = without(self._own_more_routes(), R1, R2, N6)
        self._run(desired, at=0)
        report = self._run(desired, at=31)
        self.assertEqual(3, len(report.deleted))
        self.assertEqual([], report.refused)

    def _assert_refused_until_persistent(self, desired, *objects):
        """Check that these deletes are only done after the bulk time."""
        texts = sorted(o if isinstance(o, str) else repr(o) for o in objects)
        self._run(desired, at=0)
        for start, end in ((31, 600), (601, 629)):
            report = self._run_through(desired, start, end)
            self.assertEqual(len(texts), len(report.refused))
            for text in texts:
                self._assert_mentions(text, report.refused)
            self.assertEqual([], [n for n in self._names() if 'del' in n])
        self.assertEqual(texts, self._run(desired, at=631).deleted)

    def test_the_last_few_objects_are_bulk(self):
        # A synchronised snapshot without any router.
        self._use(fakes.FakeKernel({A6}), fakes.FakeFrr({N4, N4B, N6}))
        self._run(without(D, R2))
        self.assertEqual(3, len(self._owned()))
        self._clear_writes()
        self._assert_refused_until_persistent(
            NOTHING, R1, *(D.addresses - {A6}))

    def test_all_addresses_are_bulk(self):
        # The routes and announcements are there, only the gateways are not.
        self._use(fakes.FakeKernel(), fakes.FakeFrr({N4, N4B, N6}))
        self._run()
        self.assertEqual(5, len(self._owned()))
        self._clear_writes()
        self._assert_refused_until_persistent(
            without(D, *D.addresses), *D.addresses)

    def _assert_later_objects_wait_in_full(self, later, *, left=()):
        """Let A4 be unwanted from 0 on, and everything from later on.

        :param left: what is still owned after the bulk delete.
        """
        self._converge()
        others = self._owned() - {A4}
        end = later + 630
        for t in range(0, end, 15):
            self._run(NOTHING if t >= later else without(D, A4), at=t)
            self.assertLessEqual(others, self._owned(), t)
        self._run(NOTHING, at=end)
        self.assertEqual(set(left), self._owned())

    def test_bad_data_while_an_address_waits(self):
        self._assert_later_objects_wait_in_full(405)

    def test_bad_data_just_before_an_address_is_deleted(self):
        self._assert_later_objects_wait_in_full(615)

    def test_bad_data_while_an_address_cannot_be_deleted(self):
        self.k.fail_writes = {'del_address'}
        self._assert_later_objects_wait_in_full(1200, left=D.addresses)

    def test_one_address_is_bulk(self):
        self._converge()
        self._assert_refused_until_persistent(without(D, A4), A4)

    def test_all_of_a_kind_is_bulk(self):
        for objects in (D.routes, D.announcements):
            with self.subTest(objects=objects):
                self._use(fakes.FakeKernel(), fakes.FakeFrr())
                self._run(at=0)
                self._clear_writes()
                self._assert_refused_until_persistent(
                    without(D, *objects), *objects)

    def test_one_of_several_routes_is_no_bulk(self):
        self._converge()
        self._run(without(D, R1), at=0)
        report = self._run(without(D, R1), at=31)
        self.assertEqual([repr(R1)], report.deleted)

    def test_bulk_counter_resets_when_condition_clears(self):
        self._converge()
        self._run(NOTHING, at=0)
        self._run(NOTHING, at=31)
        self._run_through(D, 90, 300)
        self._run(NOTHING, at=310)
        report = self._run_through(NOTHING, 341, 939)
        self.assertEqual(8, len(report.refused))
        self.assertEqual([], self._writes())

    def test_partial_run_does_not_get_around_bulk_guard(self):
        self._converge()
        for t in (0, 15, 30, 45, 60):
            report = self._run(NOTHING, at=t, kinds=None if t % 60 == 0
                               else ANNOUNCEMENTS)
            self.assertEqual([], self._writes())
        self.assertEqual(8, len(report.refused))

    def test_frr_failure_does_not_get_around_bulk_guard(self):
        self.st.announcements = {N4, N4B, N6}
        self.st.routes = {R1, R2}
        self.k.all_routes = {R1, R2}
        self.k.owned_proto = {R1, R2}
        self.f.down = True
        for t in (0, 31):
            report = self._run(NOTHING, at=t)
        self.assertEqual([], self._writes())
        self.assertEqual(5, len(report.refused))

    def test_delete_order_is_announcements_routes_addresses(self):
        self._converge()
        writes = self.k.writes = self.f.writes = []
        self._run_until_persistent(without(D, A4, R1, N4))
        self.assertEqual([('del_network', N4), ('del_route', R1),
                          ('del_address', A4)], writes)

    def test_adds_come_before_deletes(self):
        self._converge()
        desired = without(D, R1)
        self._run(desired, at=0)
        self.k.all_routes.discard(R2)
        self.k.owned_proto.discard(R2)
        self._run(desired, at=31)
        self.assertEqual([('add_route', R2), ('del_route', R1)],
                         self._writes())

    def test_delete_not_confirmed_keeps_ownership_and_reports(self):
        self._converge()
        # No longer ours for the kernel, so del_route leaves it alone.
        self.k.owned_proto.discard(R1)
        self._run(without(D, R1), at=0)
        report = self._run(without(D, R1), at=31)
        self.assertEqual([('del_route', R1)], self._writes())
        self.assertEqual([], report.deleted)
        self.assertEqual(1, len(report.errors))
        self.assertIn(repr(R1), report.errors[0])
        self.assertIn('still present after delete', report.errors[0])
        self.assertIn(R1, self.st.routes)

    def test_delete_that_cannot_be_checked_keeps_ownership(self):
        self._converge()
        self._run(without(D, N4), at=0)
        with mock.patch.object(self.f, 'networks', side_effect=[
                set(D.announcements), frr.FrrError('gone')]):
            report = self._run(without(D, N4), at=31)
        self.assertEqual([], report.deleted)
        self.assertEqual(1, len(report.errors))
        self.assertIn(N4, report.errors[0])
        self.assertIn('cannot check', report.errors[0])
        self.assertIn(N4, self.st.announcements)

    def test_refused_address_delete_keeps_ownership(self):
        self._converge()
        self.k.fail_writes = {'del_address'}
        report = self._run_until_persistent(without(D, A4))
        self.assertEqual([], report.deleted)
        self.assertEqual(1, len(report.errors))
        self.assertIn(repr(A4), report.errors[0])
        self.assertIn(A4, self.st.addresses)
        self.k.fail_writes = set()
        self.assertEqual([repr(A4)], self._run(without(D, A4), at=690).deleted)

    def test_unwanted_object_already_gone_is_forgotten_after_hold(self):
        self._converge()
        self.k.all_routes.discard(R1)
        self._run(without(D, R1), at=0)
        self.assertIn(R1, self.st.routes)
        report = self._run(without(D, R1), at=31)
        self.assertEqual([], self._writes() + report.deleted)
        self.assertEqual({R2}, self.st.routes)

    def test_object_on_unconfigured_device_left_alone(self):
        self._converge()
        for t in (0, 31):
            report = self._run(without(D, *D.addresses, *D.routes, N4), at=t,
                               devices={'br-other'})
        # They do not count as deletes for the bulk guard either.
        self.assertEqual(['del_network'], self._names())
        self.assertEqual({}, self.st.missing_since)
        self.assertEqual(D.addresses, self.st.addresses)
        self.assertEqual(D.routes, self.st.routes)
        self._assert_mentions(repr(A4), report.problems)

    def test_bulk_hold_time_can_be_set(self):
        for bulk_hold_time in (0, 90, 1800):
            with self.subTest(bulk_hold_time=bulk_hold_time):
                self.t = 0
                self._use(fakes.FakeKernel(), fakes.FakeFrr())
                self._converge()
                end = 30 + bulk_hold_time
                report = self._run_through(NOTHING, 0, end - 1,
                                           bulk_hold_time=bulk_hold_time)
                self.assertEqual([], self._writes())
                if bulk_hold_time:
                    self.assertEqual(8, len(report.refused))
                    self._assert_mentions('after %d s' % bulk_hold_time,
                                          report.refused)
                else:
                    self.assertEqual(8, len(report.held))
                report = self._run(NOTHING, at=end,
                                   bulk_hold_time=bulk_hold_time)
                self.assertEqual([], report.refused)
                self.assertEqual(8, len(report.deleted))

    def test_refusal_shows_the_default_bulk_hold_time(self):
        self._converge()
        self._run(NOTHING, at=0)
        self._assert_mentions('after 600 s',
                              self._run(NOTHING, at=31).refused)

    # Kinds that are only removed by hand

    def _manual(self, *objects):
        return sorted('%s: unwanted, to be removed by hand '
                      '(automatic_removal)'
                      % (o if isinstance(o, str) else repr(o))
                      for o in objects)

    def test_kind_left_out_is_never_removed(self):
        for listed in VALID_REMOVAL[:-1]:
            with self.subTest(listed=listed):
                self.t = 0
                self._use(fakes.FakeKernel(), fakes.FakeFrr())
                self._converge()
                kept = {obj for kind in set(base.KINDS) - set(listed)
                        for obj in getattr(D, kind)}
                for t in range(0, 86401, 60):
                    report = self._run(NOTHING, at=t,
                                       automatic_removal=listed)
                    self.assertLessEqual(kept, self._owned())
                    if t >= 30:
                        self.assertEqual(self._manual(*kept), report.manual)
                    else:
                        self.assertEqual([], report.manual)
                        self.assertEqual(8, len(report.held))
                    self.assertEqual(
                        8 - len(kept) if 30 <= t < 630 else 0,
                        len(report.refused))
                self.assertEqual(kept, self._owned())
                self.assertEqual({repr(obj): 0 for obj in kept},
                                 self.st.missing_since)
                self.assertEqual(8 - len(kept), len(self._writes()))

    def test_addresses_cannot_be_listed_without_what_goes_before(self):
        for kinds in INVALID_REMOVAL:
            with self.subTest(kinds=kinds):
                self.assertRaisesRegex(ValueError, 'addresses', self._run,
                                       automatic_removal=kinds)
        self.assertEqual([], self._writes())

    def test_nothing_is_removed_if_no_kind_is_listed(self):
        self._converge()
        for t in range(0, 7201, 60):
            report = self._run(NOTHING, at=t, automatic_removal=())
        self.assertEqual(8, len(report.manual))
        self.assertEqual([], self._writes() + report.refused)
        self.assertEqual(8, len(self._owned()))

    def test_held_line_does_not_announce_a_delete_by_the_agent(self):
        self._converge()
        report = self._run(without(D, A4, R1), at=0,
                           automatic_removal={'routes'})
        held = {line.split(': ')[0]: line for line in report.held}
        self.assertNotIn('deleted', held[repr(A4)])
        self.assertIn('by hand', held[repr(A4)])
        self.assertIn('deleted after 30 s', held[repr(R1)])

    def test_held_line_gives_both_times_and_does_not_predict(self):
        self._converge()
        line = ('%r: not wanted any more, deleted after 30 s, or after 630 s '
                'if it is part of a bulk removal then')
        self._run(without(D, R1), at=100)
        # Both are unwanted, but the route is due alone.
        report = self._run(without(D, R1, A4), at=120)
        self.assertEqual(sorted([line % R1, line % A4]), report.held)
        report = self._run(without(D, R1, A4), at=130)
        self.assertEqual([repr(R1)], report.deleted)
        self.assertEqual([line % A4], report.held)
        report = self._run(without(D, R1, A4), at=150)
        self._assert_mentions(repr(A4), report.refused)

    def test_held_line_without_a_bulk_hold_time(self):
        self._converge()
        report = self._run(without(D, R1), bulk_hold_time=0, hold_time=5)
        self.assertEqual(['%r: not wanted any more, deleted after 5 s' % R1],
                         report.held)

    def test_manual_entry_is_logged_once_per_kind_of_run(self):
        """A full and a partial run each log an entry when it is new to them.

        The runs for the announcements do not report the addresses.
        """
        for obj, count in ((A4, 1), (N4, 2)):
            with self.subTest(obj=obj):
                logging.disable(logging.CRITICAL)
                self.t = 0
                self._use(fakes.FakeKernel(), fakes.FakeFrr())
                self._converge()
                logging.disable(logging.NOTSET)
                with self.assertLogs(reconciler.LOG, 'WARNING') as logs:
                    for t in range(0, 601, 15):
                        self._run(without(D, obj), at=t,
                                  kinds=None if t % 60 == 0
                                  else ANNOUNCEMENTS,
                                  automatic_removal={'routes'})
                manual = [line for line in logs.output if ':manual: ' in line]
                self.assertEqual(count, len(manual), logs.output)
                for line in manual:
                    self.assertIn(self._manual(obj)[0], line)

    def test_manual_address_makes_the_rest_of_its_pool_wait(self):
        pool = (A6, N6, R1)
        desired = without(D, *pool)
        for listed in (base.KINDS, {'routes', 'announcements'}):
            with self.subTest(listed=listed):
                self.t = 0
                self._use(fakes.FakeKernel(), fakes.FakeFrr())
                self._converge()
                going = [obj for obj in pool
                         if obj is not A6 or 'addresses' in listed]
                for t in range(0, 630, 15):
                    report = self._run(desired, at=t,
                                       kinds=None if t % 60 == 0
                                       else ANNOUNCEMENTS,
                                       automatic_removal=listed)
                    self.assertEqual([], self._writes(), t)
                    self.assertEqual(len(going) if t >= 30 else 0,
                                     len(report.refused))
                report = self._run(desired, at=630, automatic_removal=listed)
                self.assertEqual(
                    sorted(obj if obj is N6 else repr(obj) for obj in going),
                    report.deleted)
                self.assertEqual([] if A6 in going else self._manual(A6),
                                 report.manual)

    def test_manual_object_counts_as_bulk_for_a_limited_time(self):
        self._converge()
        listed = {'routes', 'announcements'}
        self._run_through(without(D, A4), 0, 659, automatic_removal=listed)
        desired = without(D, A4, R1)
        self._run(desired, at=660, automatic_removal=listed)
        report = self._run(desired, at=690, automatic_removal=listed)
        self.assertEqual([repr(R1)], report.deleted)
        self.assertEqual([], report.refused)
        self.assertEqual(self._manual(A4), report.manual)

    def test_manual_objects_count_for_the_size_of_a_bulk(self):
        desired = self._own_more_routes()
        gone = sorted(desired.routes, key=repr)[:3]
        desired = without(desired, *gone, N4, N6)
        # Five of eight, although neither kind would go as a whole.
        for t in (0, 31):
            report = self._run(desired, at=t, automatic_removal={'routes'})
        self.assertEqual(3, len(report.refused))
        self.assertEqual(2, len(report.manual))
        self.assertEqual([], self._writes())

    def test_manual_object_alone_is_not_refused(self):
        self._converge()
        for t in (0, 31):
            report = self._run(without(D, *D.addresses), at=t,
                               automatic_removal={'routes', 'announcements'})
        self.assertEqual([], report.refused)
        self.assertEqual(3, len(report.manual))

    def test_manual_objects_count_in_the_total(self):
        desired = without(self._own_more_routes(), *D.announcements)
        self._run_through(desired, 0, 659, automatic_removal={'routes'})
        # Four of eight are no bulk, four of five would be.
        gone = sorted(desired.routes, key=repr)[:4]
        desired = without(desired, *gone)
        for t in (660, 691):
            report = self._run(desired, at=t, automatic_removal={'routes'})
        self.assertEqual([], report.refused)
        self.assertEqual(sorted(map(repr, gone)), report.deleted)
        self.assertEqual(3, len(report.manual))

    def test_manual_objects_do_not_hide_or_delay_a_bulk(self):
        self._converge()
        listed = {'routes', 'announcements'}
        routes = without(D, *D.routes)
        report = self._run_through(routes, 0, 300, automatic_removal=listed)
        self.assertEqual(2, len(report.refused))
        # The addresses join later. The routes do not wait for them.
        report = self._run_through(without(routes, *D.addresses), 301, 629,
                                   automatic_removal=listed)
        self.assertEqual(2, len(report.refused))
        self._assert_mentions('(2 of 8)', report.refused)
        self.assertEqual([], self._writes())
        report = self._run(without(routes, *D.addresses), at=630,
                           automatic_removal=listed)
        self.assertEqual(sorted(map(repr, D.routes)), report.deleted)
        self.assertEqual(self._manual(*D.addresses), report.manual)

    def test_ownership_is_given_up_after_a_manual_removal(self):
        self._converge()
        listed = {'routes', 'announcements'}
        for t in (0, 31):
            report = self._run(without(D, A4), at=t, automatic_removal=listed)
        self.assertEqual(self._manual(A4), report.manual)
        self.k.all_addresses.discard(A4)
        # Until then it counts when other deletes are checked.
        report = self._run_through(without(D, A4), 60, 629,
                                   automatic_removal=listed)
        self.assertEqual([], report.manual)
        self.assertEqual(D.addresses, self.st.addresses)
        self.assertEqual({repr(A4): 0}, self.st.missing_since)
        report = self._run(without(D, A4), at=630, automatic_removal=listed)
        self.assertEqual([], report.manual + report.deleted + self._writes())
        self.assertEqual(D.addresses - {A4}, self.st.addresses)
        self.assertNotIn(repr(A4), self.st.missing_since)

    def test_announcement_unwanted_after_an_address_that_is_gone(self):
        # The address stops counting at 630; with the defaults it is 675.
        for listed, end in ((base.KINDS, 675),
                            ({'routes', 'announcements'}, 630)):
            for gone_at in (0, 60):
                with self.subTest(listed=listed, gone_at=gone_at):
                    self.t = 0
                    self._use(fakes.FakeKernel(), fakes.FakeFrr())
                    self._converge()
                    for t in range(0, end, 15):
                        if t == gone_at:
                            self.k.all_addresses.discard(A4)
                        gone = (A4, N4) if t >= 45 else (A4,)
                        self._run(without(D, *gone), at=t,
                                  automatic_removal=listed)
                        self.assertEqual([], self._writes(), t)
                    report = self._run(without(D, A4, N4), at=end,
                                       automatic_removal=listed)
                    self.assertEqual([N4], report.deleted)
                    self.assertNotIn(A4, self.st.addresses)

    def test_manual_address_already_gone_counts_for_bulk_guard(self):
        # Such as after "netplan apply" while the data is bad.
        self._converge()
        listed = {'routes', 'announcements'}
        desired = without(D, A4, N4)
        self._run(desired, at=0, automatic_removal=listed)
        self.k.all_addresses.discard(A4)
        report = self._run_through(desired, 31, 629, automatic_removal=listed)
        self.assertEqual([], self._writes() + report.manual)
        self.assertEqual(1, len(report.refused))
        self.assertIn(A4, self.st.addresses)
        report = self._run(desired, at=630, automatic_removal=listed)
        self.assertEqual([N4], report.deleted)
        self.assertNotIn(A4, self.st.addresses)

    def test_manual_object_that_cannot_be_listed_stays_owned(self):
        self._converge()
        listed = {'routes'}
        desired = without(D, N4)
        for t, down in ((0, False), (31, False), (60, True), (90, False)):
            self.f.down = down
            report = self._run(desired, at=t, automatic_removal=listed)
            self.assertEqual(self._manual(N4) if t else [], report.manual)
            self.assertEqual(D.announcements, self.st.announcements)
        self.assertEqual([], self._writes())

    def test_manual_object_wanted_again(self):
        self._converge()
        for t in (0, 31):
            self._run(without(D, A4), at=t, automatic_removal=())
        report = self._run(D, at=60, automatic_removal=())
        self.assertEqual([], report.manual + self._writes())
        self.assertEqual({}, self.st.missing_since)

    def test_kernel_runs_report_nothing_manual(self):
        self._converge()
        for t in (0, 31):
            self._run(NOTHING, at=t, automatic_removal=())
        timers = dict(self.st.missing_since)
        for kinds in ({'addresses'}, {'routes'}, DEVICE_KINDS):
            report = self._run(NOTHING, at=40, kinds=kinds,
                               automatic_removal=())
            self.assertEqual([], report.manual + report.held)
        self.assertEqual(timers, self.st.missing_since)
        self.assertEqual(31, self.st.guard_checked)
        self.assertEqual([], self._writes())

    def test_observe_reports_manual_apart_from_would_delete(self):
        self._converge()
        report = self._run(without(D, A4, R1), at=31, enforce=False,
                           automatic_removal={'routes', 'announcements'})
        self.assertEqual([repr(R1)], report.would_delete)
        self.assertEqual(self._manual(A4), report.manual)
        self.assertEqual([], self._writes())
        self.assertEqual({}, self.st.missing_since)

    def test_next_hop_changes_although_routes_are_left_out(self):
        new = dataclasses.replace(R1, via=OTHER_VIA)
        desired = dataclasses.replace(D, routes=frozenset({new, R2}))
        self._converge()
        report = self._run(desired, automatic_removal=())
        self.assertEqual([('replace_route', new)], self._writes())
        self.assertEqual([], report.manual + report.held)
        self.assertEqual({new, R2}, self.st.routes)

    def test_failed_next_hop_change_is_not_left_to_a_person(self):
        new = dataclasses.replace(R1, via=OTHER_VIA)
        desired = dataclasses.replace(D, routes=frozenset({new, R2}))
        self._converge()
        self.k.fail_writes = {'replace_route'}
        for t in (0, 31):
            report = self._run(desired, at=t, automatic_removal=())
        self.assertEqual([], report.manual)
        self._assert_mentions(repr(new), report.held)
        self.k.fail_writes = set()
        self._run(desired, at=60, automatic_removal=())
        self.assertEqual({new, R2}, self.k.all_routes)

    def test_route_moves_to_other_device_although_left_out(self):
        self._converge()
        new = dataclasses.replace(R1, device='br-new')
        desired = dataclasses.replace(D, routes=frozenset({new}))
        args = {'devices': {DEVICE, 'br-new'}, 'automatic_removal': ()}
        # With R2, which has no replacement, all routes are unwanted.
        report = self._run_through(desired, 0, 629, **args)
        self.assertEqual([], self._writes())
        self.assertEqual(1, len(report.refused))
        self._assert_mentions(repr(R1), report.refused)
        report = self._run(desired, at=630, **args)
        self.assertEqual([('del_route', R1), ('add_route', new)],
                         self._writes())
        self.assertEqual(self._manual(R2), report.manual)
        self.assertEqual({new, R2}, self.st.routes)

    def test_add_is_retried_after_a_move_that_failed(self):
        self._converge()
        new = dataclasses.replace(R1, device='br-new')
        desired = dataclasses.replace(D, routes=frozenset({new, R2}))
        args = {'devices': {DEVICE, 'br-new'}, 'automatic_removal': ()}
        self.k.fail_writes = {('add_route', new)}
        self._run(desired, at=0, **args)
        for t in (31, 60, 90):
            self._assert_mentions(repr(new),
                                  self._run(desired, at=t, **args).errors)
        self.k.fail_writes = set()
        report = self._run(desired, at=120, **args)
        self.assertEqual([repr(new)], report.added)

    def test_address_with_another_length_does_not_replace_a_manual_one(self):
        self._converge()
        new = model.Address(DEVICE, '100.64.0.1/16')
        desired = dataclasses.replace(
            D, addresses=D.addresses - {A4} | {new})
        report = self._run_through(desired, 0, 3600, automatic_removal=())
        self.assertEqual([('add_address', new)], self._writes())
        self.assertEqual(self._manual(A4), report.manual)

    # Networks claimed by more than one router

    def test_owned_routes_survive_a_covering_claim(self):
        self._converge()
        desired = claimed(COVERING)
        self.assertEqual(frozenset(), desired.routes)
        for t in range(0, 1801, 60):
            report = self._run(desired, at=t)
            self.assertEqual([], self._writes() + report.held +
                             report.refused + report.deleted)
            self.assertEqual({}, self.st.missing_since)
            self.assertEqual(2, len(report.contested))
            self._assert_mentions(repr(R1), report.contested)
            self._assert_mentions(repr(R2), report.contested)
            self._assert_mentions('r1 and r3', report.problems)
            self._assert_mentions('r2 and r3', report.problems)
        self.assertEqual({R1, R2}, self.k.all_routes)
        self.assertEqual({R1, R2}, self.st.routes)

        # The claim is gone: as if nothing had happened.
        report = self._run(D, at=1860)
        self.assertEqual([], self._writes() + report.contested)

    def test_contest_clears_a_running_hold(self):
        self._converge()
        self._run(without(D, R1), at=0)
        self._run(claimed(R1.dst), at=20)
        self.assertEqual({}, self.st.missing_since)
        report = self._run(without(D, R1), at=40)
        self.assertEqual([], self._writes())
        self._assert_mentions(repr(R1), report.held)

    def test_last_claimant_gets_the_route(self):
        self._converge()
        network = '2001:db8:ef28:2a00:2:2:1:0/113'
        new = model.Route(network, R3_VIA, DEVICE)
        self._run(claimed(network), at=0)
        alone = claimed(network, victim=False)
        self.assertEqual({new, R2}, alone.routes)
        report = self._run(alone, at=60)
        self.assertEqual([('add_route', new)], self._writes())
        self.assertEqual([], report.contested)
        self._assert_mentions(repr(R1), report.held)
        self._run(alone, at=91)
        self.assertEqual([('add_route', new), ('del_route', R1)],
                         self._writes())
        self.assertEqual({new, R2}, self.st.routes)

    def test_same_network_claimed_changes_no_next_hop(self):
        self._converge()
        for network in (R1.dst, COVERING):
            for t in (0, 31, 1000):
                self._run(claimed(network), at=t)
        # Contested, but no longer with the next hop that is installed.
        moved = dataclasses.replace(D, routes=frozenset({R2}), contested={
            dataclasses.replace(R1, via=via)
            for via in (OTHER_VIA, R3_VIA)})
        for t in (2000, 2031):
            report = self._run(moved, at=t)
            self.assertEqual(1, len(report.contested))
            self._assert_mentions(repr(R1), report.contested)
        self.assertEqual([], self._writes())
        # With the incumbent gone, the other one takes over.
        self._run(claimed(R1.dst, victim=False), at=2060)
        self.assertEqual(
            [('replace_route', dataclasses.replace(R1, via=R3_VIA))],
            self._writes())

    def test_contested_route_that_is_not_owned_is_never_added(self):
        for t in (0, 31, 1000):
            report = self._run(claimed(R1.dst), at=t)
            self.assertEqual([], report.contested)
        self.assertEqual({R2}, self.k.all_routes)
        self.assertEqual({R2}, self.st.routes)

    def test_owned_contested_route_is_restored(self):
        self._converge()
        self.k.wipe()
        self._run(claimed(COVERING))
        self.assertEqual({R1, R2}, self.k.all_routes)

    def test_contested_route_does_not_stop_other_deletes(self):
        self._converge()
        desired = without(claimed(R1.dst), N4)
        self._run(desired, at=0)
        self.assertEqual([N4], self._run(desired, at=31).deleted)
        self.assertEqual({R1, R2}, self.k.all_routes)

    def test_observe_reports_contested_without_writes(self):
        self._converge()
        for t in (0, 31):
            report = self._run(claimed(COVERING), at=t, enforce=False)
            self.assertEqual(2, len(report.contested))
            self.assertEqual([], report.would_delete + report.would_add)
        self.assertEqual([], self._writes())

    # Failures

    def test_missing_device_reported_and_retried(self):
        self.k.fail_devices = {DEVICE}
        report = self._run()
        self._assert_mentions(DEVICE, report.errors)
        self.assertEqual([], self.k.writes)
        self.assertEqual(set(), self._owned())
        self.assertEqual(['announcements'], list(report.actual))
        self.k.fail_devices = set()
        self.assertEqual([], self._run().errors)
        self.assertEqual(8, len(self._owned()))

    def test_device_vanishing_between_the_lists(self):
        self.k.all_addresses = {A4}
        with mock.patch.object(
                self.k, 'routes',
                side_effect=kernel.DeviceNotFound('no such device')):
            report = self._run()
        self.assertEqual(['kernel: no such device'], report.errors)
        self.assertEqual([], self.k.writes)
        self.assertNotIn('addresses', report.actual)
        # A pool is only announced if its address is known to be there.
        self.assertEqual({N4}, self._owned())

    def test_missing_device_keeps_ownership(self):
        self._converge()
        self.k.fail_devices = {DEVICE}
        for t in (0, 31):
            self._run(without(D, R1), at=t)
        self.assertEqual([], self._writes())
        self.assertEqual(8, len(self._owned()))

    def test_kernel_error_on_one_object_does_not_stop_others(self):
        self.k.fail_writes = {'add_address'}
        report = self._run()
        self.assertEqual(3, len(report.errors))
        self._assert_mentions(repr(A4), report.errors)
        self.assertEqual(D.routes, self._owned())

    # Pools without their gateway address

    def _assert_not_announced(self, report, *prefixes):
        self.assertEqual(len(prefixes), len(report.held))
        for prefix in prefixes:
            self._assert_mentions(
                '%s: not announced, its gateway address is missing' % prefix,
                report.held)
            self.assertNotIn(prefix, self.f.all_networks)

    def test_pool_is_not_announced_if_its_address_cannot_be_added(self):
        # The address is there with another prefix length.
        foreign = model.Address(DEVICE, nb_fixture.V6GW + '/80')
        self._use(fakes.FakeKernel({foreign}), fakes.FakeFrr())
        # Neither by a full run nor by those in between.
        for t, kinds in ((0, None), (15, ANNOUNCEMENTS), (60, None)):
            report = self._run(at=t, kinds=kinds)
            self._assert_not_announced(report, N6)
            self._assert_mentions(repr(A6), report.held)
            self.assertEqual({N4, N4B}, self.f.all_networks)
        self.k.all_addresses.discard(foreign)
        report = self._run(at=120)
        self.assertEqual([], report.held + report.errors)
        self.assertIn(N6, self.st.announcements)

    def test_pool_is_not_announced_if_the_device_is_missing(self):
        self.k.fail_devices = {DEVICE}
        for kinds in (None, ANNOUNCEMENTS):
            self._assert_not_announced(self._run(kinds=kinds),
                                       *D.announcements)
        report = self._run(enforce=False)
        self.assertEqual([], report.would_add + self._writes())
        self.assertEqual(0, len(self._owned()))
        self.k.fail_devices = set()
        self._run()
        self.assertEqual(8, len(self._owned()))

    def test_partial_run_announces_a_pool_with_its_address(self):
        self.f.down = True
        self._run()
        self.f.down = False
        self._run(kinds=ANNOUNCEMENTS)
        self.assertEqual(D.announcements, self.st.announcements)

    def test_announced_pool_stays_without_its_address(self):
        for owned in (True, False):
            with self.subTest(owned=owned):
                self.t = 0
                self._use(fakes.FakeKernel(),
                          fakes.FakeFrr(() if owned else D.announcements))
                self._run()
                self._clear_writes()
                self.k.wipe()
                self.k.fail_writes = {'add_address'}
                for t in range(0, 1201, 60):
                    report = self._run(at=t)
                    self.assertEqual([], report.held + report.refused)
                self.assertEqual([], self.f.writes)
                self.assertEqual(D.announcements, self.f.all_networks)
                self.assertEqual({}, self.st.missing_since)

    def test_frr_down_kernel_part_still_reconciled(self):
        self.f.down = True
        report = self._run()
        self.assertEqual(D.addresses | D.routes, self._owned())
        self._assert_mentions('frr', report.errors)
        self.assertEqual([], self.f.writes)
        self.assertEqual([], report.problems)
        self.assertNotIn('announcements', report.actual)
        self.f.down = False
        self._run()
        self.assertEqual(D.announcements, self.st.announcements)

    def test_frr_networks_error_means_no_frr_writes_but_timers_run(self):
        self._converge()
        self._run(without(D, N4), at=0)
        self.assertEqual({repr(N4): 0}, self.st.missing_since)
        self.f.all_networks.discard(N4B)
        with mock.patch.object(self.f, 'networks',
                               side_effect=frr.FrrError('no bgp')):
            for t, desired, timers in (
                    (31, without(D, N4), {repr(N4): 0}),
                    (62, without(D, N4, N6), {repr(N4): 0, repr(N6): 62}),
                    (93, without(D, N6), {repr(N6): 62}),
                    (124, D, {})):
                report = self._run(desired, at=t)
                self._assert_mentions('no bgp', report.errors)
                self.assertEqual(timers, self.st.missing_since)
        self.assertEqual([], self._writes())
        self.assertEqual(D.announcements, self.st.announcements)

    def test_announcement_wanted_again_in_frr_outage_clears_timer(self):
        self._converge()
        self._run(without(D, N4), at=0)
        self.f.down = True
        self._run_through(D, 60, 3600)
        self.f.down = False
        report = self._run(without(D, N4), at=3660)
        self.assertEqual([], self._writes())
        self._assert_mentions(N4, report.held)

    # Reporting

    def test_announcements_only_run_touches_nothing_else(self):
        self._use(fakes.FakeKernel(D.addresses), fakes.FakeFrr())
        report = self._run(kinds=ANNOUNCEMENTS)
        self.assertEqual([], self.k.writes)
        self.assertEqual(D.announcements, self._owned())
        self.assertEqual(['announcements'], list(report.actual))

    def test_observe_writes_nothing_but_reports(self):
        report = self._run(enforce=False)
        self.assertEqual([], self._writes())
        self.assertEqual(8, len(report.would_add))
        self.assertEqual([], report.added)
        self.assertEqual(set(), self._owned())
        self.assertEqual({**report.to_dict(), 'partial': {}},
                         state.State.load(self.path).report)

    def test_observe_does_not_touch_timers_or_ownership(self):
        self._converge()
        self._run(without(D, R1), at=10)
        before = copy.deepcopy((self.st.missing_since, self._owned()))
        for desired in (NOTHING, D, None):
            for t in (20, 1000):
                report = self._run(desired, at=t, enforce=False)
                self.assertEqual(8 if desired is NOTHING else 0,
                                 len(report.would_delete))
                self.assertEqual(before,
                                 (self.st.missing_since, self._owned()))
        self.assertEqual([], self._writes())

    def test_observe_reports_no_delete_while_nb_unsynced(self):
        self._converge()
        report = self._run(NOTHING, enforce=False, nb_synced=False)
        self.assertEqual([], report.would_delete)

    def test_tenant_route_outside_announced_aggregates_is_reported(self):
        self._use(fakes.FakeKernel(), fakes.FakeFrr({N4, N4B, N6}))
        report = self._run()
        self.assertEqual(D.routes, self.k.all_routes)
        self.assertEqual(2, len(report.problems))
        self._assert_mentions(R1.dst, report.problems)
        self._assert_mentions(R2.dst, report.problems)
        self.assertEqual([], self.f.writes)

    def test_problems_copied_into_report(self):
        self._use(*today())
        report = self._run(dataclasses.replace(D, problems=('b', 'a')))
        self.assertEqual(['a', 'b'], report.problems)

    def test_report_lists_desired_and_actual(self):
        self._use(*today())
        report = self._run()
        self.assertEqual(sorted(D.announcements),
                         report.desired['announcements'])
        self.assertEqual(sorted(map(repr, D.routes)),
                         report.desired['routes'])
        self.assertEqual(sorted(map(repr, D.addresses)),
                         report.actual['addresses'])
        self.assertEqual(sorted([N4, N4B, AGGREGATE]),
                         report.actual['announcements'])
        self.assertEqual(report.to_dict(),
                         json.loads(json.dumps(report.to_dict())))

    def test_state_saved_every_run(self):
        for t, enforce in ((1, True), (2, False), (3, True)):
            report = self._run(at=t, enforce=enforce)
            loaded = state.State.load(self.path)
            self.assertEqual({**report.to_dict(), 'partial': {}},
                             loaded.report)
            self.assertEqual(t, loaded.report['time'])
            self.assertEqual(self.st.routes, loaded.routes)

    def test_state_load_error_reported_until_saved(self):
        with open(self.path, 'w') as f:
            f.write('garbage')
        self._use(self.k, self.f, state.State.load(self.path))
        with mock.patch.object(self.st, 'save', side_effect=OSError('full')):
            for _ in range(2):
                self._assert_mentions(self.path, self._run().errors)
        self._assert_mentions(self.path, self._run().errors)
        self.assertEqual([], self._run().errors)

    def test_save_failure_is_reported_not_raised(self):
        for error in (OSError('full'), TypeError('full'), ValueError('full')):
            with self.subTest(error), mock.patch.object(
                    self.st, 'save', side_effect=error):
                report = self._run()
                self.assertEqual(1, len(report.errors))
                self.assertIn('full', report.errors[0])
                # Only the first one, in the first of these runs.
                self.assertEqual(1, len(self._owned()))
                self.assertEqual(1, len(self._writes()))
                self.assertIn('cannot be saved', report.incomplete)
        report = self._run()
        self.assertIsNone(report.incomplete)
        self.assertEqual([], report.errors)
        self.assertEqual(8, len(self._owned()))

    # Recording what was added at once

    def _recorded(self):
        st = state.State.load(self.path)
        return st.addresses | st.routes | st.announcements

    def _call_before_add(self, number, function):
        """Call the function instead of the add with this number, from 0."""
        adds = []
        for fake, names in ((self.k, ('add_address', 'add_route')),
                            (self.f, ('add_network',))):
            for name in names:
                def add(obj, real=getattr(fake, name)):
                    adds.append(obj)
                    if len(adds) == number + 1:
                        function()
                    return real(obj)
                setattr(fake, name, add)
        return adds

    def test_what_was_added_is_recorded_when_the_agent_is_killed(self):
        for number in range(8):
            with self.subTest(number=number):
                self._use(fakes.FakeKernel(), fakes.FakeFrr())
                self.st.save()
                adds = self._call_before_add(
                    number, mock.Mock(side_effect=KeyboardInterrupt))
                self.assertRaises(KeyboardInterrupt, self._run)
                self.assertEqual(set(adds[:number]), self._recorded())
                self.assertEqual(
                    set(adds[:number]), self.k.all_addresses |
                    self.k.all_routes | self.f.all_networks)

    def test_nothing_is_recorded_before_it_is_there(self):
        real = self.st.save

        def save():
            self.assertLessEqual(self._owned(), self.k.all_addresses |
                                 self.k.all_routes | self.f.all_networks)
            real()
        with mock.patch.object(self.st, 'save', side_effect=save) as saves:
            self._run()
            self.assertEqual(9, saves.call_count)
            # Once at the end of a full run, and never again in between.
            self._run()
            self.assertEqual(10, saves.call_count)
            self.k.wipe()
            self._run()
            self.assertEqual(11, saves.call_count)

    def test_next_hop_change_is_recorded_at_once(self):
        new = dataclasses.replace(R1, via=OTHER_VIA)
        desired = dataclasses.replace(D, routes=frozenset({new, R2}))
        self._converge()
        with mock.patch.object(self.r, '_finish', side_effect=RuntimeError):
            self.assertRaises(RuntimeError, self._run, desired)
        self.assertEqual({new, R2}, state.State.load(self.path).routes)

    def test_failing_save_stops_further_adds(self):
        for number in range(8):
            with self.subTest(number=number):
                self._use(fakes.FakeKernel(), fakes.FakeFrr())
                saves = [None] * number + [OSError('full')] * 2
                with mock.patch.object(self.st, 'save', side_effect=saves):
                    report = self._run()
                self.assertEqual(number + 1, len(self._writes()))
                self.assertEqual(number + 1, len(report.added))
                self.assertEqual(['cannot save the state file: full'],
                                 report.errors)
                self.assertIn('cannot be saved', report.incomplete)

    def test_only_recorded_objects_are_restored_while_saving_fails(self):
        self._run(without(D, R2))
        self._run(without(D, R1, R2), at=1)
        self._clear_writes()
        with mock.patch.object(self.st, 'save', side_effect=OSError('full')):
            self._run(at=2)
            self._clear_writes()
            self.k.all_addresses.discard(A4)
            self.k.all_routes.discard(R2)
            new = dataclasses.replace(R1, via=OTHER_VIA)
            desired = dataclasses.replace(D, routes=frozenset({new, R2}))
            for t in range(3, 1000, 60):
                report = self._run(without(desired, N4), at=t)
                self.assertEqual(1, len(report.errors))
                self.assertEqual([], report.deleted)
                self.assertIn('only restoring', report.incomplete)
        self.assertEqual([('add_address', A4), ('add_route', R2)],
                         self._writes())
        report = self._run(desired, at=1000)
        self.assertEqual(('replace_route', new), self._writes()[-1])
        self.assertIsNone(report.incomplete)

    # Stopping in the middle

    def _stop_after(self, number, desired=D, **kwargs):
        """Run, and ask for a stop once this many writes were made."""
        return self._run(desired, should_stop=lambda: (
            len(self._writes()) >= number), **kwargs)

    def test_stop_ends_the_run_before_the_next_add(self):
        for number in range(1, 8):
            with self.subTest(number=number):
                self._use(fakes.FakeKernel(), fakes.FakeFrr())
                report = self._stop_after(number)
                self.assertEqual(number, len(self._writes()))
                there = (self.k.all_addresses | self.k.all_routes |
                         self.f.all_networks)
                self.assertEqual(there, self._owned())
                self.assertEqual(there, self._recorded())
                self.assertEqual([], report.errors)
                self.assertEqual('told to stop', report.incomplete)
                self.assertEqual('told to stop', state.State.load(
                    self.path).report['incomplete'])

    def test_stop_ends_the_run_before_the_next_delete(self):
        for number in range(1, 8):
            with self.subTest(number=number):
                self.t = 0
                self._use(fakes.FakeKernel(), fakes.FakeFrr())
                self._converge()
                self._run_through(NOTHING, 0, 629)
                report = self._stop_after(number, NOTHING, at=630)
                self.assertEqual(number, len(self._writes()))
                self.assertEqual(number, len(report.deleted))
                self.assertEqual(8 - number, len(self._owned()))
                self.assertEqual(self._owned(), self._recorded())
                self.assertEqual('told to stop', report.incomplete)

    def test_stop_between_the_listings(self):
        self._converge()
        self._run(NOTHING, at=0)
        for number in range(3):
            with self.subTest(number=number):
                lists = []
                with mock.patch.object(
                        self.k, 'list',
                        side_effect=lambda *args: lists.append(args) or
                        fakes.FakeKernel.list(self.k, *args)), \
                        mock.patch.object(
                            self.f, 'list',
                            side_effect=lambda *args: lists.append(args) or
                            fakes.FakeFrr.list(self.f, *args)):
                    report = self._run(NOTHING, at=100, should_stop=lambda: (
                        len(lists) >= number))
                self.assertEqual(number, len(lists))
                self.assertEqual('told to stop', report.incomplete)
                self.assertEqual([], self._writes() + report.errors)
                # It has not seen enough to evaluate the guards.
                self.assertEqual(0, self.st.guard_checked)

    def test_stopped_run_starts_the_hold_of_what_is_wanted_over(self):
        for kinds in (None, ANNOUNCEMENTS):
            with self.subTest(kinds=kinds):
                self._use(fakes.FakeKernel(), fakes.FakeFrr())
                self._converge()
                self._run(without(D, R1), at=100)
                self._run(D, at=125, kinds=kinds, should_stop=lambda: True)
                self.assertEqual({}, state.State.load(
                    self.path).missing_since)
                self._restart()
                report = self._run(without(D, R1), at=131)
                self.assertEqual([], self._writes() + report.deleted)
                self._assert_mentions(repr(R1), report.held)

    def test_hold_starts_over_for_what_was_wanted_while_saving_failed(self):
        self._converge()
        gone = without(D, A4, N4)
        self._run_through(gone, 60, 600)
        with mock.patch.object(self.st, 'save', side_effect=OSError('full')):
            self._run(gone, at=615)
            for t in range(630, 751, 15):
                report = self._run(D, at=t)
                self.assertIn('only restoring', report.incomplete)
        report = self._run(gone, at=765)
        self.assertEqual([], self._writes() + report.deleted)
        self.assertEqual(2, len(report.held))
        self._run_through(gone, 780, 1394)
        self.assertEqual([], self._writes())
        self.assertEqual(2, len(self._run(gone, at=1395).deleted))

    def test_stopped_run_does_not_miss_announcements(self):
        for number in (4, 5):
            report = self._stop_after(number)
            self.assertEqual('told to stop', report.incomplete)
            self.assertEqual([], report.problems)

    def test_stop_does_not_interrupt_a_swap(self):
        new, desired = self._swap()
        report = self._stop_after(1, desired)
        self.assertEqual([('del_route', R1), ('add_route', new)],
                         self._writes())
        self.assertEqual('told to stop', report.incomplete)
        self.assertEqual({new, R2}, state.State.load(self.path).routes)

    def test_entry_logged_once_while_it_lasts(self):
        logging.disable(logging.NOTSET)
        self.k.fail_devices = {DEVICE}
        with self.assertLogs(reconciler.LOG, 'ERROR') as logs:
            for _ in range(3):
                self._run()
                self._run(kinds=ANNOUNCEMENTS)
        self.assertEqual(1, len(logs.output))
        self.assertIn(DEVICE, logs.output[0])

    def test_restart_changes_nothing(self):
        self._converge()
        owned = self._owned()
        self._restart()
        self._run(None, nb_synced=False)
        self._run()
        self.assertEqual([], self._writes())
        self.assertEqual(owned, self._owned())

    # Timers only count time in which the guards were evaluated

    def _assert_starts_over(self, at):
        """The first bad run must hold everything, the next refuse it."""
        report = self._run(NOTHING, at=at)
        self.assertEqual(8, len(report.held))
        report = self._run(NOTHING, at=at + 31)
        self.assertEqual(8, len(report.refused))
        self.assertEqual({at + self.step},
                         set(self.st.missing_since.values()))
        self.assertEqual([], self._writes())

    def test_clock_step_does_not_change_the_hold(self):
        for step in (3600, -3600, 100, -100):
            with self.subTest(step=step):
                self.t = self.step = 0
                self._use(fakes.FakeKernel(), fakes.FakeFrr())
                self._converge()
                self._run(without(D, R1), at=0)
                self.step = step
                for t in (10, 29):
                    self.assertEqual(
                        1, len(self._run(without(D, R1), at=t).held))
                self.assertEqual([], self._writes())
                # In the state file the timers are in wall clock time.
                self.assertEqual({repr(R1): step}, self.st.missing_since)
                self.assertEqual(29 + step, self.st.guard_checked)
                report = self._run(without(D, R1), at=30)
                self.assertEqual([repr(R1)], report.deleted)

    def test_slow_run_is_no_clock_step(self):
        self._converge()
        real = self.k.addresses

        def slow(device):
            self.t += 8
            return real(device)
        with mock.patch.object(self.k, 'addresses', slow):
            self._run(without(D, R1), at=0)
        self.assertEqual(8, self.t)
        self._run(without(D, R1), at=10)
        self.assertEqual({repr(R1): 0}, self.st.missing_since)
        self.assertEqual(10, self.st.guard_checked)

    def test_clock_step_does_not_change_the_bulk_timer(self):
        self._converge()
        self._run(NOTHING, at=0)
        self._run(NOTHING, at=31)
        self.step = 100000
        report = self._run_through(NOTHING, 60, 629)
        self.assertEqual(8, len(report.refused))
        self.assertEqual([], self._writes())
        self.assertEqual(8, len(self._run(NOTHING, at=631).deleted))

    def test_clock_set_back_does_not_hide_a_gap(self):
        self._converge()
        self._run(NOTHING, at=0)
        self._run(NOTHING, at=31)
        self.step = -3600
        self._assert_starts_over(3631)

    def test_clock_set_back_over_a_restart_starts_over(self):
        self._converge()
        self._run(NOTHING, at=900)
        self._run(NOTHING, at=1031)
        self._restart()
        # It is 1000 again, which is still 100 seconds after the first run.
        self.step = -32
        report = self._run(NOTHING, at=1032)
        self.assertEqual(8, len(report.held))
        self.assertEqual({1000}, set(self.st.missing_since.values()))

    def test_quick_restart_keeps_timers(self):
        self._converge()
        self._run(NOTHING, at=0)
        self._run_through(NOTHING, 31, 460)
        self._restart()
        self._run(None, at=461, nb_synced=False)
        self.assertEqual(8, len(self._run(NOTHING, at=629).refused))
        self.assertEqual(8, len(self._run(NOTHING, at=631).deleted))

    def test_long_stop_restarts_timers(self):
        self._converge()
        self._run(NOTHING, at=0)
        self._run(NOTHING, at=31)
        self._restart()
        self._assert_starts_over(31 + reconciler.GUARD_GAP + 1)

    def test_long_unsynced_period_restarts_timers(self):
        self._converge()
        self._run(NOTHING, at=0)
        self._run(NOTHING, at=31)
        self._run_through(D, 60, 3540, nb_synced=False)
        self.assertEqual(31, self.st.guard_checked)
        self._assert_starts_over(3600)

    def test_long_observe_period_restarts_timers(self):
        self._converge()
        self._run(NOTHING, at=0)
        self._run(NOTHING, at=31)
        self._run_through(D, 60, 86400, enforce=False)
        self.assertEqual(31, self.st.guard_checked)
        self._assert_starts_over(86460)

    def test_observe_period_restarts_hold_of_one_object(self):
        self._converge()
        self._run(without(D, R1), at=0)
        self._run_through(D, 60, 3600, enforce=False)
        report = self._run(without(D, R1), at=3660)
        self.assertEqual([], self._writes())
        self._assert_mentions(repr(R1), report.held)

    def test_gap_restarts_bulk_timer_without_hold(self):
        self._converge()
        self._run(NOTHING, at=0, hold_time=0)
        self.assertEqual({0}, set(self.st.missing_since.values()))
        report = self._run(NOTHING, at=1000, hold_time=0)
        self.assertEqual(8, len(report.refused))
        self.assertEqual({1000}, set(self.st.missing_since.values()))

    def test_guard_gap_can_be_longer_than_the_run_interval(self):
        desired = without(D, R1)
        self._converge()
        self._run(desired, at=0)
        # The default is shorter than this interval.
        self.assertEqual(1, len(self._run(desired, at=300).held))
        self.assertEqual({repr(R1): 300}, self.st.missing_since)
        self.assertEqual([], self._writes())
        report = self._run(desired, at=600, guard_gap=900)
        self.assertEqual([repr(R1)], report.deleted)

    def test_partial_run_evaluates_guards(self):
        self._converge()
        self._run(without(D, R1), at=0)
        for t in range(15, 601, 15):
            self._run(without(D, R1), at=t, kinds=ANNOUNCEMENTS)
        self.assertEqual(600, self.st.guard_checked)
        self.assertEqual({repr(R1): 0}, self.st.missing_since)

    # A replacement that fails or is blocked

    def test_owned_route_kept_while_replacement_fails(self):
        self._converge()
        self.k.fail_writes = {'replace_route'}
        new = dataclasses.replace(R1, via=OTHER_VIA)
        desired = dataclasses.replace(D, routes=frozenset({new, R2}))
        for t in (0, 31, 62):
            report = self._run(desired, at=t)
            self.assertEqual({R1, R2}, self.k.all_routes)
            self._assert_mentions(repr(R1), report.held)
        self._assert_mentions(repr(new), report.held)
        self.assertEqual({repr(R1): 0}, self.st.missing_since)
        self.k.fail_writes = set()
        self._run(desired, at=93)
        self.assertEqual({new, R2}, self.k.all_routes)
        self.assertEqual({}, self.st.missing_since)

    def test_owned_route_kept_while_new_device_is_missing(self):
        self._converge()
        self.k.fail_devices = {'br-new'}
        new = dataclasses.replace(R1, device='br-new')
        desired = dataclasses.replace(D, routes=frozenset({new, R2}))
        for t in (0, 31):
            report = self._run(desired, at=t, devices={DEVICE, 'br-new'})
        self.assertEqual({R1, R2}, self.k.all_routes)
        self._assert_mentions(repr(R1), report.held)

    def test_owned_address_kept_while_replacement_fails(self):
        self._converge()
        self.k.fail_writes = {'add_address'}
        new = model.Address(DEVICE, '100.64.0.1/16')
        desired = dataclasses.replace(
            D, addresses=D.addresses - {A4} | {new})
        report = self._run_until_persistent(desired)
        self.assertEqual(D.addresses, self.k.all_addresses)
        self._assert_mentions(repr(new), report.held)
        self.k.fail_writes = set()
        self._run(desired, at=690)
        self.assertEqual(desired.addresses, self.k.all_addresses)

    def test_route_moves_to_other_device_in_one_run(self):
        self._converge()
        new = dataclasses.replace(R1, device='br-new')
        desired = dataclasses.replace(D, routes=frozenset({new, R2}))
        devices = {DEVICE, 'br-new'}
        self.assertEqual(
            1, len(self._run(desired, at=0, devices=devices).conflicts))
        report = self._run(desired, at=31, devices=devices)
        self.assertEqual([('del_route', R1), ('add_route', new)],
                         self._writes())
        self.assertEqual([], report.conflicts + report.errors + report.held)
        self.assertEqual({new, R2}, self.st.routes)

    def test_ipv6_prefix_length_changes_in_one_run(self):
        self._converge()
        new = model.Address(DEVICE, nb_fixture.V6GW + '/64')
        desired = dataclasses.replace(
            D, addresses=D.addresses - {A6} | {new})
        report = self._run_through(desired, 0, 629)
        self.assertEqual(1, len(report.errors))
        self._clear_writes()
        report = self._run(desired, at=660)
        self.assertEqual([('add_address', new), ('del_address', A6),
                          ('add_address', new)], self._writes())
        self.assertEqual([], report.errors)
        self.assertEqual(desired.addresses, self.st.addresses)

    def test_no_second_add_without_kernel_delete(self):
        self._converge()
        self.f.all_networks.discard(N4B)
        self._run(without(D, N4), at=0)
        self.k.wipe()
        self.k.fail_writes = {'add_address'}
        self._clear_writes()
        report = self._run(without(D, N4), at=31)
        self.assertEqual([N4], report.deleted)
        self.assertEqual(3, self._names().count('add_address'))

    def test_no_frr_write_after_failed_check(self):
        self._converge()
        self._run(without(D, N4, R1), at=0)
        self.f.all_networks.discard(N4B)
        listing = set(self.f.all_networks)
        with mock.patch.object(self.f, 'networks', side_effect=[
                listing, frr.FrrError('gone')]), \
                mock.patch.object(self.f, 'add_network',
                                  side_effect=frr.FrrError('no')) as add:
            report = self._run(without(D, N4, R1), at=31)
        self.assertEqual([repr(R1)], report.deleted)
        self.assertEqual(1, add.call_count)

    def test_objects_already_gone_count_for_bulk_guard(self):
        self._converge()
        self.k.wipe()
        self._run(NOTHING, at=0)
        report = self._run_through(NOTHING, 31, 629)
        self.assertEqual(8, len(report.refused))
        self.assertEqual(D.announcements, self.f.all_networks)
        report = self._run(NOTHING, at=631)
        self.assertEqual(sorted(D.announcements), report.deleted)
        self.assertEqual(set(), self._owned())

    def test_partial_runs_keep_last_full_report(self):
        first = self._run(at=1, kinds=ANNOUNCEMENTS)
        self.assertEqual({'partial': {'announcements': first.to_dict()}},
                         self.st.report)
        full = self._run(at=2)
        self.assertEqual({**full.to_dict(), 'partial': {}}, self.st.report)
        for t in (3, 4):
            check = self._run(at=t, kinds=ANNOUNCEMENTS)
            self.assertEqual(
                {**full.to_dict(),
                 'partial': {'announcements': check.to_dict()}},
                state.State.load(self.path).report)
        other = self._run(at=5, kinds=DEVICE_KINDS)
        self.assertEqual(
            {**full.to_dict(), 'partial': {
                'announcements': check.to_dict(),
                'addresses+routes': other.to_dict()}},
            state.State.load(self.path).report)
        full = self._run(at=6)
        self.assertEqual({**full.to_dict(), 'partial': {}},
                         state.State.load(self.path).report)

    # Partial runs

    def test_partial_run_looks_at_its_kinds_only(self):
        self._converge()
        self.k.wipe()
        self.f.all_networks.clear()
        with mock.patch.object(self.k, 'addresses') as addresses, \
                mock.patch.object(self.f, 'networks') as networks:
            report = self._run(kinds={'routes'})
        addresses.assert_not_called()
        networks.assert_not_called()
        self.assertEqual([('add_route', R1), ('add_route', R2)],
                         self._writes())
        self.assertEqual(['routes'], list(report.actual))
        self.assertEqual([], report.errors + report.problems)

    def _saves(self, *args, **kwargs):
        """Run and return whether the state was saved."""
        with mock.patch.object(self.st, 'save', wraps=self.st.save) as save:
            self._run(*args, **kwargs)
        self.assertLessEqual(save.call_count, 1)
        return save.called

    def test_partial_run_without_news_is_not_saved(self):
        self._converge()
        # The first has no stored report to compare with.
        self.assertTrue(self._saves(at=1, kinds=DEVICE_KINDS))
        for t in (2, 3):
            self.assertFalse(self._saves(at=t, kinds=DEVICE_KINDS))
        self.assertTrue(self._saves(at=4, kinds={'routes'}))
        self.assertFalse(self._saves(at=5, kinds=DEVICE_KINDS))
        # Nor if nothing is ever changed.
        self.assertTrue(self._saves(at=6, kinds=ANNOUNCEMENTS, enforce=False))
        self.assertFalse(self._saves(at=7, kinds=ANNOUNCEMENTS,
                                     enforce=False))

    def test_full_run_is_always_saved(self):
        self._converge()
        for _ in range(2):
            self.assertTrue(self._saves())

    def test_partial_run_with_another_report_is_saved(self):
        self._converge()
        self._run(kinds=DEVICE_KINDS)
        self.k.fail_devices = {DEVICE}
        self.assertTrue(self._saves(kinds=DEVICE_KINDS))
        self.assertFalse(self._saves(kinds=DEVICE_KINDS))
        self.assertEqual(self.st.report, state.State.load(self.path).report)

    def test_partial_run_that_writes_is_saved(self):
        self._converge()
        for lost in (R1, R2):
            self.k.all_routes.discard(lost)
            self.assertTrue(self._saves(kinds=DEVICE_KINDS))
        # Also if the same write fails again, with the same report.
        self.k.all_routes.discard(R1)
        self.k.fail_writes = {'add_route'}
        for _ in range(2):
            self.assertTrue(self._saves(kinds=DEVICE_KINDS))

    def test_partial_run_that_evaluates_guards_is_saved(self):
        self._converge()
        for t in (1, 2):
            self.assertTrue(self._saves(at=t, kinds=ANNOUNCEMENTS))
            self.assertEqual(t,
                             state.State.load(self.path).guard_checked)

    def test_partial_run_saves_what_an_earlier_run_could_not(self):
        self._run(NOTHING)
        self._run(NOTHING, kinds=DEVICE_KINDS)
        # The disk is full.
        with mock.patch.object(self.st, 'save', side_effect=OSError('full')):
            self._run(kinds=DEVICE_KINDS)
        self._run(kinds=DEVICE_KINDS)
        self.assertEqual(D.routes, state.State.load(self.path).routes)
        # Something unexpected ends a run after its writes.
        self.k.wipe()
        self.st.routes.clear()
        self._run(NOTHING, kinds=DEVICE_KINDS)
        self._run(NOTHING, kinds=DEVICE_KINDS)
        with mock.patch.object(self.r, '_report_unannounced',
                               side_effect=RuntimeError('unexpected')):
            self.assertRaises(RuntimeError, self._run, kinds=DEVICE_KINDS)
        # What was added is recorded all the same.
        self.assertEqual(D.routes, state.State.load(self.path).routes)
        self._clear_writes()
        self._run(NOTHING, kinds=DEVICE_KINDS)
        self.assertEqual([], self._writes())
        self.assertEqual(D.routes, state.State.load(self.path).routes)

    def test_all_kinds_by_name_are_stored_as_a_partial_run(self):
        full = self._run(at=1)
        self.k.wipe()
        report = self._run(at=2, kinds=set(base.KINDS))
        self.assertEqual(5, len(report.added))
        self.assertEqual(
            {**full.to_dict(), 'partial': {
                'addresses+announcements+routes': report.to_dict()}},
            self.st.report)

    def _own_four_routes(self):
        """Let the agent own an address, four routes and an announcement."""
        more = {model.Route('2001:db8:%d::/64' % i, OTHER_VIA, DEVICE)
                for i in range(2)}
        desired = dataclasses.replace(D, routes=D.routes | more)
        self._use(fakes.FakeKernel(D.addresses - {A4}),
                  fakes.FakeFrr({N4B, N6}))
        self._run(desired)
        self.assertEqual(6, len(self._owned()))
        self._clear_writes()
        return desired

    def test_partial_run_does_not_delete_what_a_full_run_refuses(self):
        desired = without(self._own_four_routes(), A4, R1, N4)
        report = self._run_through(desired, 0, 31)
        self.assertEqual(3, len(report.refused))
        for t, kinds in enumerate(SUBSETS, 32):
            with self.subTest(kinds=kinds):
                report = self._run(desired, at=t, kinds=kinds)
                self.assertEqual(3 if 'announcements' in kinds else 0,
                                 len(report.refused))
                self.assertEqual([], self._writes() + report.deleted)
        self.assertEqual(6, len(self._owned()))
        # Also not when a full run would do it.
        self._run_through(desired, 60, 629)
        for kinds in ({'routes'}, {'addresses'}, DEVICE_KINDS):
            report = self._run(desired, at=631, kinds=kinds)
            self.assertEqual([], self._writes() + report.deleted)
        self.assertEqual(3, len(self._run(desired, at=631).deleted))

    def test_partial_run_deletes_only_in_order(self):
        # What is deleted if an object of each kind is due.
        for kinds, names in (
                ({'addresses'}, []), ({'routes'}, []), (DEVICE_KINDS, []),
                (ANNOUNCEMENTS, ['del_network']),
                ({'addresses', 'announcements'}, ['del_network']),
                ({'routes', 'announcements'}, ['del_network', 'del_route'])):
            with self.subTest(kinds=kinds):
                self.t = 0
                self._use(fakes.FakeKernel(), fakes.FakeFrr())
                self._converge()
                writes = self.k.writes = self.f.writes = []
                desired = without(D, A4, R1, N4)
                self._run_through(desired, 0, 629)
                report = self._run(desired, at=630, kinds=kinds,
                                   enforce=False)
                self.assertEqual(len(names), len(report.would_delete))
                self.assertEqual([], writes)
                self._run(desired, at=630, kinds=kinds)
                self.assertEqual(names, [name for name, _ in writes])
                self._run(desired, at=631)
                self.assertEqual(['del_network', 'del_route', 'del_address'],
                                 [name for name, _ in writes])

    def test_due_route_waits_for_a_full_run(self):
        self._converge()
        desired = without(D, R1)
        self._run(desired, at=0)
        for kinds in ({'routes'}, DEVICE_KINDS):
            report = self._run(desired, at=31, kinds=kinds)
            self.assertEqual([], self._writes() + report.refused)
            self.assertEqual({repr(R1): 0}, self.st.missing_since)
        self.assertEqual([repr(R1)], self._run(desired, at=32).deleted)

    def test_partial_run_does_not_forget_what_is_already_gone(self):
        self._converge()
        self.k.all_routes.discard(R1)
        self._run(without(D, R1), at=0)
        self._run(without(D, R1), at=31, kinds={'routes'})
        self.assertEqual(D.routes, self.st.routes)
        self._run(without(D, R1), at=32)
        self.assertEqual({R2}, self.st.routes)

    def test_kernel_runs_leave_the_guards_alone(self):
        self._converge()
        desired = without(D, R1, N6)
        self._run(desired, at=0)
        timers = {repr(R1): 0, repr(N6): 0}
        self.assertEqual(timers, self.st.missing_since)
        kernel_kinds = [k for k in SUBSETS if 'announcements' not in k]
        self.assertEqual(3, len(kernel_kinds))
        for t in range(1, 30):
            # Also with other data, and if it is not current.
            for kinds in kernel_kinds:
                for data, synced in ((desired, True), (D, True),
                                     (NOTHING, True), (desired, False),
                                     (None, False)):
                    report = self._run(data, at=t, kinds=kinds,
                                       nb_synced=synced)
                    self.assertEqual([], report.held + report.refused +
                                     report.deleted + report.would_delete)
                    self.assertEqual(timers, self.st.missing_since)
                    self.assertEqual(0, self.st.guard_checked)
        self.assertEqual([], self._writes())
        report = self._run(desired, at=30)
        self.assertEqual(sorted([repr(R1), N6]), report.deleted)

    def test_kernel_run_does_not_forget_stale_timers(self):
        self._converge()
        new = dataclasses.replace(R1, via=OTHER_VIA)
        desired = dataclasses.replace(D, routes=frozenset({new, R2}))
        self.k.fail_writes = {'replace_route'}
        self._run(desired, at=0)
        self.k.fail_writes = set()
        # R1 is not ours any more after this.
        self._run(desired, at=10, kinds=DEVICE_KINDS)
        self.assertEqual({new, R2}, self.st.routes)
        self.assertEqual({repr(R1): 0}, self.st.missing_since)
        self._run(desired, at=20)
        self.assertEqual({}, self.st.missing_since)

    def test_kernel_runs_do_not_hide_a_gap(self):
        self._converge()
        self._run(without(D, R1), at=0)
        for t in range(10, 1000, 10):
            self._run(without(D, R1), at=t, kinds=DEVICE_KINDS)
        report = self._run(without(D, R1), at=1000)
        self._assert_mentions(repr(R1), report.held)
        self.assertEqual([], self._writes())

    def test_outage_before_announcements_are_unwanted_does_not_count(self):
        self._converge()
        self.f.down = True
        for t in range(61, 1000, 60):
            self._run(at=t)
            self._run(at=t + 1, kinds=DEVICE_KINDS)
        desired = without(D, *D.announcements)
        self._run(desired, at=1000)
        self.f.down = False
        report = self._run(desired, at=1001)
        self.assertEqual(3, len(report.held))
        self.assertEqual([], report.deleted + self._writes())

    def test_partial_run_logs_an_entry_once(self):
        logging.disable(logging.NOTSET)
        self.k.fail_devices = {DEVICE}
        with self.assertLogs(reconciler.LOG, 'ERROR') as logs:
            for _ in range(3):
                self._run(kinds=DEVICE_KINDS)
                self._run(kinds=ANNOUNCEMENTS)
        self.assertEqual(1, len(logs.output))

    # Changing a route without replace support

    def _swap(self):
        """Have a backend without replace, and the next hop of R1 changed.

        :returns: the new route and the desired state.
        """
        self._use(fakes.FakeKernel(
            capabilities=base.Capabilities(scoped=fakes.FakeKernel.kinds)),
            fakes.FakeFrr())
        self._converge()
        new = dataclasses.replace(R1, via=OTHER_VIA)
        return new, dataclasses.replace(D, routes=frozenset({new, R2}))

    def test_route_is_swapped_in_one_run(self):
        for kinds in (None, {'routes'}):
            with self.subTest(kinds=kinds):
                new, desired = self._swap()
                report = self._run(desired, kinds=kinds)
                self.assertEqual([('del_route', R1), ('add_route', new)],
                                 self._writes())
                self.assertEqual([repr(new)], report.added)
                self.assertEqual([], report.errors + report.conflicts +
                                 report.held)
                self.assertEqual({new, R2}, self.k.all_routes)
                self.assertEqual({new, R2}, self.st.routes)
                self.assertEqual({}, self.st.missing_since)

    def test_old_route_is_put_back_if_the_new_one_fails(self):
        new, desired = self._swap()
        self.k.fail_writes = {('add_route', new)}
        for t in (0, 31, 62):
            self._clear_writes()
            report = self._run(desired, at=t)
            self.assertEqual([('del_route', R1), ('add_route', new),
                              ('add_route', R1)], self._writes())
            self.assertEqual(1, len(report.errors))
            self._assert_mentions(repr(new), report.errors)
            self.assertEqual({R1, R2}, self.k.all_routes)
            self.assertEqual({R1, R2}, self.st.routes)
        self.k.fail_writes = set()
        self._run(desired, at=93)
        self.assertEqual({new, R2}, self.st.routes)

    def test_failed_swap_is_not_repeated_in_the_same_run(self):
        new, desired = self._swap()
        other = model.Route('2001:db8:1::/64', OTHER_VIA, DEVICE)
        self._run(dataclasses.replace(D, routes=D.routes | {other}), at=0)
        # Deleting R2 makes the run add what is missing once more.
        desired = dataclasses.replace(D, routes=frozenset({new, other}))
        self.k.fail_writes = {('add_route', new)}
        self._run(desired, at=1)
        self._clear_writes()
        report = self._run(desired, at=31)
        self.assertEqual([repr(R2)], report.deleted)
        self.assertEqual([('del_route', R1), ('add_route', new),
                          ('add_route', R1), ('del_route', R2)],
                         self._writes())
        self.assertEqual(1, len(report.errors))
        self._assert_mentions(repr(new), report.errors)
        self.assertEqual({R1, other}, self.st.routes)
        # The next run tries again.
        self.k.fail_writes = set()
        self._run(desired, at=32)
        self.assertEqual({new, other}, self.st.routes)

    def test_old_route_that_cannot_be_put_back(self):
        new, desired = self._swap()
        self.k.fail_writes = {'add_route'}
        report = self._run(desired)
        self.assertEqual(3, len(report.errors))
        self._assert_mentions('%r: cannot be put back' % R1, report.errors)
        self._assert_mentions('%r: not owned any more' % R1, report.errors)
        # It has been looked up that it is gone.
        self.assertEqual({R2}, self.st.routes)

        # If that is not possible, it may still be there, and ours.
        new, desired = self._swap()
        self.k.fail_writes = {'add_route'}
        with mock.patch.object(self.k, 'routes', side_effect=[
                set(D.routes), kernel.KernelError('gone')]):
            report = self._run(desired)
        self.assertEqual(2, len(report.errors))
        self.assertEqual(D.routes, self.st.routes)
        self.k.fail_writes = set()
        self._run(desired)
        self.assertEqual({new, R2}, self.st.routes)

    def test_old_route_that_cannot_be_removed(self):
        new, desired = self._swap()
        self.k.fail_writes = {'del_route'}
        report = self._run(desired)
        self.assertEqual([('del_route', R1)], self._writes())
        self._assert_mentions(repr(R1), report.errors)
        self.assertEqual(D.routes, self.st.routes)

    def test_old_route_taken_over_by_somebody_else_is_given_up(self):
        new, desired = self._swap()
        self.k.owned_proto.discard(R1)
        report = self._run(desired)
        self._assert_mentions(repr(new), report.conflicts)
        self._assert_mentions('%r: not owned any more' % R1, report.errors)
        self.assertEqual({R1, R2}, self.k.all_routes)
        self.assertEqual({R2}, self.st.routes)
        self._clear_writes()
        report = self._run(desired)
        self._assert_mentions(repr(new), report.conflicts)
        self.assertEqual([], self._writes())

    def test_foreign_route_is_not_swapped(self):
        new, desired = self._swap()
        self.st.routes = {R2}
        report = self._run(desired)
        self.assertEqual([], self._writes())
        self._assert_mentions(repr(R1), report.conflicts)
        self.assertEqual(D.routes, self.k.all_routes)

    def test_route_appearing_during_a_swap_is_not_owned(self):
        new, desired = self._swap()
        self.k.appearing = {new}
        report = self._run(desired)
        self.assertEqual([('del_route', R1), ('add_route', new)],
                         self._writes())
        self.assertEqual([], report.added + report.conflicts + report.errors)
        self.assertEqual({R2}, self.st.routes)

    def test_observe_reports_a_swap_without_writes(self):
        new, desired = self._swap()
        report = self._run(desired, enforce=False)
        self.assertEqual([repr(new)], report.would_add)
        self.assertEqual([repr(R1)], report.would_delete)
        self.assertEqual([], self._writes() + report.errors +
                         report.conflicts)
        self.assertEqual(D.routes, self.st.routes)

    def test_route_is_swapped_although_routes_are_left_out(self):
        new, desired = self._swap()
        report = self._run(desired, enforce=False, automatic_removal=())
        self.assertEqual([repr(R1)], report.would_delete)
        self.assertEqual([], report.manual)
        report = self._run(desired, automatic_removal=())
        self.assertEqual([('del_route', R1), ('add_route', new)],
                         self._writes())
        self.assertEqual([], report.manual + report.held + report.errors)
        self.assertEqual({new, R2}, self.st.routes)
