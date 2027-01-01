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

from ovn_evpn_edge import backends as backends_module
from ovn_evpn_edge import config
from ovn_evpn_edge import model
from ovn_evpn_edge import nb as nb_module
from ovn_evpn_edge import reconciler
from ovn_evpn_edge import state

LOG = logging.getLogger(__name__)

# Seconds to wait after a change in the OVN NB database for more of them.
DEBOUNCE = 1.0


@dataclasses.dataclass(frozen=True)
class Options:
    """The options that a reload can change, all from one reading."""

    enforce: bool
    reconcile_interval: int
    frr_reconcile_interval: int
    hold_time: int
    settings: model.Settings

    @classmethod
    def load(cls, conf):
        """Read and check the options.

        :raises ValueError: naming the option that is not valid.
        """
        return cls(enforce=conf.mode == 'enforce',
                   reconcile_interval=conf.reconcile_interval,
                   frr_reconcile_interval=conf.frr_reconcile_interval,
                   hold_time=conf.removal_hold_time,
                   settings=config.load_settings(conf))

    @property
    def devices(self):
        """The names of the devices the agent may touch."""
        return (set(self.settings.external_network_devices.values()) |
                {address.device for address
                 in self.settings.static_gateway_addresses})

    @property
    def guard_gap(self):
        """See Reconciler.run(): long enough for a few missed runs."""
        return max(reconciler.GUARD_GAP,
                   3 * max(self.reconcile_interval,
                           self.frr_reconcile_interval))


def _default_backends(conf):
    """Return the backends by the kinds they serve, one instance each."""
    instances = [backends_module.get_class(name).from_conf(conf)
                 for name in ('kernel', 'frr')]
    return {kind: backend for backend in instances for kind in backend.kinds}


class Agent:
    """Reconciles on changes in the OVN NB database and periodically.

    There is one State and one Reconciler for the life of the agent: they
    know what was added even if it could not be saved.

    :param nb: the NB client and :param backends: the Backend for each kind,
               see Reconciler; the real ones by default.
    :param now: the wall clock and :param monotonic: the monotonic clock of
                the reconciler.
    """

    def __init__(self, conf, nb=None, backends=None, now=time.time,
                 monotonic=time.monotonic):
        self.conf = conf
        self.options = Options.load(conf)
        self.nb = nb_module.NbClient(conf, self.notify) if nb is None else nb
        self.reconciler = reconciler.Reconciler(
            _default_backends(conf) if backends is None else backends,
            state.State.load(conf.state_file), now=now, monotonic=monotonic)
        # Held during a reconciliation.
        self._lock = threading.Lock()
        # The last contents of the OVN NB database seen by this process, and
        # the NbClient.sync_id() they had if the last full reconciliation
        # could take them and has completed, otherwise None.
        self._snapshot = None
        self._snapshot_sync_id = None

        # Requests to the loop. Each is a flag that is set first, and then an
        # item in the queue to wake the loop up. A signal handler may
        # interrupt the very thread that waits: that can deadlock with a
        # threading.Event, but SimpleQueue.put() is reentrant.
        self._stopping = False
        self._reload_requested = False
        self._changed = False
        self._wakeups = queue.SimpleQueue()

        # Monotonic times for the loop.
        self._last_full = self._last_frr = -math.inf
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
            sync_id = self._snapshot_sync_id
            if kinds is None:
                self._snapshot_sync_id = None
                sync_id = self._update_snapshot()
            nb_synced = sync_id is not None and sync_id == self.nb.sync_id()
            desired = None
            if self._snapshot is not None:
                desired = model.compute_desired(self._snapshot,
                                                options.settings)
            report = self.reconciler.run(
                desired, devices=options.devices, nb_synced=nb_synced,
                enforce=options.enforce, hold_time=options.hold_time,
                kinds=kinds, guard_gap=options.guard_gap)
            self._snapshot_sync_id = sync_id
            return report

    def _update_snapshot(self):
        """Take a new snapshot if possible.

        :returns: its sync_id, None if there is no new snapshot.
        """
        # Asked first: if there is a new connection in between, the snapshot
        # is taken for an old one, and not the other way round.
        sync_id = self.nb.sync_id()
        if sync_id is None:
            return None
        try:
            self._snapshot = self.nb.snapshot()
        except RuntimeError as e:
            # The connection was lost since we asked.
            LOG.info('keeping the last OVN NB data: %s', e)
            return None
        return sync_id

    def _is_reconciled(self):
        """Whether the last full run has used what is in the database now."""
        with self._lock:
            sync_id = self._snapshot_sync_id
            if sync_id is None or sync_id != self.nb.sync_id():
                return False
            try:
                return self.nb.snapshot() == self._snapshot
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
        self.options = options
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
        self._last_frr = time.monotonic()
        if kinds is None:
            self._last_full = self._last_frr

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
        full_due = self._last_full + self.options.reconcile_interval
        frr_due = self._last_frr + self.options.frr_reconcile_interval
        if now >= full_due:
            self._try_reconcile()
        elif now >= self._change_due:
            self._try_reconcile(only_if_changed=True)
        elif now >= frr_due:
            self._try_reconcile(kinds=frozenset({'announcements'}))
        else:
            self._wait(min(full_due, self._change_due, frr_due) - now)

    def _wait(self, timeout):
        try:
            self._wakeups.get(timeout=timeout)
            # The flags are set by now for all of these.
            while True:
                self._wakeups.get_nowait()
        except queue.Empty:
            pass
