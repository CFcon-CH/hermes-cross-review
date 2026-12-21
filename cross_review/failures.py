"""Failures of a host dependency that a hook contains and then fails closed on."""

import sys


def contained():
    """Return the exception types to catch around a dependency call.

    Hermes' ConfigBackendUnavailable is a SystemExit subclass on purpose, so
    ``except Exception`` misses it. If it was raised, its module is loaded.
    A plain SystemExit, a host shutdown, still propagates.
    """
    backend = sys.modules.get('hermes_cli.config_backend')
    return Exception, getattr(backend, 'ConfigBackendUnavailable', Exception)
