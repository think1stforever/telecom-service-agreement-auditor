import sys
from pathlib import Path

DB_ROOT = Path(__file__).resolve().parent.parent

if str(DB_ROOT) not in sys.path:
    sys.path.insert(0, str(DB_ROOT))
