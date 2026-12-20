"""The scratch gate's check."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import calc

assert calc.average([1, 2, 3]) == 2
print("CHECK OK")
