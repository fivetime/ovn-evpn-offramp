=============
ovn-evpn-edge
=============

ovn-evpn-edge is a small agent for the egress gateway of an OVN deployment. It
subscribes to the OVN Northbound database and keeps the gateway addresses of
the address pools, the routes to the tenant IPv6 networks and the BGP
``network`` statements of FRR up to date. It never writes to the database, and
it only removes what it added itself. It is derived from ovn-bgp-agent.

The agent reads an INI file given with ``--config-file``; every option is
described in the sample ``etc/ovn-evpn-edge.conf.sample``. It starts in
``observe`` mode, which only reports the changes it would make, until ``mode``
is set to ``enforce``.

To run the unit tests and the style checks, use ``tox -e py3,pep8``. The
functional tests need root and change network devices, so run them in a
throwaway network namespace: ``unshare -n tox -e functional``.
