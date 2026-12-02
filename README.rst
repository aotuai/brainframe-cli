==============
BrainFrame CLI
==============

The BrainFrame CLI is a tool for installing and managing a BrainFrame server.

Installation
------------

The recommended installation is the standalone Linux x86_64 executable. It
includes its own Python runtime, so the host Python is not used. Ubuntu is
the officially supported distribution, but other Linux distributions are
expected to work as well.

On Ubuntu:

.. code-block:: bash

    curl -fL https://aotu.ai/releases/brainframe-cli/brainframe -o brainframe
    chmod +x brainframe
    sudo install -m 755 brainframe /usr/local/bin/brainframe
    brainframe --version

Alternative: install with pip
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Pip remains available for environments that prefer Python package management:

.. code-block:: bash

    sudo -H pip3 install brainframe-cli

On systems where pip refuses system-wide installs, use a virtual environment
instead:

.. code-block:: bash

    python3 -m venv my_venv
    source my_venv/bin/activate
    pip3 install brainframe-cli

Upgrading
---------

The standalone CLI can update itself after a new release is published:

.. code-block:: bash

    sudo brainframe self-update

For a pip installation, upgrade with ``pip3 install --upgrade brainframe-cli``
instead.

``brainframe shell`` runs developer tools in a separate Docker image. Set
``BRAINFRAME_SHELL_IMAGE`` to select a newer published image when available.

Usage
-----

To install BrainFrame, simply run the ``install`` command as root:

.. code-block::

    sudo brainframe install

``brainframe uninstall --noninteractive`` skips confirmation and deletes the
server install directory. Add ``--delete-data`` to delete the data directory.

BrainFrame can then be controlled like a normal Docker Compose application
using the ``compose`` command, which can be run from any directory.

.. code-block::

    brainframe compose up -d

The following will show logs,

.. code-block::

    brainframe compose logs -f core journal

How to integrate the following to cleanup logs,

.. code-block::

    sudo truncate -s 0 $(docker inspect --format='{{.LogPath}}' brainframe-core-1 brainframe-journal-1)

HTTPS certificate
~~~~~~~~~~~~~~~~~

``brainframe compose up`` (and so ``update --restart``) makes the https
certificate of the installation in ``<install_path>/certs``: a certificate
authority of this installation (``rootCA.crt``, made once) and a server
certificate signed by it (``bf_server.crt``, made again when the addresses of
the computer change or it is about to expire; running ``http-proxy`` and
``devices`` containers are then started again to use it). The files are made
under a lock, so that two commands at the same time cannot write them twice.
Install ``rootCA.crt`` once in the browser of each computer that uses
BrainFrame (it is also offered by **Apps | Download Certificate**), or on this
computer with ``sudo brainframe certs --trust`` (system store, Chrome, Chromium,
Edge and every Firefox profile of the user; it needs ``certutil`` from the
``libnss3-tools`` package). ``brainframe certs --path``
prints where it is, ``brainframe certs --force`` makes the server certificate
again. ``BRAINFRAME_CERT_NAMES`` adds names or addresses to the certificate.
It needs ``openssl`` on the computer.

An older CLI can start the server with this ``docker-compose.yml``: the files
are then empty placeholder volumes (docker makes nothing in the install path),
and ``http-proxy`` and ``devices`` use the certificates of their images. The
first ``brainframe compose up`` or ``brainframe update --restart`` of this CLI,
by any user of the ``brainframe`` group, makes the certificates and starts those
services again with them (also when the files were made before, by
``brainframe certs``): there is nothing to repair by hand. The CLI sets
``BRAINFRAME_HTTPS_CERT``, ``BRAINFRAME_HTTPS_KEY`` and ``BRAINFRAME_ROOT_CA`` for
every ``compose`` command, which turns the placeholders into bind mounts of the
files (the key of the certificate authority is not mounted anywhere). Only a
``certs`` directory that docker made as root (by an earlier version of this
change) needs ``sudo brainframe certs`` once
(``sudo brainframe certs --install-path PATH`` for a custom install path, since
``sudo`` does not pass ``BRAINFRAME_INSTALL_PATH`` on): it takes the directory
over and gives it to the ``brainframe`` group.

The certificate authority is never replaced on its own: if ``rootCA.crt`` and
``rootCA.key`` do not belong together (or one is missing), the command stops and
says how to recover (restore a backup, or move both files away to make a new
authority, which has to be installed in the browsers again).

``docker-compose.yml`` mounts these files (the CLI gives it their absolute
paths), so a custom or relative install path works. A docker-compose.yml that
mounts them needs this CLI (0.4.0 or later) to use the certificates (an older CLI starts the server with
the certificates of the images). Release in this order:

1. this CLI (0.4.0), and ``brainframe self-update`` on the servers,
2. the images (``brainframe-web`` and the apps with the new Apps menu),
3. the ``docker-compose.yml`` that mounts the certificates.

``brainframe update`` makes the files before it stops the server, and keeps the
server running (with the previous docker-compose.yml) if that fails. An older
CLI cannot do that: update it first.

For more information, take a look at the `Getting Started guide`_.

.. _`Getting Started guide`: https://aotu.ai/docs/getting_started/

Contributing
------------

We happily take community contributions! If there's something you'd like to
work on, but you're not sure how to start, feel free to create an issue on
Github and we'll try to point you in the right direction.

We use a couple formatting tools to keep our code style consistent. If you get
any CI failures, you can run the following commands to automatically format
your code to fit our guidelines:

.. code-block:: bash

    pip install poetry==1.8.3
    poetry install
    poetry run isort .
    poetry run black .

Build one PyPI wheel for Python 3.6–3.12. The wheel records different
dependencies for older and newer Python versions:

.. code-block:: bash

    deployment/ide_cli build wheel-env
    deployment/ide_cli build wheel

To validate the wheel and intended destination without uploading, run
``deployment/ide_cli push wheel --dry-run``. After configuring a TestPyPI token
with ``TWINE_USERNAME`` and ``TWINE_PASSWORD`` or ``~/.pypirc``, run
``deployment/ide_cli push wheel``. Add ``--pypi`` to publish to production PyPI.

Build the PyInstaller standalone Linux executable separately:

.. code-block:: bash

    deployment/ide_cli build pyinstaller-binary-env
    deployment/ide_cli build pyinstaller-binary

This creates ``dist/brainframe``. To publish it to the dev releases bucket,
run ``deployment/ide_cli push pyinstaller-to-aws`` with an AWS profile and
region (pass ``--profile`` and, if needed, ``--region``). ``--profile`` selects
credentials; add ``--prod`` to select the production releases bucket. Run
``deployment/ide_cli push pyinstaller-to-aws --help`` for setup details.

Debian packages use ``build deb-env`` and ``build deb``. That build path is
currently not release-ready.

To remove generated wheels, the standalone executable, Debian packages, and
Debian staging files before a fresh build:

.. code-block:: bash

    deployment/ide_cli clean

``clean`` restores ``brainframe/cli/defaults.yaml`` if it still matches the
system-package copy left by a Debian build. It stops if that file has other
edits. Docker images remain cached; pass ``--no-cache`` to a ``*-env`` build when
testing the image build from scratch.

The wheel build uses one Python 3.12 Docker image and writes one wheel to
``dist/``. Install it for local testing with:

.. code-block:: bash

    pip install dist/brainframe_cli-0.4.0-py3-none-any.whl

Once the Docker environments exist, rerun ``build wheel`` or
``build pyinstaller-binary`` without rebuilding them.

