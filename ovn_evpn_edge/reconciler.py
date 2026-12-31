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
"""Bring the kernel and FRR to the desired state, carefully.

What is missing is added first. Only what the state file records as added by
the agent is ever deleted, and only if all of these agree:

* the OVN NB database is synchronised;
* the object has been unwanted for the hold time;
* it is not one of suspiciously many deletes at once, unless that has been so
  for BULK_PERSIST seconds.
"""

import dataclasses
import ipaddress
import logging
import time

from ovn_evpn_edge import frr as frr_module
from ovn_evpn_edge import kernel as kernel_module

LOG = logging.getLogger(__name__)

# More deletes at once than this, and than half of what the agent owns, are
# refused until they have been due for BULK_PERSIST seconds.
BULK_MIN = 3
BULK_PERSIST = 600

# In the order of adding; deletes go the other way round. These are also the
# names of the attributes of State and Desired.
_KINDS = ('addresses', 'routes', 'networks')

_BACKEND_ERRORS = (kernel_module.KernelError, frr_module.FrrError)

# Report lists that are logged when an entry is new.
_LOGGED = {'added': logging.INFO, 'deleted': logging.INFO,
           'would_add': logging.INFO, 'would_delete': logging.INFO,
           'held': logging.INFO, 'refused': logging.ERROR,
           'conflicts': logging.WARNING, 'errors': logging.ERROR,
           'problems': logging.WARNING}


