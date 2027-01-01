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
"""The table of pending work.

Event sources write into it, the loop of the agent reads it. An event only
says where to look again, it does not carry the change, so equal events merge
into one entry: any number of them take no more memory than one.
"""

import queue
import threading
import time


class Pending:
    """What the loop has been asked to do and has not taken yet.

    nb_changed() and target_changed() may be called from any thread,
    request_reload() and request_stop() also from a signal handler. Everything
    else is for the one thread that runs the loop.

    :param monotonic: the clock of the "since" times.
    """

    def __init__(self, monotonic=time.monotonic):
        self._monotonic = monotonic
        # Guards _nb_since and _targets. Never held while waiting.
        self._lock = threading.Lock()
        self._nb_since = None
        # target -> (kinds, since)
        self._targets = {}
        # Written without the lock: a signal handler may interrupt the very
        # thread that holds it, or that waits. A threading.Event can deadlock
        # then, SimpleQueue is reentrant.
        self._stopping = False
        self._reload_requested = False
        self._wakeups = queue.SimpleQueue()

    # Writers

    def nb_changed(self):
        """The OVN NB database may have changed."""
        with self._lock:
            if self._nb_since is None:
                self._nb_since = self._monotonic()
        self._wake()

    def target_changed(self, target, kinds):
        """The objects of these kinds at target may have been changed."""
        kinds = frozenset(kinds)
        if not kinds:
            return
        with self._lock:
            pending = self._targets.get(target)
            if pending is None:
                self._targets[target] = (kinds, self._monotonic())
            else:
                self._targets[target] = (pending[0] | kinds, pending[1])
        self._wake()

    def request_reload(self):
        """Ask for the configuration to be read again."""
        self._reload_requested = True
        self._wake()

    def request_stop(self):
        """Ask the loop to end."""
        self._stopping = True
        self._wake()

    def _wake(self):
        # Called after the request is recorded. One item is enough to end the
        # next wait(), whose caller then sees everything recorded so far.
        if self._wakeups.empty():
            self._wakeups.put(None)

    # Reader

    @property
    def stopping(self):
        """Whether request_stop() has been called."""
        return self._stopping

    def take_reload(self):
        """Whether request_reload() has been called since the last time."""
        if not self._reload_requested:
            # Not written: a signal may have come since it was read.
            return False
        self._reload_requested = False
        return True

    @property
    def nb_since(self):
        """When nb_changed() was first called since take_nb(), or None."""
        return self._nb_since

    def take_nb(self):
        """Forget the NB changes so far."""
        with self._lock:
            self._nb_since = None

    def targets(self):
        """The targets that have pending kinds."""
        with self._lock:
            return tuple(self._targets)

    def kinds_since(self, target):
        """The pending kinds of target and since when, or None.

        :returns: (kinds, the time the first of them was recorded).
        """
        with self._lock:
            return self._targets.get(target)

    def take_kinds(self, target, kinds=None):
        """Remove and return pending kinds of target.

        :param kinds: those to take, all if None. The others stay, with the
                      same "since" time.
        """
        with self._lock:
            pending, since = self._targets.pop(target, (frozenset(), None))
            taken = pending if kinds is None else pending & frozenset(kinds)
            if pending - taken:
                self._targets[target] = (pending - taken, since)
            return taken

    def wait(self, timeout):
        """Wait until a writer has been called, at most timeout seconds.

        Returns at once if one has been called since wait() last returned.

        :param timeout: None for no limit, 0 or less not to wait at all.
        """
        try:
            if timeout is not None and timeout <= 0:
                self._wakeups.get_nowait()
            else:
                self._wakeups.get(timeout=timeout)
            # There may be more than one: writers can race in _wake().
            for _ in range(self._wakeups.qsize()):
                self._wakeups.get_nowait()
        except queue.Empty:
            pass
