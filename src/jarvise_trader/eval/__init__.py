"""Offline eval library for Hermes S4-off.

Importing this package does not read the environment, open a database, or
contact the network. Outcome rows live in ``outcomes`` so a later arm adapter
can import cards and history without importing them.
"""
