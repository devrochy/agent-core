"""Cuenta del equipo que hace la petición en curso, para dejarla en las auditorías.

La fija quien autentica (panel y app); en un cron o un webhook no hay cuenta y vale `None`. Solo informa quién hizo
algo: no sirve para autorizar.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_cuenta: ContextVar[uuid.UUID | None] = ContextVar("cuenta_actual", default=None)


def cuenta_actual() -> uuid.UUID | None:
    return _cuenta.get()


def fijar_cuenta_actual(admin_id: uuid.UUID | None) -> None:
    """Para quien autentica dentro del propio handler; muere con la petición."""
    _cuenta.set(admin_id)


@contextmanager
def con_cuenta(admin_id: uuid.UUID | None) -> Iterator[None]:
    anterior = _cuenta.get()
    _cuenta.set(admin_id)
    try:
        yield
    finally:
        _cuenta.set(anterior)
