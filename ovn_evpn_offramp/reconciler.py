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
"""Bring what the backends configure to the desired state, carefully.

What is missing is added first. Only what the state file records as added by
the agent is ever deleted, and only if all of these agree:

* the OVN NB database is synchronised;
* the object has been unwanted for the hold time;
* the deletes at once are not suspicious, which they are if they are many, the
  last ones of their kind, or include an address, whose loss would cut off a
  whole pool; unless every one of them has been unwanted for the bulk hold
  time longer than the hold time;
* what replaces it, if anything does, is installed.

An announcement is also unwanted while the operator announces an aggregate of
its pool, if that aggregate is listed in the configuration. It is then deleted
under the same conditions as any other object. It only counts as unwanted for
as long as every run that looks at the announcements has seen the aggregate,
also those that do not evaluate the guards.

The operator can exclude kinds from being deleted. What is unwanted of them is
only reported after the hold time, for a person to remove it. Until it has been
unwanted for the bulk hold time as well, it still counts when the other deletes
are checked for being suspicious: an address that goes makes the announcement
of its pool wait, whoever is to remove the address. After that it does not, or
it would slow down every later change for as long as it is there.
Changes are not affected: a route makes way for a wanted one to the same
destination as always.

A route the agent has added also stays, unchanged, while several routers claim
its destination: a tenant could otherwise take away the route of another one.

A partial run looks at some kinds of objects only and neither adds nor deletes
any others. As deletes have an order, it deletes a kind only if it looks at all
those that go before it as well. One that can delete something evaluates the
guards for the objects of all kinds, or it would delete what a full run has
just refused to. One that cannot leaves the guards and their timers alone.

Only time in which the guards were evaluated counts for both waits: after
a gap of more than GUARD_GAP seconds, unless the caller sets another limit,
they start over. They hold wall clock times, so that they survive a restart,
but are moved along when the wall clock is set.

What the agent has added is recorded at once, before it goes on, so that
little is lost if it is killed. While the state file cannot be saved, nothing
is added that is not in it yet and nothing is deleted.

A run can be told to stop. It then ends before the next change, but never in
the middle of one: a route that has to be removed for another one is not left
out.
"""

import collections
import contextlib
import dataclasses
import ipaddress
import logging
import time

from ovn_evpn_offramp.backends import base

LOG = logging.getLogger(__name__)

# More deletes at once than this, and than half of what the agent owns, are
# refused until each of them has been due for the bulk hold time; see
# _is_bulk() for what else is.
BULK_MIN = 3
# Seconds between two runs that evaluate the delete guards, after which
# nothing is known about the time in between; the default of run().
GUARD_GAP = 180

# Report lists that are logged when an entry is new.
_LOGGED = {'added': logging.INFO, 'deleted': logging.INFO,
           'would_add': logging.INFO, 'would_delete': logging.INFO,
           'held': logging.INFO, 'refused': logging.ERROR,
           'manual': logging.WARNING, 'contested': logging.WARNING,
           'covered': logging.INFO,
           'conflicts': logging.WARNING, 'errors': logging.ERROR,
           'problems': logging.WARNING}


@dataclasses.dataclass
class Report:
    """What one run saw and did.

    Every list holds sorted, human-readable strings. ``desired`` and
    ``actual`` map 'addresses', 'routes' and 'announcements' to such lists;
    ``actual`` is what was there before the run changed anything, without the
    parts that were not or could not be listed. ``manual`` has what the agent
    would delete if it were allowed to delete that kind. ``contested`` has the
    routes of the agent that only stay because several routers claim the
    destination. ``covered`` has the pools that are not to be announced
    because the operator announces an aggregate of them; a run that has not
    listed the announcements does not know of any. ``incomplete`` says why the
    run has not done all it should have, None if it has.
    """

    time: float
    enforce: bool
    nb_synced: bool
    added: list[str] = dataclasses.field(default_factory=list)
    deleted: list[str] = dataclasses.field(default_factory=list)
    would_add: list[str] = dataclasses.field(default_factory=list)
    would_delete: list[str] = dataclasses.field(default_factory=list)
    held: list[str] = dataclasses.field(default_factory=list)
    refused: list[str] = dataclasses.field(default_factory=list)
    manual: list[str] = dataclasses.field(default_factory=list)
    contested: list[str] = dataclasses.field(default_factory=list)
    covered: list[str] = dataclasses.field(default_factory=list)
    conflicts: list[str] = dataclasses.field(default_factory=list)
    errors: list[str] = dataclasses.field(default_factory=list)
    problems: list[str] = dataclasses.field(default_factory=list)
    desired: dict | None = None
    actual: dict = dataclasses.field(default_factory=dict)
    incomplete: str | None = None

    def to_dict(self):
        return dataclasses.asdict(self)


