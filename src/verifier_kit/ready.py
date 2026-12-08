"""Ways to tell that a service is ready.

Each function returns a callable for the ``ready`` argument of
:meth:`verifier_kit.Session.service`. Any callable that takes the service and returns
a bool works as well.
"""

from __future__ import annotations

import os
import socket
from collections.abc import Callable, Container
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from verifier_kit.service import Service

__all__ = ["output", "path", "port", "url"]

Ready = Callable[["Service"], bool]


def port(number: int, host: str = "127.0.0.1") -> Ready:
    """Ready once a TCP connection to the port is accepted."""

    def check(service: Service) -> bool:
        try:
            with socket.create_connection((host, number), timeout=1):
                return True
        except OSError:
            return False

    return check


def url(address: str, statuses: Container[int] = range(200, 400)) -> Ready:
    """Ready once a GET of the address answers with one of the statuses."""

    def check(service: Service) -> bool:
        from verifier_kit.service import ServiceError, http

        try:
            return http("GET", address, timeout=2).status in statuses
        except ServiceError:
            return False

    return check


def output(text: bytes | str) -> Ready:
    """Ready once the text has appeared on standard output or standard error.

    For a service started with ``pipe=True`` only standard error is searched,
    since its standard output is the conversation itself.
    """
    needle = text.encode() if isinstance(text, str) else text

    def check(service: Service) -> bool:
        seen = service.errors()
        if service._out is not None:
            seen += service.output()
        return needle in seen

    return check


def path(location: str | os.PathLike[str]) -> Ready:
    """Ready once the path exists, such as a socket or a PID file."""

    def check(service: Service) -> bool:
        return os.path.lexists(location)

    return check
