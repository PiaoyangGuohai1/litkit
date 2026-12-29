"""Compatibility imports for the project library. All commands share the same configured paths."""

import sys

from ...lib import catalog, cli, files, harvest, init, openalex, paths, salvage

for module in (catalog, cli, files, harvest, init, openalex, paths, salvage):
    sys.modules[f"{__name__}.{module.__name__.split('.')[-1]}"] = module
