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
and **announcements**:

+------------------+--------------------------+-------------------------+-----------------------+
| Backend          | Gateway Addresses        | Tenant IPv6 Routes      | Pool Announcements    |
+==================+==========================+=========================+=======================+
| kernel / FRR     | Kernel bridge            | Kernel routing table    | FRR                   |
+------------------+--------------------------+-------------------------+-----------------------+
| VPP / Bird       | VPP L3 (Bird ``vppevpn``)| VPP FIB (Bird ``vppfib``)| Bird                 |
+------------------+--------------------------+-------------------------+-----------------------+
| Physical switch  | Switch L3 interface      | Switch static routes    | Switch BGP            |
+------------------+--------------------------+-------------------------+-----------------------+

Highlights
==========

* **Pluggable backends per object kind**: independently assign ``addresses``,
  ``routes``, and ``announcements`` to backends via configuration
  (``[edge] address_backend / route_backend / announcement_backend``).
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

Meta
====

* Free software: Apache-2.0 license
* Source: https://github.com/fivetime/ovn-evpn-offramp
* Forked from: https://github.com/openstack/ovn-bgp-agent
