================
ovn-evpn-offramp
================

**ovn-evpn-offramp** is a declarative egress gateway reconciler between an OVN
overlay and underlay backends (**kernel/FRR**, **VPP/Bird**, or **physical
switches**).

It acts as the first-hop handoff point from the OVN overlay into the underlay
network, managing three object kinds -- **addresses**, **routes**, and
**announcements** -- while leaving outer border responsibilities (DDoS
scrubbing, ISP peering, upstream routing) to dedicated border devices.

.. code-block:: text

    OVN Overlay (NB DB)
            | (read-only watch + snapshots)
    +-------v-----------------------------------+
    |            ovn-evpn-offramp               |
    |  Reconciler + Safety Guards + Event Loop  |
    +-------+---------------+-------------------+
            |               |
    +-------v---+     +-----v-------+
    |  kernel   |     |     frr     |   (pluggable across kernel/FRR,
    | addr/route|     | announce    |    VPP/Bird, and physical switches)
    +-----------+     +-------------+

Backends
========

Every backend manages the same three object kinds -- **addresses**, **routes**,
and **announcements**. Only kernel / FRR is implemented so far; the other two
rows are planned:

+-----------------+---------------------------+---------------------------+--------------------+
| Backend         | Gateway addresses         | Tenant IPv6 routes        | Pool announcements |
+=================+===========================+===========================+====================+
| kernel / FRR    | Kernel bridge             | Kernel routing table      | FRR                |
+-----------------+---------------------------+---------------------------+--------------------+
| VPP / Bird      | VPP L3 (Bird ``vppevpn``) | VPP FIB (Bird ``vppfib``) | Bird               |
+-----------------+---------------------------+---------------------------+--------------------+
| Physical switch | Switch L3 interface       | Switch static routes      | Switch BGP         |
+-----------------+---------------------------+---------------------------+--------------------+

Highlights
==========

* **Pluggable backends per object kind**: independently assign ``addresses``,
  ``routes``, and ``announcements`` to backends via configuration
  (``[offramp] address_backend / route_backend / announcement_backend``).
  Adding a new backend only requires implementing the ``Backend`` interface
  and passing the contract test suite.
* **Event-driven reconciliation**: backend watches (e.g. netlink for
  ``kernel``) trigger debounced re-reconciles within seconds when external
  changes occur, backed by periodic full reconciles as a safety net.
* **Strict safety guards**: ownership tracking, delayed deletion, bulk-change
  protection, strict deletion order (announcements -> routes -> addresses),
  and read-only OVN NB access. Never saves running config as startup config
  and never modifies objects it does not own.
* **Multi-target architecture**: each target maintains its own backends,
  settings, state file, and reconciler, sharing a single OVN NB snapshot.

Configuration
=============

The agent reads an INI file given with ``--config-file``; every option is
described in the sample ``etc/ovn-evpn-offramp.conf.sample``. It starts in
``observe`` mode, which only reports the changes it would make, until ``mode``
is set to ``enforce``.

The agent announces every address pool by a ``network`` statement of its own.
If you announce an aggregate of several pools yourself, list it in
``[offramp] aggregate_announcements``, for example::

    aggregate_announcements = 198.51.100.0/24, 2001:db8:1::/48

The agent then does not announce the pools that equal or lie inside such a
prefix, as long as the running configuration of FRR has a ``network`` statement
for exactly that prefix that is not from the agent. A broader statement that is
not listed makes no difference, and a default route cannot be listed.

Before you list an aggregate, put its ``network`` statement and whatever FRR
needs to really announce it, such as a blackhole route for exactly that prefix,
into ``frr.conf``, not only into the running configuration. The agent relies on
that and never adds the statement. See `Operations`_ for what happens when it
is missing.

Deployment
==========

The installation needs ``git``, as the version comes from the git checkout (a
copy of the files without ``.git`` cannot be installed), ``python3-venv``, and
access to PyPI or to a mirror that has the wheels. Install the agent into a
virtual environment of its own, from a checkout of this repository::

    python3 -m venv /opt/ovn-evpn-offramp
    /opt/ovn-evpn-offramp/bin/pip install .

Copy ``etc/ovn-evpn-offramp.conf.sample`` to
``/etc/ovn-evpn-offramp/ovn-evpn-offramp.conf`` and replace the example values.
Keep ``mode = observe`` for now. ``bgp_as`` in the ``[frr]`` section is the AS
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

Before the switch to ``enforce``:

* Compare the prefix lengths of the gateway addresses with those on the
  device. ``observe`` lists a gateway address under ``would_add`` even if the
  same address is there with another prefix length. Only ``enforce`` reports
  the error.
