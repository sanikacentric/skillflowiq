import pytest

from skillflowiq.contracts import parse_contract, resolve_refs
from skillflowiq.errors import ContractInvalid

BASE = "apiVersion: skillflowiq/v1\nskill: a\nversion: 1.0.0\ntools: [s/a]\nsteps:\n"


@pytest.mark.parametrize("steps", [
    "  - {id: a, tool: s/b}",                                                   # undeclared tool
    "  - {id: a, tool: s/a}\n  - {id: a, tool: s/a}",                           # duplicate id
    "  - {id: a, tool: s/a, needs: [zzz]}",                                     # unknown dependency
    "  - {id: a, tool: s/a, needs: [b]}\n  - {id: b, tool: s/a, needs: [a]}",    # cycle
    "  - {id: a, tool: s/a}\n  - {id: b, tool: s/a, args: {x: $steps.a.output.y}}",  # hidden data dependency
    "  - {id: a, tool: s/a, surprise: 1}",                                      # unknown field
    "  - {id: a, tool: s/a, output_schema: {type: nonsense}}",                  # invalid JSON Schema
])
def test_bad_contracts_are_rejected(steps):
    with pytest.raises(ContractInvalid):
        parse_contract(BASE + steps + "\n")


def test_unsafe_yaml_is_rejected():
    with pytest.raises(ContractInvalid):
        parse_contract("!!python/object/apply:os.system ['true']")


def test_references_resolve_whole_values_only():
    out = {"a": {"list": [{"v": 3}], "t": "$inputs.secret"}}
    assert resolve_refs({"x": ["$steps.a.output.list.0.v"]}, {}, out) == {"x": [3]}
    assert resolve_refs("$run.id", {}, {}, "r1") == "r1"
    assert resolve_refs("text $inputs.p", {"p": "X"}, {}) == "text $inputs.p"
    # tool output that looks like a reference stays plain data
    assert resolve_refs("$steps.a.output.t", {"secret": "S"}, out) == "$inputs.secret"
    with pytest.raises(ContractInvalid):
        resolve_refs("$inputs.none", {}, {})


def test_graph_queries():
    c = parse_contract(BASE + "  - {id: a, tool: s/a}\n  - {id: b, tool: s/a, needs: [a]}\n  - {id: c, tool: s/a, needs: [b]}\n")
    assert c.ancestors("c") == {"a", "b"} and c.descendants("a") == {"b", "c"} and c.topological() == ["a", "b", "c"]
