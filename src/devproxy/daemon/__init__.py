"""Detached ("daemon") mode for `devproxy up`.

`devproxy up <name> --daemon -- CMD` starts the app under a **supervisor
process** that outlives the shell, and returns as soon as the route is
registered and the port answers.

The supervisor lives in `devproxy.daemon.supervisor`.
"""
