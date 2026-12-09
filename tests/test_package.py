from importlib.metadata import version

import roamr_mcp


def test_version_matches_metadata() -> None:
    assert roamr_mcp.__version__ == version("roamr-mcp")
