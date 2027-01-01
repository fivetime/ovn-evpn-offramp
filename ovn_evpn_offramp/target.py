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
"""A gateway that the agent manages, and what it knows about it."""

import dataclasses
import math
import time

from ovn_evpn_offramp.backends import base
from ovn_evpn_offramp import config
from ovn_evpn_offramp import model
from ovn_evpn_offramp import reconciler
from ovn_evpn_offramp import state


@dataclasses.dataclass
class Target:
    """The backends, settings, state and reconciler of one gateway."""

    name: str
    settings: model.Settings
    # By kind of object.
    backends: dict[str, base.Backend]
    state: state.State
    reconciler: reconciler.Reconciler
    # The last contents of the OVN NB database used for this target, and the
    # NbClient.sync_id() they had if the last full reconciliation could take
    # them and has completed, otherwise None.
    snapshot: model.Snapshot | None = None
    snapshot_sync_id: object = None
    # When the last full run and the last run that looked at the announcements
    # ended, by the clock of the loop.
    last_full: float = -math.inf
    last_announcements: float = -math.inf

    def distinct_backends(self):
        """Return each backend once, in the order of the kinds."""
        return tuple(dict.fromkeys(self.backends[kind]
                                   for kind in base.KINDS))


def build(name, conf, settings, state_path, backends=None, now=time.time,
          monotonic=time.monotonic):
    """Return a Target.

    :param backends: the Backend for each kind, see Reconciler; by default one
                     instance of each class selected in the configuration.
    :param now: the wall clock and :param monotonic: the monotonic clock of
                the reconciler.
    :raises ValueError: if the configuration or the backends cannot be used.
    """
    if backends is None:
        classes = config.selected_backends(conf)
        instances = {cls: cls.from_conf(conf)
                     for cls in dict.fromkeys(classes.values())}
        backends = {kind: instances[cls] for kind, cls in classes.items()}
    saved = state.State.load(state_path)
    return Target(name, settings, dict(backends), saved,
                  reconciler.Reconciler(backends, saved, now=now,
                                        monotonic=monotonic))
