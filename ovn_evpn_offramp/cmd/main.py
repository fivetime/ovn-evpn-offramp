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
"""The ovn-evpn-offramp command."""

import datetime
import fcntl
import os
import signal
import sys
import time

from oslo_config import cfg
from oslo_log import log as logging

from ovn_evpn_offramp import agent
from ovn_evpn_offramp.backends import base
from ovn_evpn_offramp import config
from ovn_evpn_offramp import nb
from ovn_evpn_offramp import state

_COMMAND = cfg.StrOpt('command', positional=True, required=False,
                      choices=['status'],
                      help='"status" prints the last report of the agent '
                           'instead of running it.')

_LISTS = ('added', 'deleted', 'would_add', 'would_delete', 'held', 'refused',
          'manual', 'contested', 'covered', 'conflicts', 'errors', 'problems')


def _check_tls_files(ovn):
    for name in ('ovn_nb_private_key', 'ovn_nb_certificate',
                 'ovn_nb_ca_cert'):
        path = ovn[name]
        if not path:
            raise ValueError('[ovn] %s is not set, an ssl remote needs it'
                             % name)
        try:
            with open(path, 'rb') as f:
                f.read(1)
        except OSError as e:
            raise ValueError('[ovn] %s: %s' % (name, e)) from e


def check_config(conf):
    """Check all that the agent needs to run.

    :raises ValueError: with a message for the user.
    """
    for backend in dict.fromkeys(config.selected_backends(conf).values()):
        backend.check_config(conf)
    if nb.uses_tls(nb.parse_remotes(conf.ovn.ovn_nb_connection)):
        _check_tls_files(conf.ovn)
    agent.Options.load(conf)


def take_lock(state_file):
    """Make sure that no other agent uses the state file.

    Two agents would undo what the other does and overwrite its records.

    :returns: an open file. The lock is held until it is closed.
    :raises ValueError: with a message for the user.
    """
    path = state_file + '.lock'
    try:
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        lock = open(path, 'w', opener=lambda name, flags: os.open(
            name, flags, 0o600))
    except OSError as e:
        raise ValueError('cannot open the lock file: %s' % e) from e
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        lock.close()
        if isinstance(e, BlockingIOError):
            raise ValueError('another ovn-evpn-offramp is running (lock %s)'
                             % path) from e
        raise ValueError('cannot lock %s: %s' % (path, e)) from e
    return lock


def install_signal_handlers(a):
    """Let the signals of systemd set the flags of the agent."""
    signal.signal(signal.SIGHUP, lambda signum, frame: a.request_reload())
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda signum, frame: a.stop())


def _format_time(timestamp, now):
    if timestamp is None:
        return 'unknown'
    text = datetime.datetime.fromtimestamp(timestamp).astimezone().isoformat(
        timespec='seconds')
    return '%s (%d s ago)' % (text, now - timestamp)


def _format_list(name, entries):
    return ['%s: %d' % (name, len(entries)),
            *('  - %s' % entry for entry in entries)]


def _format_objects(name, objects):
    """Format lists of addresses, routes and announcements as one list."""
    return _format_list(name, [entry for kind in base.KINDS
                               for entry in objects.get(kind, ())])


def _format_run(report):
    """Format what full and partial runs have in common.

    Fields may be missing, if another version of the agent wrote the report.
    """
    mode = {True: 'enforce', False: 'observe'}.get(report.get('enforce'))
    nb_synced = {True: 'true', False: 'false'}.get(report.get('nb_synced'))
    lines = ['mode: %s' % (mode or 'unknown'),
             'nb_synced: %s' % (nb_synced or 'unknown')]
    if report.get('incomplete'):
        lines.append('incomplete: %s' % report['incomplete'])
    for name in _LISTS:
        lines += _format_list(name, report.get(name) or ())
    return lines


def format_status(report, now, owned=None):
    """Format the report in a state file for people.

    :param now: the current time, for the age of the report.
    :param owned: what the agent has added, as lists of strings under
                  'addresses', 'routes' and 'announcements'.
    """
    if set(report) - {'partial'}:
        lines = ['time: %s' % _format_time(report.get('time'), now),
                 *_format_run(report)]
        if report.get('desired') is None:
            lines.append('desired: not known yet')
        else:
            lines += _format_objects('desired', report['desired'])
        lines += _format_objects('actual', report.get('actual') or {})
    else:
        lines = ['no report of a full reconciliation yet']
    if owned is not None:
        lines += _format_objects('owned', owned)
    # Later runs that only looked at some kinds of objects.
    for kinds, run in sorted((report.get('partial') or {}).items()):
        lines.append('partial run for %s: %s' % (
            kinds.replace('+', ', '), _format_time(run.get('time'), now)))
        lines += ['  ' + line for line in _format_run(run)]
    return '\n'.join(lines)


def _fail(message, code):
    print('ovn-evpn-offramp: %s' % message, file=sys.stderr)
    return code


def _status(path):
    """Print the state file, which is only read."""
    st = state.State.load(path)
    if st.load_error:
        return _fail('cannot use the state file: %s' % st.load_error, 1)
    if not os.path.exists(path):
        return _fail('%s: no such file, the agent has not run yet' % path, 1)
    owned = {
        'addresses': sorted(map(repr, st.addresses)),
        'routes': sorted(map(repr, st.routes)),
        'announcements': sorted(st.announcements)}
    print(format_status(st.report, time.time(), owned))
    return 0


def main(argv=None):
    """Run the agent or print its status; return the exit status."""
    conf = cfg.ConfigOpts()
    config.register_opts(conf)
    logging.register_options(conf)
    conf.register_cli_opt(_COMMAND)
    try:
        config.init(sys.argv[1:] if argv is None else argv, conf)
        if conf.command == 'status':
            return _status(conf.state_file)
        # The default action ends the process, and systemd takes that for a
        # normal exit and does not restart it.
        early_reloads = []
        signal.signal(signal.SIGHUP,
                      lambda signum, frame: early_reloads.append(signum))
        logging.setup(conf, 'ovn-evpn-offramp')
        check_config(conf)
        lock = take_lock(conf.state_file)
    except (cfg.Error, ValueError) as e:
        return _fail(' '.join(str(e).split()), 2)

    with lock:
        a = agent.Agent(conf)
        install_signal_handlers(a)
        if early_reloads:
            a.request_reload()
        a.run()
    return 0
