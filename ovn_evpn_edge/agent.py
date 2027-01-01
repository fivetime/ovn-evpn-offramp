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

Starting, stopping and reloading change nothing by themselves. Only the
reconciler makes the backends change anything, for a difference it has found.
"""

import dataclasses
import logging
import math
import queue
import threading
import time

from ovn_evpn_edge import config
from ovn_evpn_edge import model
from ovn_evpn_edge import nb as nb_module
from ovn_evpn_edge import reconciler
from ovn_evpn_edge import target as target_module

LOG = logging.getLogger(__name__)

# Seconds to wait after a change in the OVN NB database for more of them.
DEBOUNCE = 1.0


def _devices(settings):
    return (set(settings.external_network_devices.values()) |
            {address.device for address in settings.static_gateway_addresses})


@dataclasses.dataclass(frozen=True)
class Options:
    """The options that a reload can change, all from one reading."""

    enforce: bool
    reconcile_interval: int
    announcement_reconcile_interval: int
    hold_time: int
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
                   settings=config.load_settings(conf))

    @property
    def devices(self):
        """The names of the devices the agent may touch."""
        return _devices(self.settings)

    @property
    def guard_gap(self):
        """See Reconciler.run(): long enough for a few missed runs."""
        return max(reconciler.GUARD_GAP,
                   3 * max(self.reconcile_interval,
                           self.announcement_reconcile_interval))


class Agent:
    """Reconciles on changes in the OVN NB database and periodically.

    ``targets`` has the one gateway, named "default". It has one State and one
    Reconciler for the life of the agent: they know what was added even if it
    could not be saved.

    :param nb: the NB client and :param backends: the Backend for each kind,
               see target.build(); the configured ones by default.
    :param now: the wall clock and :param monotonic: the monotonic clock of
                the reconciler.
    """

    def __init__(self, conf, nb=None, backends=None, now=time.time,
                 monotonic=time.monotonic):
        self.conf = conf
        self.options = Options.load(conf)
        self.nb = nb_module.NbClient(conf, self.notify) if nb is None else nb
        self.targets = [target_module.build(
            'default', conf, self.options.settings, conf.state_file,
            backends=backends, now=now, monotonic=monotonic)]
        # Held during a reconciliation.
        self._lock = threading.Lock()

        # Requests to the loop. Each is a flag that is set first, and then an
        # item in the queue to wake the loop up. A signal handler may
        # interrupt the very thread that waits: that can deadlock with a
        # threading.Event, but SimpleQueue.put() is reentrant.
        self._stopping = False
        self._reload_requested = False
        self._changed = False
        self._wakeups = queue.SimpleQueue()

        # Monotonic time for the loop.
        self._change_due = math.inf

    # Requests, from any thread or signal handler

    def notify(self):
        """Tell the loop that the OVN NB database has changed."""
        self._changed = True
        self._wakeups.put(None)

    def request_reload(self):
        """Tell the loop to call reload()."""
        self._reload_requested = True
        self._wakeups.put(None)

    def stop(self):
        """Make run() return, leaving everything configured as it is."""
        self._stopping = True
        self._wakeups.put(None)

    # Work

    def reconcile_once(self, kinds=None):
        """Reconcile now and return the Report.

        With kinds, see Reconciler.run(), this is a partial run: it uses the
        NB data of the last full run. The prefix of a new pool is thus never
        announced before its address is added. The data only counts as
        synchronised while the connection it came from lasts.
        """
        with self._lock:
            options = self.options
            target = self.targets[0]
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
                desired, devices=_devices(target.settings),
                nb_synced=nb_synced, enforce=options.enforce,
                hold_time=options.hold_time, kinds=kinds,
                guard_gap=options.guard_gap)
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

    def _is_reconciled(self):
        """Whether the last full run has used what is in the database now."""
        with self._lock:
            target = self.targets[0]
            sync_id = target.snapshot_sync_id
            if sync_id is None or sync_id != self.nb.sync_id():
                return False
            try:
                return self.nb.snapshot() == target.snapshot
            except RuntimeError:
                return False

    def reload(self):
        """Read the configuration files again and reconcile.

        If anything in them is wrong, all options keep their values.
        """
        try:
            # This warns about changed options that need a restart.
            self.conf.mutate_config_files()
            options = Options.load(self.conf)
        except (Exception, SystemExit) as e:
            LOG.error('configuration not reloaded, the previous one stays in '
                      'effect: %s: %s', type(e).__name__, e)
            return
        with self._lock:
            # No reconciliation sees a part of the new options only.
            self.options = options
            for target in self.targets:
                target.settings = options.settings
        LOG.info('configuration reloaded, mode %s',
                 'enforce' if options.enforce else 'observe')
        self._try_reconcile()

    def _try_reconcile(self, kinds=None, only_if_changed=False):
        """Reconcile unless stopping; log what goes wrong.

        :param only_if_changed: do nothing if the last full run has already
                                seen the same NB data.
        """
        if self._stopping:
            return
        if kinds is None:
            # Before the snapshot is taken: a later change is a new one.
            self._changed = False
            self._change_due = math.inf
        try:
            if only_if_changed and self._is_reconciled():
                return
            self.reconcile_once(kinds)
        except Exception:
            LOG.exception('reconciliation failed, trying again later')
        target = self.targets[0]
        target.last_announcements = time.monotonic()
        if kinds is None:
            target.last_full = target.last_announcements

    def run(self):
        """Work until stop() is called. Can be called once."""
        self.nb.start()
        try:
            while not self._stopping:
                self._step()
        finally:
            LOG.info('stopping, addresses, routes and BGP announcements stay')
            self.nb.stop()

    def _step(self):
        """Do what is due, or wait until something is."""
        if self._reload_requested:
            self._reload_requested = False
            self.reload()
            return
        now = time.monotonic()
        if self._changed and self._change_due == math.inf:
            self._change_due = now + DEBOUNCE
        target = self.targets[0]
        full_due = target.last_full + self.options.reconcile_interval
        announcements_due = (target.last_announcements +
                             self.options.announcement_reconcile_interval)
        if now >= full_due:
            self._try_reconcile()
        elif now >= self._change_due:
            self._try_reconcile(only_if_changed=True)
        elif now >= announcements_due:
            self._try_reconcile(kinds=frozenset({'announcements'}))
        else:
            self._wait(min(full_due, self._change_due,
                           announcements_due) - now)

    def _wait(self, timeout):
        try:
            self._wakeups.get(timeout=timeout)
            # The flags are set by now for all of these.
            while True:
                self._wakeups.get_nowait()
        except queue.Empty:
            pass
