"""Test support: shorten coinbase maturity for legacy short-chain fixtures.

Production maturity is 30 blocks (consensus). Most unit fixtures build 2-3 block
chains to test signatures, fees, policies and reorgs, not maturity; keeping them
at 30 would require rewriting hundreds of heights. They call `relax()` and the
real rule is covered by attack_suite/test_coinbase_maturity_policy and
test_genesis/genesis tests.
"""


def relax() -> None:
    """Set the imported maturity copies to 1 for the current test process."""
    import sys

    import dftnet.chain as chain

    chain.COINBASE_MATURITY = 1
    for name in ("verify", "txbuild", "queries", "blocks"):
        mod = sys.modules.get(f"dftnet.chain.{name}")
        if mod is not None and hasattr(mod, "COINBASE_MATURITY"):
            mod.COINBASE_MATURITY = 1
