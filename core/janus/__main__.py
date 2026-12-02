"""Entry point for ``python -m janus``, the module form of the console script.

An installed wheel without the ``janus`` console script on ``PATH`` can still
run every command as ``python -m janus <command>``; ``janus.cli`` owns the app.
"""

from .cli import app

app()
