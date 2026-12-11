"""Futuris agent package.

FRG-045: makes ``Futuris.tests`` a distinct pytest package so
``Futuris/tests/conftest.py`` imports as ``Futuris.tests.conftest`` instead of
colliding with the other agents' ``tests.conftest`` in a full-repo run.
"""
