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
functional tests need root and change network devices, so they must run in a
throwaway network namespace. It has no access to the network, so create the
environment before entering it::

    tox -e functional --notest
    unshare -n .tox/functional/bin/python -m unittest discover \
        -s ovn_evpn_edge/tests/functional -t .

The tests of the database client need ``ovsdb-server`` and the schema of the
OVN Northbound database, whose path can be given in ``OVN_NB_SCHEMA``; they are
skipped without them.

Deployment
----------

Install the agent into a virtual environment of its own, from a checkout of
this repository::

    python3 -m venv /opt/ovn-evpn-edge
    /opt/ovn-evpn-edge/bin/pip install .

Copy ``etc/ovn-evpn-edge.conf.sample`` to
``/etc/ovn-evpn-edge/ovn-evpn-edge.conf`` and replace the example values. Keep
``mode = observe`` for now. The agent runs as root without the right to
override file permissions, so root must own the files it reads, such as the
private key.

Copy ``etc/systemd/ovn-evpn-edge.service`` to ``/etc/systemd/system``. The unit
has no ``[Install]`` section, so ``systemctl enable`` does not work; this
starts the agent at boot instead::

    systemctl daemon-reload
    systemctl add-wants multi-user.target ovn-evpn-edge.service
    systemctl start ovn-evpn-edge

See what the agent found and what it would do or has done with::

    /opt/ovn-evpn-edge/bin/ovn-evpn-edge \
        --config-file /etc/ovn-evpn-edge/ovn-evpn-edge.conf status

If that is right, set ``mode = enforce``. Changes to the configuration are
applied with ``systemctl reload ovn-evpn-edge``; if the file is not valid, the
previous configuration stays in effect and an error is logged. Options that
the sample marks as such need a restart instead.

Stopping, restarting, upgrading or reloading the agent never changes the
kernel or FRR by itself. While it is stopped, everything it has added stays.
