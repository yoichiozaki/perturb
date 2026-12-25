import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from perturb.adapters.mcp import operations

FIXTURE = json.loads(
    (Path(__file__).resolve().parents[2] / "conformance/mcp-tools.json").read_bytes()
)


@pytest.mark.parametrize("case", FIXTURE["accepted"], ids=lambda c: c["about"][:40])
def test_operations_follow_the_read_only_hint(case):
    derived = operations(case["tools"], registered=case["registered"])
    assert list(derived.items()) == list(case["operations"].items())


@pytest.mark.parametrize("case", FIXTURE["rejected"], ids=lambda c: c["about"])
def test_lists_that_cannot_be_operations_are_refused(case):
    with pytest.raises(ValueError):
        operations(case["tools"], registered=case["registered"])


@pytest.mark.parametrize("hint", ["read_only_hint", "readOnlyHint"])
def test_sdk_objects_give_the_operations_of_their_wire_form(hint):
    # The mcp package's Tool has read_only_hint from 2.0 and readOnlyHint before.
    case = FIXTURE["accepted"][0]

    def tool(wire):
        annotations = wire.get("annotations")
        if annotations is not None:
            annotations = SimpleNamespace(**{hint: annotations.get("readOnlyHint")})
        return SimpleNamespace(name=wire["name"], annotations=annotations)

    listed = [tool(wire) for wire in case["tools"]["tools"]]
    result = SimpleNamespace(tools=listed, next_cursor=None)
    for tools in (listed, result):
        derived = operations(tools, registered=case["registered"])
        assert list(derived.items()) == list(case["operations"].items())
    with pytest.raises(ValueError, match="one page"):
        operations(SimpleNamespace(tools=listed, next_cursor="page-2"))
