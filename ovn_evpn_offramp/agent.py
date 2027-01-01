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
"""The agent: decides when to reconcile, and with which configuration.

A single thread does all the work. Events only tell it which kinds of objects
of which target to look at again; if one is lost, the periodic runs make up
for it.

Starting, stopping and reloading change nothing by themselves. Only the
reconciler makes the backends change anything, for a difference it has found.
"""

import dataclasses
import functools
import logging
import math
import threading
import time

from ovn_evpn_offramp.backends import base
from ovn_evpn_offramp import config
from ovn_evpn_offramp import events
from ovn_evpn_offramp import model
from ovn_evpn_offramp import nb as nb_module
from ovn_evpn_offramp import reconciler
from ovn_evpn_offramp import target as target_module

LOG = logging.getLogger(__name__)

# Seconds to wait after the first event for more of them.
DEBOUNCE = 1.0
# The longest single wait in seconds. A signal that arrives just as the main
# thread starts to wait does not end the wait.
MAX_WAIT = 1.0

_ANNOUNCEMENTS = frozenset({'announcements'})


def configured_devices(settings):
    """Return the names of the devices the agent may touch."""
    return (set(settings.external_network_devices.values()) |
            {address.device for address in settings.static_gateway_addresses})


@dataclasses.dataclass(frozen=True)
class Options:
    """The options that a reload can change, all from one reading."""

    enforce: bool
    reconcile_interval: int
    announcement_reconcile_interval: int
    hold_time: int
    bulk_hold_time: int
    automatic_removal: frozenset[str]
    settings: model.Settings

    @classmethod
    def load(cls, conf):
        """Read and check the options.

        :raises ValueError: naming the option that is not valid.
        """
        return cls(enforce=conf.mode == 'enforce',
                   reconcile_interval=conf.reconcile_interval,
                   announcement_reconcile_interval=(
                       conf.announcement_reconcile_interval),
                   hold_time=conf.removal_hold_time,
                   bulk_hold_time=conf.bulk_removal_hold_time,
                   automatic_removal=config.load_automatic_removal(conf),
                   settings=config.load_settings(conf))

    @property
    def guard_gap(self):
        """See Reconciler.run(): long enough for a few missed runs."""
        return max(reconciler.GUARD_GAP,
                   3 * max(self.reconcile_interval,
                           self.announcement_reconcile_interval))