@dataclasses.dataclass
class Report:
    """What one run saw and did.

    Every list holds sorted, human-readable strings. ``desired`` and
    ``actual`` map 'addresses', 'routes' and 'networks' to such lists;
    ``actual`` is what was there before the run changed anything, without the
    parts that were not or could not be listed.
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
    conflicts: list[str] = dataclasses.field(default_factory=list)
    errors: list[str] = dataclasses.field(default_factory=list)
    problems: list[str] = dataclasses.field(default_factory=list)
    desired: dict | None = None
    actual: dict = dataclasses.field(default_factory=dict)

    def to_dict(self):
        return dataclasses.asdict(self)


def _text(obj):
    """Name an object in a report: a network is a plain prefix."""
    return obj if isinstance(obj, str) else repr(obj)


def _texts(objects):
    return sorted(_text(obj) for obj in objects)


def _scope(obj):
    """Return the device of an object, None for a network."""
    return getattr(obj, 'device', None)


def _covered(prefix, networks):
    """Whether one of the networks equals or contains the prefix."""
    inner = ipaddress.ip_network(prefix)
    return any(inner.version == outer.version and inner.subnet_of(outer)
               for outer in map(ipaddress.ip_network, networks))


class _Actual:
    """What is installed, for the parts that could be listed.

    A part is a kind of object together with a device, or with None for the
    networks. An object of a part that is not listed may or may not exist, so
    it must be neither added nor deleted.
    """

    def __init__(self):
        self._parts = {}

    def set_part(self, kind, scope, objects):
        self._parts[kind, scope] = set(objects)

    def listed(self, kind, obj):
        return (kind, _scope(obj)) in self._parts

    def objects(self, kind):
        """Return the listed objects of a kind, None if no part is listed."""
        parts = [objects for (part_kind, _), objects in self._parts.items()
                 if part_kind == kind]
        return set().union(*parts) if parts else None

    def has(self, kind, obj):
        return obj in self._parts.get((kind, _scope(obj)), ())

    def add(self, kind, obj):
        self._parts[kind, _scope(obj)].add(obj)

    def discard(self, kind, obj):
        self._parts[kind, _scope(obj)].discard(obj)


class Reconciler:
    """Compares the desired state with the kernel and FRR and acts on it.

    Not thread-safe: the caller must not let two runs overlap.
    """

    def __init__(self, kernel, frr, state, now=time.time):
        self.kernel = kernel
        self.frr = frr
        self.state = state
        self._now = now
        self._list = {'addresses': kernel.addresses,
                      'routes': kernel.routes,
                      'networks': lambda _: frr.networks()}
        self._logged = {}

    def run(self, desired, *, devices, nb_synced, enforce, hold_time,
            frr_only=False):
        """Reconcile once and save the state file.

        :param desired: the Desired state, or None if it is not known yet;
                        then what the agent owns is restored and nothing else
                        is done.
        :param devices: names of the devices that may be touched.
        :param nb_synced: whether desired is based on current NB data;
                          nothing is deleted otherwise.
        :param enforce: False to only report what would be done.
        :param hold_time: seconds an object must be unwanted to be deleted.
        :param frr_only: leave the kernel alone, only look at the networks.
        :returns: a Report, which is also in the state file.
        """
        report = Report(time=self._now(), enforce=enforce,
                        nb_synced=nb_synced)
        if self.state.load_error:
            report.errors.append('state file not usable, nothing in it is '
                                 'owned any more: %s' % self.state.load_error)
        if desired is not None:
            report.problems.extend(desired.problems)
            report.desired = {kind: _texts(getattr(desired, kind))
                              for kind in _KINDS}

        actual = self._list_all(devices, frr_only, report)
        for kind in _KINDS:
            objects = actual.objects(kind)
            if objects is not None:
                report.actual[kind] = _texts(objects)
        wanted = self._wanted(desired, actual)
        self._report_unconfigured(wanted, devices, report)

        self._add_missing(wanted, actual, enforce, report)
        if desired is not None and nb_synced:
            unwanted = [(kind, obj) for kind in reversed(_KINDS)
                        for obj in sorted(self._owned(kind) - wanted[kind],
                                          key=repr)
                        if self._configured(obj, devices)]
            if enforce:
                self._delete_unwanted(unwanted, actual, devices, hold_time,
                                      report)
            else:
                report.would_delete.extend(
                    _text(obj) for kind, obj in unwanted
                    if actual.has(kind, obj))
        if enforce:
            self._forget_stale_timers()
        if desired is not None:
            self._report_unannounced(desired, actual, report)

        self._finish(report)
        return report

    def _owned(self, kind):
        return getattr(self.state, kind)

    @staticmethod
    def _configured(obj, devices):
        return _scope(obj) is None or _scope(obj) in devices

    # Looking

    def _list_all(self, devices, frr_only, report):
        actual = _Actual()
        for device in () if frr_only else sorted(devices):
            listed = {}
            try:
                for kind in ('addresses', 'routes'):
                    try:
                        listed[kind] = self._list[kind](device)
                    except kernel_module.DeviceNotFound:
                        raise
                    except kernel_module.KernelError as e:
                        report.errors.append(str(e))
            except kernel_module.DeviceNotFound as e:
                report.errors.append(str(e))
                continue
            for kind, objects in listed.items():
                actual.set_part(kind, device, objects)
        try:
            actual.set_part('networks', None, self._list['networks'](None))
        except frr_module.FrrError as e:
            report.errors.append('frr: %s' % e)
        return actual

    def _wanted(self, desired, actual):
        """Return what should be there, as a set for each kind."""
        source = self.state if desired is None else desired
        wanted = {kind: set(getattr(source, kind)) for kind in _KINDS}
        # What somebody else announces already need not be announced.
        foreign = (actual.objects('networks') or set()) - self.state.networks
        wanted['networks'] = {network for network in wanted['networks']
                              if not _covered(network, foreign)}
        return wanted

    def _report_unconfigured(self, wanted, devices, report):
        for kind in _KINDS:
            for obj in self._owned(kind) | wanted[kind]:
                if not self._configured(obj, devices):
                    report.problems.append('%s: left alone, the device is '
                                           'not configured' % _text(obj))

    @staticmethod
    def _report_unannounced(desired, actual, report):
        networks = actual.objects('networks')
        if networks is None:
            return
        for route in desired.routes:
            if not _covered(route.dst, networks):
                report.problems.append('%s: no BGP network covers the '
                                       'destination, so there is no way back '
                                       'from outside' % _text(route))

    # Adding

    def _add_missing(self, wanted, actual, enforce, report):
        for kind in _KINDS:
            for obj in sorted(wanted[kind], key=repr):
                if not actual.listed(kind, obj):
                    continue
                if kind == 'routes':
                    self._add_route(obj, actual, enforce, report)
                elif actual.has(kind, obj):
                    continue
                elif not enforce:
                    report.would_add.append(_text(obj))
                else:
                    add = (self.kernel.add_address if kind == 'addresses'
                           else self.frr.add_network)
                    self._add(add, kind, obj, actual, report)

    def _add_route(self, route, actual, enforce, report):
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
            add = self.kernel.replace_route
        elif actual.has('routes', route):
            return
        else:
            add = self.kernel.add_route

        if not enforce:
            report.would_add.append(_text(route))
        elif self._add(add, 'routes', route, actual, report):
            # This is now the only route to the destination, so any other one
            # we own is gone. Restoring it later would undo the change.
            for other in {other for other in self.state.routes
                          if other.dst == route.dst and other != route}:
                self.state.routes.discard(other)
            for other in others:
                actual.discard('routes', other)

    def _add(self, add, kind, obj, actual, report):
        """Add an object that is not there and record it as ours."""
        try:
            add(obj)
        except kernel_module.RouteExists as e:
            report.conflicts.append('%s: %s' % (_text(obj), e))
            return False
        except _BACKEND_ERRORS as e:
            report.errors.append('%s: %s' % (_text(obj), e))
            return False
        self._owned(kind).add(obj)
        actual.add(kind, obj)
        report.added.append(_text(obj))
        return True

    # Deleting

    def _delete_unwanted(self, unwanted, actual, devices, hold_time, report):
        """Delete the unwanted objects the guards let through.

        :param unwanted: (kind, object) pairs of what we own, in the order of
                         deletion.
        """
        due = self._due(unwanted, actual, hold_time, report)
        # Objects on unconfigured devices cannot be deleted: leave them out.
        total = sum(self._configured(obj, devices)
                    for kind in _KINDS for obj in self._owned(kind))
        for kind, obj in list(due):
            if actual.listed(kind, obj) and not actual.has(kind, obj):
                LOG.info('%s: not wanted and already gone', _text(obj))
                self._owned(kind).discard(obj)
                due.remove((kind, obj))
        if self._refuse_bulk(due, total, report):
            return

        delete = {'addresses': self.kernel.del_address,
                  'routes': self.kernel.del_route,
                  'networks': self.frr.del_network}
        deleted = []
        for kind, obj in due:
            if not actual.listed(kind, obj):
                continue
            try:
                delete[kind](obj)
            except _BACKEND_ERRORS as e:
                report.errors.append('%s: %s' % (_text(obj), e))
            else:
                deleted.append((kind, obj))
        self._confirm_deleted(deleted, actual, report)

    def _due(self, unwanted, actual, hold_time, report):
        """Update the hold timers and return what has passed the hold time.

        The timers do not depend on what this run can delete: with frr_only,
        the result has kernel objects too, so that the bulk guard sees them.
        If FRR failed, the network timers stay as they are and every unwanted
        network counts, again for the bulk guard.
        """
        timers = self.state.missing_since
        frr_failed = actual.objects('networks') is None
        still = {repr(obj) for _, obj in unwanted}
        if frr_failed:
            still |= {repr(network) for network in self.state.networks}
        for key in set(timers) - still:
            del timers[key]

        due = []
        for kind, obj in unwanted:
            if kind == 'networks' and frr_failed:
                due.append((kind, obj))
                continue
            # Not later than now, should the clock have been set back.
            since = min(timers.get(repr(obj), report.time), report.time)
            timers[repr(obj)] = since
            if report.time - since < hold_time:
                report.held.append('%s: not wanted any more, deleted after '
                                   '%g s' % (_text(obj), hold_time))
            else:
                due.append((kind, obj))
        return due

    def _refuse_bulk(self, due, total, report):
        """Whether these are too many deletes to be believed yet."""
        if len(due) <= max(BULK_MIN, total / 2):
            self.state.bulk_since = None
            return False
        since = self.state.bulk_since
        since = report.time if since is None else min(since, report.time)
        self.state.bulk_since = since
        if report.time - since >= BULK_PERSIST:
            return False
        report.refused.extend(
            '%s: not deleted, %d of %d objects at once are too many; done '
            'if still so after %d s' % (_text(obj), len(due), total,
                                        BULK_PERSIST)
            for _, obj in due)
        return True

    def _confirm_deleted(self, deleted, actual, report):
        """Look again and give up the ownership of what is really gone."""
        failures = {}
        for part in {(kind, _scope(obj)) for kind, obj in deleted}:
            kind, scope = part
            try:
                actual.set_part(kind, scope, self._list[kind](scope))
            except _BACKEND_ERRORS as e:
                failures[part] = e
        for kind, obj in deleted:
            failure = failures.get((kind, _scope(obj)))
            if failure:
                report.errors.append('%s: cannot check that it is deleted: '
                                     '%s' % (_text(obj), failure))
            elif actual.has(kind, obj):
                report.errors.append('%s: still present after delete'
                                     % _text(obj))
            else:
                self._owned(kind).discard(obj)
                report.deleted.append(_text(obj))

    def _forget_stale_timers(self):
        owned = {repr(obj) for kind in _KINDS for obj in self._owned(kind)}
        for key in set(self.state.missing_since) - owned:
            del self.state.missing_since[key]

    # Reporting

    def _finish(self, report):
        """Sort, save and log the report."""
        for name in _LOGGED:
            getattr(report, name).sort()
        self.state.report = report.to_dict()
        try:
            self.state.save()
        except OSError as e:
            report.errors.append('cannot save the state file: %s' % e)
            report.errors.sort()
            self.state.report = report.to_dict()
        else:
            self.state.load_error = None
        for name, level in _LOGGED.items():
            entries = getattr(report, name)
            for entry in entries:
                if entry not in self._logged.get(name, ()):
                    LOG.log(level, '%s: %s', name.replace('_', ' '), entry)
            self._logged[name] = entries
