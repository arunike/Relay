import sys
from pathlib import Path

# Relay runs as plain scripts, not an installed package, so tests reach src/ by path.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