* Count the routes in the main routing table, with
  ``ip route show table main | wc -l`` and the same for ``ip -6``. A large one
  makes the agent slow, see `Operations`_.

If all is right, set ``mode = enforce``. Changes to the configuration are
applied with ``systemctl reload ovn-evpn-offramp``. If anything in the file is
wrong, none of it is: the log has an error, ``reload rejected, previous
configuration stays in effect``, and the reason. ``systemctl reload`` returns 0
all the same, as it only sends a signal. Look at the log, and at ``mode`` in
the ``status``. Options that the sample marks as such need a restart instead.
If a file changes between the check and the apply of a reload, or a logging
option of the new file cannot be applied, the ``changed from`` lines in the log
may name values that are not in effect: the values in effect are the ones of
the last reload that was not rejected.

Stopping, restarting, upgrading or reloading the agent never changes the kernel
or FRR by itself. If it is stopped while it is making changes, it finishes the
one at hand, and the last report is marked ``incomplete``. While it is stopped,
everything it has added stays, unless something else removes it: see below for
``netplan apply`` and FRR. Only one agent can run with a state file: a second
one refuses to start.

Operations
==========

What the agent adds is not in the configuration files of the system, so other
tools can remove it. The agent puts it back, but not at once. The kernel tells
it about changes to the configured devices, which are repaired within about two
seconds. It takes longer if the main routing table is large, as the agent has
to list all of it. While very many routes change, the kernel may drop messages;
the agent then waits up to a minute before it listens again, and the periodic
runs repair what it has missed. FRR does not report changes, so the agent
checks it periodically:

* ``systemctl reload frr`` and a restart of FRR remove the ``network``
  statements of the agent. No pool is announced by it until the next check of
  FRR, up to ``announcement_reconcile_interval`` seconds later; 12.6 seconds
  were measured with the default of 15.
* On a bridge that netplan or systemd-networkd manages, every ``netplan apply``
  and every restart of systemd-networkd, also by a package upgrade, removes
  all addresses and routes that networkd has not configured itself. That is so
  even if nothing has changed, and the bridge is not created anew. The pools
  have no gateway until the agent has put them back, in about a second while it
  runs. While it is stopped, they stay gone.

  Two settings together keep both: ``ManageForeignRoutes=no`` in the
  ``[Network]`` section of ``networkd.conf``, and ``KeepConfiguration=static``
  in the ``[Network]`` section of the ``.network`` file of the bridge. netplan
  generates that file, so use a drop-in file for it. This is what was measured
  with systemd 259, for ``netplan apply`` and a restart of networkd:

  ==============================================  =========  ======
  Setting                                         Addresses  Routes
  ==============================================  =========  ======
  default                                         lost       lost
  ``ManageForeignRoutes=no`` alone                lost       kept
  ``KeepConfiguration=static`` alone              kept       lost
  both                                            kept       kept
  ==============================================  =========  ======

  Together with ``ManageForeignRoutes=no``, ``KeepConfiguration=yes`` or
  ``critical: true`` in the netplan file keeps both as well. Another version
  may behave differently, so check it again with the one on the gateway before
  the addresses are taken out of the netplan file. There is no setting
  ``ManageForeignAddresses=``.
* On a gateway with FRR, set ``ManageForeignNextHops=no`` next to
  ``ManageForeignRoutes=no`` in ``networkd.conf``, whether the agent runs or
  not. Without it, systemd-networkd deletes the nexthop objects of zebra
  whenever it configures the link they are on again: at a ``netplan apply``, a
  restart of networkd, a ``networkctl reconfigure`` of that link, or a
  ``networkctl reload`` after its file has changed. Also after
  ``netplan generate`` alone, which writes all files anew. The kernel then
  drops the IPv4 BGP routes that use them without telling zebra, which goes on
  showing them as installed: they do not come back. This was seen with
  systemd 259 and FRR 10.7, with IPv4 routes over an IPv6 link-local next hop;
  the IPv6 routes were back within seconds. Configuring only the bridge of the
  pools again does not do it.

  The setting is read only when networkd starts, not at ``networkctl reload``.
  Write it first and then restart networkd: that restart already keeps the
  nexthops. To put lost routes back without a restart of FRR, add each one
  again as zebra had it, for example
  ``ip route replace PREFIX nhid ID proto bgp metric 20``, with the prefixes
  from ``vtysh -c 'show ip route bgp json'`` and the ID from ``ip nexthop``.
* Taking an address out of the netplan file removes it once, even with
  ``KeepConfiguration=``. The running agent adds it back in about a second and
  owns it from then on. There is a trap: if networkd is restarted within about
  a second after the agent has added an IPv6 address, networkd treats that
  address as foreign. With ``KeepConfiguration=`` the address then survives the
  removal from the netplan file, and the agent does not own it. Check ``owned``
  in the ``status`` after that step.
