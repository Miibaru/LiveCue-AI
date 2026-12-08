"""Explicit collection-time skips for optional, separately provisioned runtimes."""
import importlib.util
import unittest

def require_dependencies(*names):
    missing=[name for name in names if importlib.util.find_spec(name) is None]
    if missing:raise unittest.SkipTest('Optional test dependencies unavailable: '+', '.join(missing)+'; no installation performed')
