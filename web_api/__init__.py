"""SC Analysis Engine API package.

Importing anything from this package first makes the model engines and shared
code importable by their bare names, and loads .env, so every route module
sees the same setup however it is imported.
"""

import os
import sys

from dotenv import load_dotenv

_HERE = os.path.dirname(os.path.abspath(__file__))
for _d in ("shared", "lending", "revolving", "rental"):
    sys.path.insert(0, os.path.join(_HERE, "..", _d))
sys.path.insert(0, os.path.join(_HERE, ".."))
# ...and this package's own directory, so modules here (derive_columns,
# cognito, usage_log, fx_history) are importable by the bare name the shared
# code uses - shared/ai_client.py does `from derive_columns import ...`.
sys.path.insert(0, _HERE)

# Secrets and settings (.env) before any module reads them at import.
load_dotenv()
