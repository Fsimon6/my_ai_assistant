# -*- coding: utf-8 -*-
"""
数据库模块
"""
"""Database package.

Importing this package must not create the application engine or read
application settings.  Runtime names are resolved lazily so Alembic can load
the shared ORM Base without importing the runtime database module.
"""
from .orm_base import Base

__all__ = ['Base', 'engine', 'get_db', 'SessionLocal', 'init_db']


def __getattr__(name):
    if name in {'engine', 'get_db', 'SessionLocal', 'init_db'}:
        from . import base as runtime_base

        return getattr(runtime_base, name)
    raise AttributeError("module 'backend.database' has no attribute %r" % name)


def __dir__():
    return sorted(set(globals()) | set(__all__))