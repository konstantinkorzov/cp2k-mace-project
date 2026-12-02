"""The HTTP layer of the master: app, request bodies, guards, routes.

These modules live in the package, not in the entry point, so `dftnet` can be
imported without putting `src/master` on `sys.path`: the entry point only builds
a context per area (`AdminContext`, `ChainContext`, ...), calls `use()` once and
starts uvicorn. FastAPI appears here and nowhere deeper: the master modules
under `dftnet.master.*` stay framework-free.
"""
