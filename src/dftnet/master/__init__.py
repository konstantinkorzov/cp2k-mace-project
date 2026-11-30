"""Master: task queue, verification, blocks, peers, HTTP API.

State and I/O are passed explicitly where possible; `main.py` currently keeps
the process-wide globals and delegates isolated pieces here step by step.
"""