def _text(obj):
    """Name an object in a report: an announcement is a plain prefix."""
    return obj if isinstance(obj, str) else repr(obj)


def _texts(objects):
    return sorted(_text(obj) for obj in objects)


def _scope(obj):
    """Return the device of an object, None for an announcement."""
    return getattr(obj, 'device', None)


def _deletable(kinds):
    """Return the kinds that a run that looks at these kinds may delete.

    Deletes go from the last kind to the first, and what is earlier in that
    order must not be left behind.
    """
    return {kind for i, kind in enumerate(base.KINDS)
            if kinds.issuperset(base.KINDS[i:])}


def _covered(prefix, announcements):
    """Whether one of the announcements equals or contains the prefix."""
    inner = ipaddress.ip_network(prefix)
    return any(inner.version == outer.version and inner.subnet_of(outer)
               for outer in map(ipaddress.ip_network, announcements))


class _Actual:
    """What is installed, for the parts that could be listed.

    A part is a kind of object together with a device, or with None for the
    announcements. An object of a part that is not listed may or may not
    exist, so it must be neither added nor deleted.
    """

    def __init__(self):
        self._parts = {}

    def set_part(self, kind, scope, objects):
        self._parts[kind, scope] = set(objects)

    def drop_part(self, kind, scope):
        del self._parts[kind, scope]

    def listed(self, kind, obj):
        return (kind, _scope(obj)) in self._parts

    def objects(self, kind):
        """Return the listed objects of a kind, None if no part is listed."""
        parts = [objects for (part_kind, _), objects in self._parts.items()
                 if part_kind == kind]
        return set().union(*parts) if parts else None

    def has(self, kind, obj):
        return obj in self._parts.get((kind, _scope(obj)), ())

    def gone(self, kind, obj):
        """Whether it is known not to exist."""
        return self.listed(kind, obj) and not self.has(kind, obj)

    def add(self, kind, obj):
        self._parts[kind, _scope(obj)].add(obj)

    def discard(self, kind, obj):
        self._parts[kind, _scope(obj)].discard(obj)