* If the bridge is deleted and created again, the addresses and routes are back
  about two seconds after it is, or with the next full run, up to
  ``reconcile_interval`` seconds later, should the agent have missed the
  change.

``write memory``, and anything else that saves the running configuration of
FRR, also stores the ``network`` statements of the agent in ``frr.conf``. After
a restart of FRR they come back from there. If the agent has removed one in the
meantime, it takes that for the work of somebody else and never removes it.
Check ``frr.conf`` after such a save: a ``network`` statement in it that
``status`` lists under ``owned`` was added by the agent, so remove it from the
file.

A run that such a change in the kernel causes only adds and repairs. It never
deletes anything and does not affect the delays below; deletes are left to the
other runs.

If another program keeps removing the addresses or routes that the agent adds,
the agent now adds them again every second or two instead of once a minute:
find the other program and stop it from doing so. The log does not show how
often that happens. An entry that the run before had as well is not logged
again, so the log cannot be used to count repairs.

The agent reads the main routing table once for all routes that it adds in a
run. If somebody else adds a route to the same destination after that, but with
another metric, the agent does not notice it before the next run and adds its
own beside it. The other route is not changed. The next run reports the
conflict if the other route leads through the same device; one through another
device is not reported. A route with the same metric makes the kernel refuse
that of the agent. Before the agent changes or deletes a route, it always looks
again.

With a large main routing table that takes time. Adding and repairing reads the
table a few times per run, but each route whose next hop changes and each route
that is removed reads it once more. Nothing else is repaired meanwhile, and the
announcements are not checked. Measured with FRR 10.7.1:

===========================================  ============  =============
Routes in the main routing table             5,000         50,000
===========================================  ============  =============
Each changed next hop or removed route       about 0.8 s   about 8 s
A full run with nothing to do                about 1 s     about 11 s
===========================================  ============  =============

So count the routes in the main routing table before the switch to
``enforce``.

The agent keeps the routes it lists in memory for a moment. It was measured to
use 52 MiB with a small main routing table, 94 MiB with 5,000 routes and
364 MiB with 50,000, and up to 579 MiB after many of these had changed. A later
measurement gave about 95 MiB with 5,000 routes and 400 MiB with 50,000. It
does not give the memory back when the routes are gone.

Some changes, deletes above all, are delayed or not done at all:

* The gateway address of a pool is only removed after ``removal_hold_time``
  plus ``bulk_removal_hold_time``, which is ten minutes by default. The same
  holds if everything the agent owns of a kind (addresses, routes or
  announcements), or a large part of all it owns, is to go at once: that looks
  more like bad data than like a change. Every object in the batch, which is
  all that is due at the time, must have been unwanted for the sum of both
  times, so one that joins later makes all of them wait again. Until then the
  status lists them under ``refused``. If a reload shortens
  ``bulk_removal_hold_time``, what has already waited that long is removed at
  once.
* An empty or wiped OVN NB database looks as if nothing were wanted any more.
  With the defaults, removals start about 630 seconds after that, with the
  announcements; in a test the first one came after 632 seconds. Entries under
  ``refused``, which are errors in the log, are the signal to act on before:
  raise an alert for them.
* Only the kinds listed in ``automatic_removal`` are removed, by default all.
  Leave ``addresses`` out, for example, so that the gateway address of a pool
  is never withdrawn without a person. Objects of the other kinds stay until
  somebody removes them by hand. The status lists them under ``manual``, after
  ``removal_hold_time`` in ``enforce`` mode and at once, like
  ``would_delete``, in ``observe`` mode.

  * ``addresses`` can only be listed together with ``routes`` and
    ``announcements``. Otherwise a pool could stay announced, and attract
    traffic, without its gateway address. The agent does not start with such a
    list, and a reload rejects it.
  * What becomes unwanted together with an address that is left to a person
    waits as long as it does by default. The address counts as a part of a bulk
    removal until it has been unwanted for ``removal_hold_time`` plus
    ``bulk_removal_hold_time``, and no longer after that. What becomes unwanted
    later than the address can thus go sooner than it does by default, but
    never before its own ``removal_hold_time``.
  * There is one exception, which is a change and no removal: a route whose
    destination is wanted with another next hop or device is replaced or moved
    whatever the option says. If the new route cannot be added after the old
    one is gone, the error is reported and every run tries again to add it.
  * If ``addresses`` is left out, an address whose prefix length has changed is
    not replaced. Remove the old one by hand. Where it is in the way of the new
    one, as with IPv6, the error is repeated until then.
  * If you list a kind again, what has waited long enough is removed at once.

