import sys
from pathlib import Path

import pytest

# The suite imports the unit by name, as a project's own tests would.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "textkit"))

from textkit import divide  # noqa: E402  (a conftest binding a name from the unit)


@pytest.fixture
def divider():
    return divide
