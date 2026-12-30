import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from helpers import new_home  # noqa: E402


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return new_home(tmp_path)
