import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from perturb.adapters.mcp import operations

FIXTURE = json.loads(
    (Path(__file__).resolve().parents[2] / "conformance/mcp-tools.json").read_bytes()
)


def _refusal(action):
    """The message of the ValueError ``action`` raises; fails by assertion when it raises none."""
    try:
        action()
    except ValueError as error:
        return str(error)
    raise AssertionError("not refused")


def _accepted(action):
    """What ``action`` returns; fails by assertion when it raises a ValueError."""
    try:
        return action()
    except ValueError as error:
        raise AssertionError(f"refused: {error}") from error


@pytest.mark.parametrize("case", FIXTURE["accepted"], ids=lambda c: c["about"][:40])
def test_operations_follow_the_read_only_hint(case):
    derived = _accepted(
        lambda: operations(case["tools"], registered=case["registered"])
    )
    assert list(derived.items()) == list(case["operations"].items())


@pytest.mark.parametrize("case", FIXTURE["rejected"], ids=lambda c: c["about"])
def test_lists_that_cannot_be_operations_are_refused(case):
    _refusal(lambda: operations(case["tools"], registered=case["registered"]))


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


@pytest.mark.parametrize("cursor", ["next_cursor", "nextCursor"])
def test_sdk_pages_give_the_operations_of_their_wire_form(cursor):
    # Every page of a paged result as the mcp package's ListToolsResult, which
    # names the cursor next_cursor from 2.0 and nextCursor before.
    case = FIXTURE["accepted"][-2]

    def tool(wire):
        hint = (wire.get("annotations") or {}).get("readOnlyHint")
        annotations = SimpleNamespace(read_only_hint=hint)
        return SimpleNamespace(name=wire["name"], annotations=annotations)

    def page(wire, last):
        listed = [tool(t) for t in wire["tools"]]
        return SimpleNamespace(tools=listed, **{cursor: last})

    pages = [page(p, p.get("nextCursor")) for p in case["tools"]]
    derived = _accepted(lambda: operations(pages, registered=case["registered"]))
    assert list(derived.items()) == list(case["operations"].items())
    unstated = _refusal(lambda: operations([page(p, None) for p in case["tools"]]))
    assert unstated.startswith("Only the last page")
    more = _refusal(lambda: operations([page(p, "more") for p in case["tools"]]))
    assert "one page of several" in more
