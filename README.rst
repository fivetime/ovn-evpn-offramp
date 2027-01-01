=============
ovn-evpn-offramp
=============

ovn-evpn-offramp is a small agent for the egress gateway of an OVN deployment. It
subscribes to the OVN Northbound database and keeps the gateway addresses of
the address pools, the routes to the tenant IPv6 networks and the BGP
``network`` statements of FRR up to date. It never writes to the database, and
it only removes what it added itself. It is derived from ovn-bgp-agent.

The agent reads an INI file given with ``--config-file``; every option is
described in the sample ``etc/ovn-evpn-offramp.conf.sample``. It starts in
``observe`` mode, which only reports the changes it would make, until ``mode``
is set to ``enforce``.

To run the unit tests and the style checks, use ``tox -e py3,pep8``. The
functional tests need root and change network devices, so they must run in a
throwaway network namespace. It has no access to the network, so create the
environment before entering it::

    tox -e functional --notest
    unshare -n .tox/functional/bin/python -m unittest discover \
        -s ovn_evpn_offramp/tests/functional -t .

The tests of the database client need ``ovsdb-server`` and the schema of the
OVN Northbound database, whose path can be given in ``OVN_NB_SCHEMA``; they are
skipped without them.

Deployment
----------

Install the agent into a virtual environment of its own, from a checkout of
this repository::

    python3 -m venv /opt/ovn-evpn-offramp
    /opt/ovn-evpn-offramp/bin/pip install .

Copy ``etc/ovn-evpn-offramp.conf.sample`` to
``/etc/ovn-evpn-offramp/ovn-evpn-offramp.conf`` and replace the example values. Keep
``mode = observe`` for now. ``bgp_as`` in the ``[frr]`` section is the AS
number of the BGP router in the FRR configuration. The agent runs as root
without the right to override file permissions, so root must own the files it
reads, such as the private key.

The ``[offramp]`` options ``address_backend``, ``route_backend`` and
``announcement_backend`` choose what configures the addresses, the routes and
the BGP announcements. The defaults, ``kernel``, ``kernel`` and ``frr``, are
the only choices at present. Changing one needs a restart.
``announcement_reconcile_interval`` sets how often the announcements are
checked.

Optionally, copy ``etc/iproute2/rt_protos.d/ovn-evpn-offramp.conf`` to
``/etc/iproute2/rt_protos.d``. ``ip route`` then shows the protocol number of
the routes of the agent, 201, as ``ovn-evpn-offramp``.

Copy ``etc/systemd/ovn-evpn-offramp.service`` to ``/etc/systemd/system``, then
start the agent, now and at every boot::

    systemctl daemon-reload
    systemctl enable --now ovn-evpn-offramp

See what the agent found and what it would do or has done with::

    /opt/ovn-evpn-offramp/bin/ovn-evpn-offramp \
        --config-file /etc/ovn-evpn-offramp/ovn-evpn-offramp.conf status

It shows the last full run. Later runs that only looked at some kinds of
objects, such as the frequent check of the announcements in FRR, follow as
``partial run for ...``. One that changes nothing and finds the same as the
one before is not recorded again, so the time shown may be that of an earlier
run.

If that is right, set ``mode = enforce``. Changes to the configuration are
applied with ``systemctl reload ovn-evpn-offramp``; if the file is not valid, the
previous configuration stays in effect and an error is logged. Options that
the sample marks as such need a restart instead.

Stopping, restarting, upgrading or reloading the agent never changes the
kernel or FRR by itself. While it is stopped, everything it has added stays.
Only one agent can run with a state file: a second one refuses to start.

Operations
----------

What the agent adds is not in the configuration files of the system, so other
tools can remove it. The agent puts it back, but not at once. The kernel tells
it about changes to the configured devices, which are repaired within about two
seconds. It takes longer if the main routing table is large, as the agent has
to list all of it. While very many routes change, the kernel may drop messages;
the agent then waits up to a minute before it listens again, and the periodic
runs repair what it has missed. FRR does not report changes, so the agent
checks it periodically:

* ``systemctl reload frr`` and a restart of FRR remove the ``network``
  statements of the agent. They are missing until the next check of FRR, up to
  ``announcement_reconcile_interval`` seconds later.
* Recreating the bridge, for example with ``netplan apply``, removes the
  addresses and routes of the agent. They are back about two seconds after the
  bridge is, or with the next full run, up to ``reconcile_interval`` seconds
  later, should the agent have missed the change.

A run that such a change in the kernel causes only adds and repairs. It never
deletes anything and does not affect the delays below; deletes are left to the
other runs.

If another program keeps removing the addresses or routes that the agent adds,
the agent now adds them again every second or two instead of once a minute, and
identical log lines of consecutive runs are suppressed: find the other program
and stop it from doing so.

Some deletes are delayed or not done at all:

* The gateway address of a pool is only removed after ``removal_hold_time``
  plus ten minutes. The same holds if everything the agent owns of a kind
  (addresses, routes or announcements), or a large part of all it owns, is to go at
  once: that looks more like bad data than like a change. Every object in the
  batch, which is all that is due at the time, must have been unwanted for the
  hold time plus ten minutes, so one that joins later makes all of them wait
  again. Until then the status lists them under ``refused``.
* If tenant networks of several routers overlap, no new route is added for
  them. A route that the agent has added before stays as it is until the
  overlap is gone, and is listed under ``contested``; the routers are named
  under ``problems``.

The state file decides what may be removed:

* If it is lost or damaged, everything the agent has added so far is permanent:
  the agent takes it for the work of somebody else and never deletes it.
  Remove what is not needed any more by hand.
* If the agent is killed between adding a route and saving the file, that route
  does not belong to it either. It is never removed, and shows as a permanent
  conflict once the route should have another next hop. Find the routes with
  ``ip route show proto 201`` and ``ip -6 route show proto 201``, compare them
  with ``owned`` in the status, and delete those that are missing there.
* FRR does not record who has entered a ``network`` statement. If you enter one
  again that the agent owns, for example to add a route-map, it still belongs
  to the agent, which removes it with ``no network`` when the pool is gone.