class Agent:
    """Reconciles on events and periodically.

    ``targets`` has the one gateway, named "default". It has one State and one
    Reconciler for the life of the agent: they know what was added even if it
    could not be saved.

    :param nb: the NB client and :param backends: the Backend for each kind,
               see target.build(); the configured ones by default.
    :param now: the wall clock and :param monotonic: the monotonic clock of
                the reconciler.
    :param loop_clock: the monotonic clock that decides when to reconcile.
    """

    def __init__(self, conf, nb=None, backends=None, now=time.time,
                 monotonic=time.monotonic, loop_clock=time.monotonic):
        self.conf = conf
        self.options = Options.load(conf)
        # What the loop has been asked to do.
        self.pending = events.Pending(monotonic=loop_clock)
        self._loop_clock = loop_clock
        # When the loop last finished looking at the NB data because of a
        # change, and a run for pending kinds.
        self._nb_checked = -math.inf
        self._kinds_checked = -math.inf
        self.nb = nb_module.NbClient(conf, self.notify) if nb is None else nb
        self.targets = [target_module.build(
            'default', conf, self.options.settings, conf.state_file,
            backends=backends, now=now, monotonic=monotonic)]
        # Keeps reconcile_once() calls of several threads apart, as the
        # Reconciler is not thread-safe. In run() only the thread of the loop
        # takes it. What other threads do needs no lock: the watchers read
        # target.settings, which is only ever replaced as a whole.
        self._lock = threading.Lock()

    # Requests, from any thread; the last two also from a signal handler

    def notify(self):
        """Tell the loop that the OVN NB database has changed."""
        self.pending.nb_changed()

    def target_changed(self, target_name, kinds):
        """Tell the loop that objects of these kinds may have changed.

        Names that do not exist are logged and otherwise ignored.
        """
        if target_name not in {target.name for target in self.targets}:
            LOG.warning('ignoring a change of the unknown target %r',
                        target_name)
            return
        kinds = frozenset(kinds)
        unknown = kinds.difference(base.KINDS)
        if unknown:
            LOG.warning('ignoring a change of unknown kinds at %s: %s',
                        target_name, ', '.join(sorted(map(repr, unknown))))
        self.pending.target_changed(target_name, kinds - unknown)

    def request_reload(self):
        """Tell the loop to call reload()."""
        self.pending.request_reload()

    def stop(self):
        """Make run() return, leaving everything configured as it is.

        A reconciliation that is under way ends before its next change.
        """
        self.pending.request_stop()

    # Work

    def reconcile_once(self, kinds=None, target=None):
        """Reconcile a target, by default the first, and return the Report.

        With kinds, see Reconciler.run(), this is a partial run: it uses the
        NB data of the last full run. The prefix of a new pool is thus never
        announced before its address is added. The data only counts as
        synchronised while the connection it came from lasts.
        """
        with self._lock:
            options = self.options
            target = self.targets[0] if target is None else target
            sync_id = target.snapshot_sync_id
            if kinds is None:
                target.snapshot_sync_id = None
                sync_id = self._update_snapshot(target)
            nb_synced = sync_id is not None and sync_id == self.nb.sync_id()
            desired = None
            if target.snapshot is not None:
                desired = model.compute_desired(target.snapshot,
                                                target.settings)
            report = target.reconciler.run(
                desired, devices=configured_devices(target.settings),
                nb_synced=nb_synced, enforce=options.enforce,
                hold_time=options.hold_time,
                bulk_hold_time=options.bulk_hold_time,
                automatic_removal=options.automatic_removal,
                aggregates=target.settings.aggregate_announcements,
                kinds=kinds, guard_gap=options.guard_gap,
                should_stop=lambda: self.pending.stopping)
            target.snapshot_sync_id = sync_id
            return report

    def _update_snapshot(self, target):
        """Take a new snapshot if possible.

        :returns: its sync_id, None if there is no new snapshot.
        """
        # Asked first: if there is a new connection in between, the snapshot
        # is taken for an old one, and not the other way round.
        sync_id = self.nb.sync_id()
        if sync_id is None:
            return None
        try:
            target.snapshot = self.nb.snapshot()
        except RuntimeError as e:
            # The connection was lost since we asked.
            LOG.info('keeping the last OVN NB data: %s', e)
            return None
        return sync_id

    def _is_reconciled(self, target):
        """Whether its last full run has used what is in the database now."""
        with self._lock:
            sync_id = target.snapshot_sync_id
            try:
                return (sync_id is not None and
                        sync_id == self.nb.sync_id() and
                        self.nb.snapshot() == target.snapshot)
            except RuntimeError as e:
                # The connection was lost; the full run that follows copes.
                LOG.debug('cannot compare the OVN NB data: %s', e)
            except Exception as e:
                LOG.warning('cannot compare the OVN NB data: %s: %s',
                            type(e).__name__, e)
            return False

    def reload(self):
        """Read the configuration files again and reconcile every target.

        If anything in them is wrong, all options keep their values.
        """
        reason = None
        try:
            # Checked first: the next step logs every changed option, and
            # compares with these values the next time.
            Options.load(config.read_again(self.conf))
            # This warns about changed options that need a restart.
            self.conf.mutate_config_files()
            options = Options.load(self.conf)
        except (Exception, SystemExit) as e:
            reason = '%s: %s' % (type(e).__name__, e)
        if reason is not None:
            # Not while the exception is handled: oslo.log would add it again.
            LOG.error('reload rejected, previous configuration stays in '
                      'effect: %s', reason)
            return
        with self._lock:
            # No reconciliation sees a part of the new options only.
            self.options = options
            for target in self.targets:
                target.settings = options.settings
        LOG.info('configuration reloaded, mode %s',
                 'enforce' if options.enforce else 'observe')
        for target in self.targets:
            self._try_reconcile(target)

    def _try_reconcile(self, target, kinds=None):
        """Reconcile unless stopping; log what goes wrong."""
        if self.pending.stopping:
            return
        # Before anything is looked at: a later event asks for another run.
        self.pending.take_kinds(target.name, kinds)
        failed = False
        try:
            self.reconcile_once(kinds, target)
        except Exception:
            LOG.exception('reconciliation failed, trying again later')
            failed = True
        finished = self._loop_clock()
        if kinds is None:
            target.last_full = finished
            # Full runs that keep failing must not put off the runs for the
            # announcements, which may still work.
            if not failed:
                target.last_announcements = finished
        elif 'announcements' in kinds:
            target.last_announcements = finished

    def _watch(self, target):
        """Let the backends of a target that can report changes do so."""
        for backend in target.distinct_backends():
            if not backend.capabilities.notifies:
                continue
            try:
                backend.watch(
                    functools.partial(self.target_changed, target.name),
                    lambda: configured_devices(target.settings))
            except Exception:
                LOG.exception('cannot watch the %s backend, its changes are '
                              'only found by the periodic runs', backend.name)

    def _close(self, target):
        for backend in target.distinct_backends():
            try:
                backend.close()
            except Exception:
                LOG.exception('cannot close the %s backend', backend.name)

    def run(self):
        """Work until stop() is called. Can be called once."""
        self.nb.start()
        try:
            for target in self.targets:
                self._watch(target)
            while not self.pending.stopping:
                self._step()
        finally:
            LOG.info('stopping, addresses, routes and BGP announcements stay')
            try:
                self.nb.stop()
            finally:
                for target in self.targets:
                    self._close(target)

    def _step(self):
        """Do the first thing that is due, or wait until something may be.

        An announcement run that is due lets a check of the NB data and a run
        for pending kinds go first, but each only once: if they take longer
        than DEBOUNCE, the next one may be due as soon as they are finished.
        Only runs that look at the announcements evaluate the delete guards,
        so events must not put them off.
        """
        if self.pending.take_reload():
            self.reload()
            return
        now = self._loop_clock()

        full_due, target = self._first_due(self._full_due)
        if now >= full_due:
            self._try_reconcile(target)
            return

        announcements_due, announcements_target = self._first_due(
            self._announcements_due)
        overdue_since = (announcements_due if now >= announcements_due
                         else math.inf)

        nb_due = self._nb_due()
        if now >= nb_due and self._nb_checked < overdue_since:
            self._check_nb()
            self._nb_checked = self._loop_clock()
            return

        kinds_due, target = self._first_due(self._kinds_due)
        if now >= kinds_due and self._kinds_checked < overdue_since:
            self._try_reconcile(target, self.pending.take_kinds(target.name))
            self._kinds_checked = self._loop_clock()
            return

        if now >= announcements_due:
            self._try_reconcile(announcements_target, _ANNOUNCEMENTS)
            return

        self.pending.wait(min(
            MAX_WAIT,
            min(full_due, nb_due, kinds_due, announcements_due) - now))

    def _check_nb(self):
        """Reconcile the targets that have not seen the current NB data."""
        self.pending.take_nb()
        for target in self.targets:
            if not self._is_reconciled(target):
                self._try_reconcile(target)

    # When something is due, in the time of the loop clock

    def _first_due(self, due):
        """Return the earliest due time of the targets, and its target."""
        target = min(self.targets, key=due)
        return due(target), target

    def _full_due(self, target):
        return target.last_full + self.options.reconcile_interval

    def _announcements_due(self, target):
        return (target.last_announcements +
                self.options.announcement_reconcile_interval)

    def _nb_due(self):
        since = self.pending.nb_since
        return math.inf if since is None else since + DEBOUNCE

    def _kinds_due(self, target):
        pending = self.pending.kinds_since(target.name)
        return math.inf if pending is None else pending[1] + DEBOUNCE
