# -*- coding: utf-8 -*-
"""Single, side-effect-free ORM declarative base.

This module must not import application settings, create an engine, read
environment files, connect to a database, or create files/directories.
Runtime database setup and Alembic both import this same Base object.
"""
from sqlalchemy.orm import declarative_base

Base = declarative_base()