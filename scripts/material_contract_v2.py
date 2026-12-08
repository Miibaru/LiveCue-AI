"""Compatibility facade for the canonical application contract; no execution."""
import sys as _sys
from pathlib import Path as _Path
_root=str(_Path(__file__).resolve().parents[1])
if _root not in _sys.path:_sys.path.insert(0,_root)
from backend.livecue.application.presentation_contract import *  # Preserve legacy public imports and type identity.