* While the data of the OVN NB database is not synchronised, nothing is deleted
  and ``refused`` and ``manual`` are empty in the status. They come back
  afterwards, but only after ``removal_hold_time`` if the gap was so long that
  the waiting times start over, which is three minutes or more.
* A pool is not announced for the first time while its gateway address is
  missing and cannot be added, and is listed under ``held``. An announcement
  that is there already is not withdrawn for that reason.
* Listing an aggregate in ``aggregate_announcements`` withdraws what the agent
  has announced of the pools in it, once the aggregate has its statement in
  FRR. That is a removal like any other: it waits for ``removal_hold_time``,
  and for ``bulk_removal_hold_time`` as well if it is a bulk one, and is left
  to a person if ``announcements`` is not in ``automatic_removal``. Until then
  the status lists these pools as not wanted any more. All pools that are in an
  aggregate are under ``covered``, for the runs that have looked at FRR.

  * The agent never adds or removes your statement for the aggregate. It must
    be in ``frr.conf``, or it is lost when FRR restarts.
  * The agent only looks at the statement. Whether FRR really announces the
    aggregate is for you to check.
  * If the statement is missing, the agent announces the pools inside the
    aggregate itself from the next check of FRR on, and ``problems`` in the
    status and the log names the aggregate. There are three exceptions, in
    which a pool may be unannounced: if the agent was restarted and has no data
    of the OVN NB database yet, until it has; while the state file cannot be
    saved; and while the gateway address of the pool is missing. ``problems``
    says so in the first two cases. In the third, the pool is under ``held``.
  * A pool that equals the aggregate is not announced at all while the
    statement is missing, as the agent never adds a statement for a listed
    aggregate.
  * To remove an aggregate without a gap for the pools inside it, take it out
    of the list first, reload, and remove the statement when the pools are
    announced.
  * The waiting time of a pool starts over whenever a check finds the aggregate
    missing or cannot ask FRR. That also holds in ``observe`` mode and while
    the OVN NB database cannot be reached. If FRR cannot be asked, nothing is
    announced or withdrawn. If the agent is restarted and has no data of the
    OVN NB database yet, the waiting time of the announcements of pools that
    are really gone starts over as well, as long as any aggregate is listed.
    That only delays their removal.
  * If you list a prefix that the agent already announces, and its statement is
    not in ``frr.conf``, the next restart or reload of FRR leaves that pool
    unannounced until somebody adds the statement or takes the prefix off the
    list.
  * If the agent already announces a pool that equals the aggregate, that
    statement belongs to the agent, even if you enter it again. It covers no
    other pool, ``problems`` says so, and the agent removes it when the pool is
    gone. It cannot be handed over to you without a gap. This is the shortest
    one, usually below ``announcement_reconcile_interval``: put the statement
    into ``frr.conf``, list the aggregate and reload the agent, in ``enforce``
    mode. Then enter ``no network`` for it in the running configuration, wait
    until ``owned`` in the status does not list it any more, and enter the
    statement again at once.

* If tenant networks of several routers overlap, no new route is added for
  them. A route that the agent has added before stays as it is until the
  overlap is gone, and is listed under ``contested``; the routers are named
  under ``problems``.

The state file decides what may be removed:

* If it is lost or damaged, everything the agent has added so far is permanent:
  the agent takes it for the work of somebody else and never deletes it.
  Remove what is not needed any more by hand.
* The file is saved after each object that the agent adds. Should it be killed
  in the instant between the two, that one address, route or announcement does
  not belong to it either. The instant was measured to be about 3 ms for an
  address or a route and 25 to 30 ms for an announcement, and at most the one
  object at hand is concerned. It is never removed, and a route shows as a
  permanent conflict once it should have another next hop. Find the routes with
  ``ip route show proto 201`` and ``ip -6 route show proto 201``, compare them
  with ``owned`` in the status, and delete those that are missing there. For
  addresses and announcements, compare ``ip address`` and the running
  configuration of FRR with ``owned``.
* If the file cannot be saved, for example because the disk is full, the run
  ends with an error. The following ones only restore what is in the file, and
  neither add anything new nor remove anything, until it can be saved again.
* FRR does not record who has entered a ``network`` statement. If you enter one
  again that the agent owns, for example to add a route-map, it still belongs
  to the agent, which removes it with ``no network`` when the pool is gone.

Tests
=====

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

Meta
====

* Free software: Apache-2.0 license
* Source: https://github.com/fivetime/ovn-evpn-offramp
* Derived from https://github.com/openstack/ovn-bgp-agent. The purpose and the
  code are different by now and upstream is no longer followed; the old code
  is only in the git history.
