from importlib.metadata import version

import py_brave_mcp


def test_version_matches_metadata() -> None:
    assert py_brave_mcp.__version__ == version("py-brave-mcp")
