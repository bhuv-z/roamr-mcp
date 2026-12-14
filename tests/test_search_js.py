import json
import shutil
import subprocess
from pathlib import Path

import pytest

from roamr_mcp.page_scripts import SEARCH_RESULTS


def test_search_results_fallback_keeps_external_paths_and_own_wrappers() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to run the search extractor")
    shim = Path(__file__).with_name("fixtures").joinpath("search_fallback.js").read_text(encoding="utf-8")
    run = subprocess.run(  # noqa: S603 - local Node runs the checked-in shim and extractor only
        [node, "-"],
        input=f"{shim}\nconsole.log(JSON.stringify({SEARCH_RESULTS}));",
        text=True,
        capture_output=True,
        check=True,
        timeout=10,
    )
    assert [item["url"] for item in json.loads(run.stdout)["results"]] == [
        "https://example.com/images/foo",
        "https://example.com/settings",
        "https://example.com/videos",
        "https://example.com/go/foo",
        "https://example.com/?alteredQuery=example",
        "https://duckduckgo.com/url?q=example",
        "https://duckduckgo.com/l/?uddg=example",
        "https://duckduckgo.com/ck/a?u=example",
    ]
