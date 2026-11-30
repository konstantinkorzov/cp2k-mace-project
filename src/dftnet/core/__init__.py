"""Core contracts shared by every layer: money, reason codes, ports, config.

This package must not import `protocol`, `chain`, `master`, `worker`, `wallet`
or any top-level project module. The rule is enforced by test/test_imports.py.
"""