class Reconciler:
    """Compares the desired state with the actual one and acts on it.

    Not thread-safe: the caller must not let two runs overlap.

    :param backends: maps every kind of base.KINDS, which are also the names
                     of the attributes of State and Desired, to the Backend
                     in charge of it.
    :raises ValueError: if a kind has no backend that serves it, or if its
                        backend does not list it per device although it is
                        managed like that, or the other way round.
    """

    def __init__(self, backends, state, now=time.time,
                 monotonic=time.monotonic):
        for kind in base.KINDS:
            if kind not in backends:
                raise ValueError('no backend for %s' % kind)
            if kind not in backends[kind].kinds:
                raise ValueError('the %s backend has no %s'
                                 % (backends[kind].name, kind))
            reason = base.scope_error(backends[kind], kind)
            if reason:
                raise ValueError(reason)
        self.backends = dict(backends)
        self.state = state
        self._now = now
        self._monotonic = monotonic
        # How far the wall clock was ahead of the monotonic one when the
        # guards were last evaluated by this process.
        self._clock_offset = None
        # Whether a run of this process was given aggregates.
        self._had_aggregates = False
        # By the kinds of a partial run, as such a run does not see
        # everything; None for full runs.
        self._logged = {}
        # Whether the state file could not be saved the last time.
        self._save_failed = False
        # About the current run: whether it has called a backend to change
        # something, whether it may add what is not in the state file yet, and
        # why it has to end, None if it has not.
        self._wrote = False
        self._can_record = True
        self._end_reason = None
        self._should_stop = None

    def run(self, desired, *, devices, nb_synced, enforce, hold_time,
            bulk_hold_time=600, automatic_removal=base.KINDS, aggregates=(),
            kinds=None, guard_gap=GUARD_GAP, should_stop=lambda: False):
        """Reconcile once and save the state file.

        The file is also saved after each object that becomes the agent's.

        A partial run that has written nothing to a backend does not save it
        again only to record that it took place.

        Errors of the backends and of saving the state are reported, not
        raised. Any other exception propagates, and the state is then not
        saved. The caller must keep the same State object, which knows what
        was added so far, and run again.

        :param desired: the Desired state, or None if it is not known yet;
                        then what the agent owns is restored and nothing else
                        is done.
        :param devices: names of the devices that may be touched.
        :param nb_synced: whether desired is based on current NB data;
                          nothing is deleted otherwise.
        :param enforce: False to only report what would be done.
        :param hold_time: seconds an object must be unwanted to be deleted.
        :param bulk_hold_time: seconds on top of hold_time that all objects of
                               a bulk delete must be unwanted.
        :param automatic_removal: the kinds that may be deleted. What is
                                  unwanted of the others is reported as
                                  'manual' and stays, except for a route that
                                  another one to its destination replaces.
                                  Addresses need all other kinds as well.
        :param aggregates: networks that the operator announces for the pools
                           in them. As long as there is an announcement for
                           exactly one of them that is not ours, those of the
                           pools in it are not wanted. None is ever added for
                           an aggregate itself.
        :param kinds: the kinds to look at, a set that is not empty; None for
                      all of them. The others are neither added nor deleted.
                      A kind is only deleted if all that are deleted before
                      it are looked at as well. Without the announcements,
                      which go first, nothing is deleted and the delete
                      guards are not evaluated.
        :param guard_gap: seconds without an evaluation of the delete guards
                          after which their timers start over; must be longer
                          than the interval between runs.
        :param should_stop: called before every listing and every change. Once
                            it returns True, nothing else is looked at or
                            changed, and the report is marked incomplete.
        :returns: a Report. The state file has that of the last full run,
                  which is one with kinds=None, and under 'partial' the last
                  one of the later partial runs for each set of kinds, by
                  their sorted names joined with '+'.
        :raises ValueError: if kinds is empty or has an unknown kind, or if
                            automatic_removal is not possible.
        """
        full = kinds is None
        kinds = frozenset(base.KINDS if kinds is None else kinds)
        if not kinds or not kinds.issubset(base.KINDS):
            raise ValueError('cannot reconcile the kinds %s' % sorted(kinds))
        reason = base.removal_error(automatic_removal)
        if reason:
            raise ValueError('automatic removal: %s' % reason)
        partial = None if full else '+'.join(sorted(kinds))
        with contextlib.ExitStack() as batches:
            for backend in dict.fromkeys(self.backends.values()):
                batches.enter_context(backend.batch())
            return self._run(
                desired, devices, nb_synced, enforce, hold_time,
                bulk_hold_time, automatic_removal, aggregates, kinds, partial,
                guard_gap, should_stop)

    def _run(self, desired, devices, nb_synced, enforce, hold_time,
             bulk_hold_time, automatic_removal, aggregates, kinds, partial,
             guard_gap, should_stop):
        """Do what run() says; partial is None for a full run."""
        self._wrote = False
        self._can_record = True
        self._end_reason = None
        self._should_stop = should_stop
        report = Report(time=self._now(), enforce=enforce,
                        nb_synced=nb_synced)
        # Read together with the time, before anything that takes long.
        clock_offset = report.time - self._monotonic()
        if self.state.load_error:
            report.errors.append('state file not usable, nothing in it is '
                                 'owned any more: %s' % self.state.load_error)
        if enforce and self._save_failed and not self._save(report):
            # Else one more object would be added in every run that the agent
            # may not know of after a restart.
            self._can_record = False
            report.incomplete = ('only restoring objects, the state file '
                                 'cannot be saved')
        if desired is not None:
            report.problems.extend(desired.problems)
            report.desired = {kind: _texts(getattr(desired, kind))
                              for kind in base.KINDS}

        actual = self._list_all(devices, kinds, report)
        for kind in base.KINDS:
            objects = actual.objects(kind)
            if objects is not None:
                report.actual[kind] = _texts(objects)
        wanted = self._wanted(desired)
        covered = self._covered_by_operator(
            desired, wanted['announcements'], aggregates, actual, enforce,
            report)
        wanted['announcements'] -= covered
        never_added = {aggregate.compressed for aggregate in aggregates}
        # Also after a reload that has emptied the list.
        self._had_aggregates |= bool(aggregates)
        if self._had_aggregates and 'announcements' in kinds:
            self._restart_coverage(desired, covered)
        for route in self._contested(desired):
            wanted['routes'].add(route)
            report.contested.append('%s: kept as it is, more than one router '
                                    'claims the destination' % _text(route))
        self._report_unconfigured(wanted, devices, report)

        deletable = _deletable(kinds)
        if enforce and deletable and desired is not None and nb_synced:
            # Also if the run ends before it evaluates the guards: the next
            # one must not count the time before now.
            for kind in base.KINDS:
                for obj in wanted[kind]:
                    self.state.missing_since.pop(repr(obj), None)
        failed_swaps = {}
        gateways = self._pool_gateways(desired)
        failed = self._add_missing(wanted, never_added, actual, enforce,
                                   gateways, failed_swaps, report)
        if (deletable and desired is not None and nb_synced and
                self._can_record and not self._has_to_end()):
            unwanted = [(kind, obj) for kind in reversed(base.KINDS)
                        for obj in sorted(self._owned(kind) - wanted[kind],
                                          key=repr)
                        if self._configured(obj, devices)]
            manual = {(kind, obj) for kind, obj in unwanted
                      if kind not in automatic_removal and
                      not self._is_replaced(kind, obj, wanted)}
            if enforce:
                self._start_guards(report.time, clock_offset, guard_gap)
                if self._delete_unwanted(unwanted, manual, wanted, actual,
                                         devices, deletable, hold_time,
                                         bulk_hold_time, report) and (
                        not self._has_to_end()):
                    # What was in the way of an addition may be gone.
                    failed = self._add_missing(
                        wanted, never_added, actual, enforce, gateways,
                        failed_swaps, report)
            else:
                report.would_delete.extend(
                    _text(obj) for kind, obj in unwanted
                    if kind in deletable and actual.has(kind, obj) and
                    (kind, obj) not in manual)
                self._report_manual(
                    [(kind, obj) for kind, obj in manual
                     if kind in deletable and not actual.gone(kind, obj)],
                    report)
        report.held.extend(failed.held)
        report.conflicts.extend(failed.conflicts)
        report.errors.extend(failed.errors)
        if enforce and deletable:
            self._forget_stale_timers()
        # Not if the announcements may just not have been added yet.
        if desired is not None and self._end_reason is None:
            self._report_unannounced(desired, actual, report)
        if self._end_reason:
            report.incomplete = self._end_reason

        self._finish(report, partial)
        return report

    def _has_to_end(self):
        """Whether nothing else may be looked at or changed in this run."""
        if self._end_reason is None and self._should_stop():
            self._end_reason = 'told to stop'
        return self._end_reason is not None

    def _owned(self, kind):
        return getattr(self.state, kind)

    @staticmethod
    def _configured(obj, devices):
        return _scope(obj) is None or _scope(obj) in devices

    # Looking

    def _list_all(self, devices, kinds, report):
        actual = _Actual()
        kinds = [kind for kind in base.KINDS if kind in kinds]
        scoped = [kind for kind in kinds
                  if kind in self.backends[kind].capabilities.scoped]
        for device in sorted(devices):
            listed = {}
            for kind in scoped:
                if self._has_to_end():
                    return actual
                backend = self.backends[kind]
                try:
                    listed[kind] = backend.list(kind, device)
                except base.ScopeNotFound as e:
                    # Reported once, and nothing on the device is touched.
                    report.errors.append('%s: %s' % (backend.name, e))
                    listed.clear()
                    break
                except base.BackendError as e:
                    report.errors.append('%s: %s' % (backend.name, e))
            for kind, objects in listed.items():
                actual.set_part(kind, device, objects)
        for kind in kinds:
            if kind in scoped:
                continue
            if self._has_to_end():
                break
            backend = self.backends[kind]
            try:
                actual.set_part(kind, None, backend.list(kind, None))
            except base.BackendError as e:
                report.errors.append('%s: %s' % (backend.name, e))
        return actual

    def _list_again(self, kind, scope, actual):
        """Update a part after a change.

        If that fails, the part is no longer listed, so that nothing else is
        changed there in this run.

        :returns: the error, None if there was none.
        """
        try:
            actual.set_part(kind, scope, self.backends[kind].list(kind, scope))
        except base.BackendError as e:
            actual.drop_part(kind, scope)
            return e
        return None

    def _wanted(self, desired):
        """Return what should be there, as a set for each kind.

        What else is there makes no difference here. An announcement of
        somebody else for exactly the same prefix is there already, so it is
        neither added nor owned. A broader one, such as that of a default
        route, does not replace that of a pool: the configuration does not
        tell whether it is really announced, and others may prefer a longer
        prefix. Only the operator can say that it does, see
        _covered_by_operator().
        """
        source = self.state if desired is None else desired
        return {kind: set(getattr(source, kind)) for kind in base.KINDS}

    def _covered_by_operator(self, desired, prefixes, aggregates, actual,
                             enforce, report):
        """Return the pools that the operator announces as a part of others.

        An aggregate only covers pools while there is an announcement for
        exactly it that is not ours: one of ours is that of a pool, and goes
        with it. The agent never adds one for a listed aggregate, not even if
        it is a pool as well: the operator's may only be missing for a moment,
        and could not be told from ours when it is back. For the same reason,
        one that we own is given up once it is gone. Not if it is unwanted,
        or not known to be wanted: then it has to count for the bulk guard,
        and is forgotten like any other that is gone.

        If the announcements are not listed, nothing is known about any
        aggregate. Then no pool is found, which neither adds nor deletes
        anything; see _restart_coverage() for the hold times.

        :param prefixes: those of the pools, as far as they are known.
        """
        announcements = actual.objects('announcements')
        if announcements is None or not aggregates:
            return set()
        foreign = set(map(ipaddress.ip_network,
                          announcements - self.state.announcements))
        # The one that fits best first.
        present = sorted(foreign.intersection(aggregates),
                         key=lambda network: -network.prefixlen)
        covered = set()
        for prefix in prefixes:
            for aggregate in present:
                if _covered(prefix, [aggregate]):
                    covered.add(prefix)
                    report.covered.append('%s: covered by %s'
                                          % (prefix, aggregate))
                    break
        for aggregate in aggregates:
            if aggregate in foreign:
                continue
            text = ('%s: listed in aggregate_announcements, but %%s, so it '
                    'does not cover any pool' % aggregate)
            prefix = aggregate.compressed
            if prefix in announcements:
                report.problems.append(
                    text % 'its "network" statement belongs to the agent')
                continue
            text %= ('it has no "network" statement in the running '
                     'configuration')
            if desired is not None and prefix in desired.announcements and (
                    prefix not in covered):
                if enforce and prefix in self.state.announcements:
                    LOG.info('%s: gone, and left to the operator from now on, '
                             'as it is in aggregate_announcements', prefix)
                    self.state.announcements.discard(prefix)
                text += ('; the pool with the same prefix is not announced, '
                         'as the agent never adds this statement')
            if desired is None:
                text += ('; the pools inside it may be unannounced until '
                         'there is data of the OVN NB database')
            if not self._can_record:
                text += ('; the pools inside it may be unannounced until the '
                         'state file can be saved')
            report.problems.append(text)
        return covered

    def _restart_coverage(self, desired, covered):
        """Start the hold times over that only run because of an aggregate.

        Only an aggregate that every run has seen counts, also those that do
        not evaluate the guards. So this applies to all announcements of ours
        that are not covered now, or may not be, unless they are known to be
        unwanted anyway. It can only delay a delete.
        """
        for prefix in self.state.announcements - covered:
            if desired is None or prefix in desired.announcements:
                self.state.missing_since.pop(repr(prefix), None)

    def _contested(self, desired):
        """Return the routes we own that lead to a contested destination.

        Whatever their next hop is: who came first keeps the traffic.
        """
        if desired is None:
            return set()
        destinations = {route.dst for route in desired.contested}
        return {route for route in self.state.routes - desired.routes
                if route.dst in destinations}

    def _report_unconfigured(self, wanted, devices, report):
        for kind in base.KINDS:
            for obj in self._owned(kind) | wanted[kind]:
                if not self._configured(obj, devices):
                    report.problems.append('%s: left alone, the device is '
                                           'not configured' % _text(obj))

    @staticmethod
    def _report_unannounced(desired, actual, report):
        announcements = actual.objects('announcements')
        if announcements is None:
            return
        for route in desired.routes:
            if not _covered(route.dst, announcements):
                report.problems.append('%s: no BGP announcement covers '
                                       'the destination, so there is no way '
                                       'back from outside' % _text(route))

    # Adding

    @staticmethod
    def _pool_gateways(desired):
        """Return the gateway addresses of each pool, by its prefix."""
        gateways = collections.defaultdict(set)
        for address in () if desired is None else desired.addresses:
            pool = ipaddress.ip_interface(address.cidr).network
            gateways[pool.compressed].add(address)
        return gateways

    def _lacks_gateway(self, prefix, gateways, actual, enforce):
        """Whether the gateway address of a pool to announce is not there.

        Traffic would be drawn here that cannot be delivered. That cannot be
        said of an announcement we own: the address may only be lost for a
        moment, and it would not be withdrawn for that either.
        """
        addresses = gateways.get(prefix)
        if not addresses or prefix in self.state.announcements:
            return False
        for address in addresses:
            if actual.listed('addresses', address):
                there = actual.has('addresses', address)
            else:
                # A partial run has not looked, or the device is missing.
                try:
                    listed = self.backends['addresses'].list(
                        'addresses', address.device)
                except base.BackendError:
                    continue
                there = address in listed
            # Without enforce, it has not been tried to add it.
            if there or not enforce:
                return False
        return True

    def _add_missing(self, wanted, never_added, actual, enforce, gateways,
                     failed_swaps, report):
        """Add what is wanted and not there.

        :param never_added: announcements that are not added even if they are
                            wanted. That does not make them unwanted.
        :param gateways: see _pool_gateways().
        :param failed_swaps: see _add_route(); the same dict for all attempts
                             of a run.
        :returns: a Report with only what is held, the conflicts and the
                  errors, so that those of a first attempt can be dropped for
                  those of a second.
        """
        # The other lists are shared with the report.
        attempt = dataclasses.replace(report, held=[], conflicts=[],
                                      errors=[])
        for kind in base.KINDS:
            for obj in sorted(wanted[kind], key=repr):
                if self._has_to_end():
                    return attempt
                if not actual.listed(kind, obj):
                    continue
                if not self._can_record and obj not in self._owned(kind):
                    continue
                if kind == 'announcements' and obj in never_added:
                    continue
                if kind == 'routes':
                    self._add_route(obj, actual, enforce, failed_swaps,
                                    attempt)
                elif actual.has(kind, obj):
                    continue
                elif kind == 'announcements' and self._lacks_gateway(
                        obj, gateways, actual, enforce):
                    attempt.held.append(
                        '%s: not announced, its gateway address is missing: '
                        '%s' % (obj, ', '.join(_texts(gateways[obj]))))
                elif not enforce:
                    attempt.would_add.append(_text(obj))
                else:
                    self._add(self.backends[kind].add, kind, obj, actual,
                              attempt)
        return attempt

    def _add_route(self, route, actual, enforce, failed_swaps, report):
        """Add a route, or change the one we have to its destination.

        :param failed_swaps: maps the routes for which _swap_route() failed in
                             this run to a Report with the reasons. It is not
                             tried again, as it interrupts the traffic.
        """
        if route in failed_swaps:
            report.conflicts.extend(failed_swaps[route].conflicts)
            report.errors.extend(failed_swaps[route].errors)
            return
        backend = self.backends['routes']
        others = {other for other in actual.objects('routes')
                  if other.dst == route.dst and other != route}
        if others:
            # Only a route of our own on the same device may be changed.
            if (actual.has('routes', route) or len(others) > 1 or
                    not others <= self.state.routes or
                    next(iter(others)).device != route.device):
                report.conflicts.append('%s: there is %s' % (
                    _text(route), ', '.join(_texts(others))))
                return
        elif actual.has('routes', route):
            return

        if not enforce:
            report.would_add.append(_text(route))
            return
        if not others:
            there = self._add(backend.add, 'routes', route, actual, report)
        elif 'routes' in backend.capabilities.replace:
            there = self._add(backend.replace, 'routes', route, actual, report)
        else:
            swap = dataclasses.replace(report, conflicts=[], errors=[])
            # Not ended in between, or there might be no route at all.
            there = self._swap_route(*others, route, actual, swap)
            report.conflicts.extend(swap.conflicts)
            report.errors.extend(swap.errors)
            if not there:
                failed_swaps[route] = swap
        if there:
            for other in others:
                actual.discard('routes', other)

    def _swap_route(self, old, new, actual, report):
        """Replace our route where the backend cannot do it in place.

        This is a change and no withdrawal, so there is no hold time. If the
        new route cannot be added, the old one is put back.

        :returns: whether the new route is there now.
        """
        backend = self.backends['routes']
        self._wrote = True
        try:
            backend.remove('routes', old)
        except base.BackendError as e:
            report.errors.append('%s: cannot be removed for %s: %s' % (
                _text(old), _text(new), e))
            return False
        actual.discard('routes', old)
        if self._add(backend.add, 'routes', new, actual, report):
            return True

        try:
            ours = backend.add('routes', old)
            actual.add('routes', old)
        except base.BackendError as e:
            report.errors.append('%s: cannot be put back: %s' % (_text(old),
                                                                 e))
            # It may be there all the same. Only give it up if it is not.
            failure = self._list_again('routes', old.device, actual)
            ours = failure is not None or actual.has('routes', old)
        if not ours:
            # Either it is gone, or it was not removed or is there again
            # because it is somebody else's.
            report.errors.append('%s: not owned any more, it is gone or '
                                 'somebody else\'s' % _text(old))
            self.state.routes.discard(old)
        return False

    def _add(self, add, kind, obj, actual, report):
        """Add an object that was not there when we looked.

        It becomes ours only if this has created it: somebody else may have
        added the same one in the meantime. That is saved at once, but not
        before: a record of what the agent has not added could later delete
        what somebody else has. If it cannot be saved, the run has to end.

        :param add: the method of the backend that does it.
        :returns: whether the object is there now.
        """
        self._wrote = True
        try:
            created = add(kind, obj)
        except base.Conflict as e:
            report.conflicts.append('%s: %s' % (_text(obj), e))
            return False
        except base.BackendError as e:
            report.errors.append('%s: %s' % (_text(obj), e))
            return False
        actual.add(kind, obj)
        owned = self._owned(kind)
        before = set(owned)
        if created:
            owned.add(obj)
            report.added.append(_text(obj))
        if kind == 'routes':
            # This is now the only route to the destination, so any other one
            # we own is gone. Restoring it later would undo the change.
            owned.difference_update([other for other in owned
                                     if other.dst == obj.dst and other != obj])
        if owned != before and not self._save(report):
            self._end_reason = 'the state file cannot be saved'
        return True

    def _save(self, report):
        """Save the state file, which still has the last report.

        :returns: whether that has worked; if not, it is reported.
        """
        try:
            self.state.save()
        except Exception as e:
            self._save_failed = True
            error = 'cannot save the state file: %s' % e
            if error not in report.errors:
                report.errors.append(error)
            return False
        self._save_failed = False
        return True

    # Deleting

    def _start_guards(self, now, clock_offset, guard_gap):
        """Start the timers over if the guards were not evaluated lately.

        That is also so if the last time is in the future, because the clock
        was set back while the agent was not running.
        """
        self._follow_clock(clock_offset)
        checked = self.state.guard_checked
        if checked is None or not 0 <= now - checked <= guard_gap:
            self.state.missing_since.clear()
        self.state.guard_checked = now

    def _follow_clock(self, offset):
        """Move the timers by what the wall clock was set since last time.

        The time measured with them is then that of the monotonic clock.

        :param offset: how far the wall clock is ahead of that now.
        """
        if self._clock_offset is not None:
            step = offset - self._clock_offset
            timers = self.state.missing_since
            for key in timers:
                timers[key] += step
            if self.state.guard_checked is not None:
                self.state.guard_checked += step
        self._clock_offset = offset

    @staticmethod
    def _is_replaced(kind, obj, wanted):
        """Whether deleting an unwanted object is part of a change.

        That is only so for a route, if there is to be another one to the same
        destination. An address that gets another prefix length does not
        count, as the old network loses its gateway.
        """
        return kind == 'routes' and any(new.dst == obj.dst
                                        for new in wanted[kind])

    @staticmethod
    def _report_manual(objects, report):
        report.manual.extend(
            '%s: unwanted, to be removed by hand (automatic_removal)'
            % _text(obj) for _, obj in objects)

    def _delete_unwanted(self, unwanted, manual, wanted, actual, devices,
                         deletable, hold_time, bulk_hold_time, report):
        """Delete the unwanted objects the guards let through.

        :param unwanted: (kind, object) pairs of what we own, in the order of
                         deletion.
        :param manual: the set of those that only a person may delete.
        :param deletable: the kinds this run may delete. The others only
                          count for the guards.
        :returns: whether something is gone that can be in the way of an
                  addition.
        """
        due = self._due(unwanted, manual, hold_time, bulk_hold_time, report)
        by_hand = [pair for pair in due if pair in manual]
        due = [pair for pair in due if pair not in manual]
        # Objects on unconfigured devices cannot be deleted: leave them out.
        owned = collections.Counter(
            kind for kind in base.KINDS for obj in self._owned(kind)
            if self._configured(obj, devices))
        self._report_manual(
            [(kind, obj) for kind, obj in by_hand
             if kind in deletable and not actual.gone(kind, obj)], report)
        # What is already gone counts as well: that so much is unwanted is
        # what makes the desired state suspicious.
        if self._refuse_bulk(due, by_hand, owned, hold_time, bulk_hold_time,
                             report):
            return False

        # Not earlier, as it must count for the bulk guard until then.
        end = report.time - hold_time - bulk_hold_time
        for kind, obj in by_hand:
            if (kind in deletable and actual.gone(kind, obj) and
                    self.state.missing_since[repr(obj)] <= end):
                self._forget_gone(kind, obj)
        deleted = []
        for kind, obj in due:
            if kind not in deletable or not actual.listed(kind, obj):
                continue
            if actual.gone(kind, obj):
                self._forget_gone(kind, obj)
                continue
            awaited = self._awaited_replacement(kind, obj, wanted, actual)
            if awaited is not None:
                report.held.append('%s: kept until its replacement is '
                                   'installed: %s' % (_text(obj),
                                                      _text(awaited)))
                continue
            if self._has_to_end():
                break
            self._wrote = True
            try:
                self.backends[kind].remove(kind, obj)
            except base.BackendError as e:
                report.errors.append('%s: %s' % (_text(obj), e))
            else:
                deleted.append((kind, obj))
        return self._confirm_deleted(deleted, actual, report)

    def _forget_gone(self, kind, obj):
        LOG.info('%s: not wanted and already gone', _text(obj))
        self._owned(kind).discard(obj)

    @staticmethod
    def _awaited_replacement(kind, obj, wanted, actual):
        """Return what is to replace an unwanted object but is not there.

        That is a route to the same destination, or the same IP address on
        the same device. None if there is no such object, and also if it is
        the unwanted object itself that is in its way.
        """
        if kind == 'announcements':
            return None
        for new in wanted[kind] - {obj}:
            if actual.has(kind, new):
                continue
            if kind == 'routes':
                if new.dst != obj.dst:
                    continue
                # A route on another device cannot be replaced in place.
                others = {route for route in actual.objects('routes')
                          if route.dst == obj.dst}
                in_the_way = new.device != obj.device and others == {obj}
            else:
                ip = ipaddress.ip_interface(obj.cidr).ip
                if (new.device != obj.device or
                        ipaddress.ip_interface(new.cidr).ip != ip):
                    continue
                # A device takes an IPv6 address once, whatever the prefix
                # length, but an IPv4 address once for each length.
                in_the_way = ip.version == 6
            if not (in_the_way and actual.listed(kind, new)):
                return new
        return None

    def _due(self, unwanted, manual, hold_time, bulk_hold_time, report):
        """Update the hold timers and return what has passed the hold time.

        The timers do not depend on what this run can list or delete: the
        result also has objects of the kinds that a partial run leaves alone
        and of those that could not be listed, so that the bulk guard sees
        them. If the announcements could not be listed, one is unwanted only
        if it is not desired.
        """
        timers = self.state.missing_since
        for key in set(timers) - {repr(obj) for _, obj in unwanted}:
            del timers[key]

        for _, obj in unwanted:
            # Not later than now, should the clock have been set back.
            timers[repr(obj)] = min(timers.get(repr(obj), report.time),
                                    report.time)
        # Which one it will be is not known: it depends on what else is due
        # then, see _refuse_bulk().
        rule = 'deleted after %g s' % hold_time
        if bulk_hold_time:
            rule += ', or after %g s if it is part of a bulk removal then' % (
                hold_time + bulk_hold_time)

        due = []
        for kind, obj in unwanted:
            if report.time - timers[repr(obj)] >= hold_time:
                due.append((kind, obj))
                continue
            report.held.append('%s: not wanted any more, %s' % (
                _text(obj), 'to be removed by hand after %g s' % hold_time
                if (kind, obj) in manual else rule))
        return due

    @staticmethod
    def _is_bulk(due, owned):
        """Whether these deletes look like the result of bad data.

        :param owned: how many objects we own of each kind.
        """
        kinds = collections.Counter(kind for kind, _ in due)
        return (len(due) > max(BULK_MIN, owned.total() / 2) or
                kinds['addresses'] > 0 or
                any(count == owned[kind] for kind, count in kinds.items()))

    def _refuse_bulk(self, due, by_hand, owned, hold_time, bulk_hold_time,
                     report):
        """Whether these deletes are not to be believed yet.

        The one that became unwanted last decides. Otherwise bad data could
        benefit from the time that another object has waited, or is stuck.

        :param by_hand: what would be due as well if the agent were allowed to
                        delete it. It can make the deletes bulk, but only as
                        long as a bulk delete would wait for it, and it does
                        not make them wait longer.
        """
        since = self.state.missing_since
        end = report.time - hold_time - bulk_hold_time
        recent = [(kind, obj) for kind, obj in by_hand
                  if since[repr(obj)] > end]
        if not due or not self._is_bulk(due + recent, owned):
            return False
        if max(since[repr(obj)] for _, obj in due) <= end:
            return False
        report.refused.extend(
            '%s: not deleted yet, as an address, all objects of a kind or too '
            'many objects would go (%d of %d); done if still so after %d s'
            % (_text(obj), len(due), owned.total(), bulk_hold_time)
            for _, obj in due)
        return True

    def _confirm_deleted(self, deleted, actual, report):
        """Look again and give up the ownership of what is really gone.

        :returns: whether something is gone that can be in the way of an
                  addition.
        """
        failures = {}
        made_room = False
        for part in {(kind, _scope(obj)) for kind, obj in deleted}:
            failures[part] = self._list_again(*part, actual)
        for kind, obj in deleted:
            failure = failures[kind, _scope(obj)]
            if failure:
                report.errors.append('%s: cannot check that it is deleted: '
                                     '%s' % (_text(obj), failure))
            elif actual.has(kind, obj):
                report.errors.append('%s: still present after delete'
                                     % _text(obj))
            else:
                self._owned(kind).discard(obj)
                report.deleted.append(_text(obj))
                made_room |= kind != 'announcements'
        return made_room

    def _forget_stale_timers(self):
        owned = {repr(obj) for kind in base.KINDS for obj in self._owned(kind)}
        for key in set(self.state.missing_since) - owned:
            del self.state.missing_since[key]

    # Reporting

    def _store(self, report, partial):
        if partial is None:
            self.state.report = {**report.to_dict(), 'partial': {}}
        else:
            self.state.report = {
                **self.state.report,
                'partial': {**self.state.report.get('partial', {}),
                            partial: report.to_dict()}}

    def _finish(self, report, partial):
        """Sort, save and log the report.

        :param partial: names the kinds of a partial run, None for a full run.
        """
        for name in _LOGGED:
            getattr(report, name).sort()
        self._store(report, partial)
        # needs_save() also knows of what an earlier run could not save.
        if not (partial is None or self._wrote or
                self.state.needs_save()) or self._save(report):
            self.state.load_error = None
        else:
            # Whatever it is, what was done must still be reported.
            report.errors.sort()
            self._store(report, partial)
        logged = self._logged.setdefault(partial, {})
        for name, level in _LOGGED.items():
            entries = getattr(report, name)
            for entry in entries:
                if entry not in logged.get(name, ()):
                    LOG.log(level, '%s: %s', name.replace('_', ' '), entry)
            logged[name] = entries
