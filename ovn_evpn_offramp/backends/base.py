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
"""The interface between the agent and what it configures.

A backend is in charge of one or more kinds of objects on a target. All its
methods but the notifications of ``watch`` are called from a single thread.
Every backend has to keep these rules:

* ``add`` and ``remove`` have taken effect when they return; a backend that
  has to wait for a confirmation waits, and raises if none comes.
* Objects of somebody else are left alone.
* Neither ``close``, the end of the process nor a lost connection changes the
  set of objects on the target.
* The running configuration of a target is never saved as its startup
  configuration.
* Exception messages do not quote the configuration of the target, which may
  hold secrets.
"""

import contextlib
import dataclasses

# Additions go in this order, deletions in the reverse order.
KINDS = ('addresses', 'routes', 'announcements')
# The kinds the agent manages device by device.
DEVICE_KINDS = ('addresses', 'routes')


class BackendError(Exception):
    """A backend operation failed."""


class ScopeNotFound(BackendError):
    """The device named as the scope does not exist."""


class Conflict(BackendError):
    """A different object of somebody else is in the same place."""


@dataclasses.dataclass(frozen=True)
class Capabilities:
    """What the agent has to know to treat a backend differently.

    :param replace: the kinds that can be replaced in place.
    :param scoped: the kinds that are listed per device: those of
                   DEVICE_KINDS that the backend serves, and no others.
    :param notifies: whether ``watch`` sends notifications. The agent only
                     calls it if this is True.
    """

    replace: frozenset[str] = frozenset()
    scoped: frozenset[str] = frozenset()
    notifies: bool = False


def removal_error(kinds):
    """Say why the agent cannot remove just these kinds by itself.

    :returns: the reason, None if there is none.
    """
    if 'addresses' in kinds and not set(KINDS).issubset(kinds):
        return ('addresses can only be listed together with routes and '
                'announcements: without its gateway address, a pool must not '
                'stay announced or have routes through it')
    return None


def scope_error(backend, kind):
    """Say why the agent cannot use a backend for a kind it serves.

    The agent lists the kinds of DEVICE_KINDS device by device and the others
    as a whole.

    :param backend: a Backend or its class.
    :returns: the reason, None if there is none.
    """
    scoped = kind in backend.capabilities.scoped
    if scoped == (kind in DEVICE_KINDS):
        return None
    return 'the %s backend %s %s per device' % (
        backend.name, 'lists' if scoped else 'does not list', kind)


class Backend:
    """Base class of the backends."""

    name: str
    kinds: frozenset[str] = frozenset()
    capabilities: Capabilities = Capabilities()

    @classmethod
    def check_config(cls, conf):
        """Check the configuration of this backend.

        :raises ValueError: if it cannot be used.
        """

    @classmethod
    def from_conf(cls, conf):
        """Return an instance set up from the configuration."""
        return cls()

    @contextlib.contextmanager
    def batch(self):
        """Return a context manager for the calls of one reconciliation.

        Within it, a backend may look once at the target and use that for
        several changes, as long as it allows for those it makes itself. What
        could overwrite or remove an object of somebody else needs a new look.
        """
        yield

    def list(self, kind, scope):
        """Return the set of objects that exist, never a partial one.

        :param scope: a device name, or None for a kind that is not scoped.
        :raises ScopeNotFound: if the device does not exist.
        """
        raise NotImplementedError

    def add(self, kind, obj):
        """Add an object.

        :returns: True if this call created it, False if it already existed
                  exactly like this. A backend that cannot tell returns True.
        :raises Conflict: if a different object is in the same place.
        """
        raise NotImplementedError

    def replace(self, kind, obj):
        """Replace an object in place, for the kinds that support it.

        :returns: a bool with the same meaning as that of ``add``: True if
                  this call put the object there, False if it already existed
                  exactly like this. The agent records the object as its own
                  only if it is True.
        :raises Conflict: if the object to replace is somebody else's.
        """
        raise NotImplementedError

    def remove(self, kind, obj):
        """Remove an object; do nothing if it is not there.

        An object that can be told to be somebody else's is left in place
        without an error.
        """
        raise NotImplementedError

    def watch(self, notify, devices):
        """Start watching the target.

        Only called if ``capabilities.notifies`` is True; other backends need
        not have it.

        :param notify: called with the kinds that may have changed, from any
                       thread.
        :param devices: returns the device names configured at the moment.
        """

    def close(self):
        """Release connections and threads without changing the target."""
