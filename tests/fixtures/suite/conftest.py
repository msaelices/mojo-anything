import sys
from pathlib import Path

# The suite imports the unit by name, as a project's own tests would.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "textkit"))
