import pytest

from skillflowiq.context import ContextBudget, size_of
from skillflowiq.discovery import ToolIndex, tokenize, tool_definition
from skillflowiq.errors import BudgetExceeded

DEFS = [tool_definition(n, d, {"type": "object", "properties": {}}) for n, d in [
    ("fs/read_file", "Read a text file"), ("db/runQuery", "Run a SQL query against the warehouse"),
    ("mail/send_message", "Send an email message"), ("cal/create_event", "Create a calendar event")]]


def test_tokenizer_splits_identifiers_and_stems():
    assert tokenize("runQuery read_files") == tokenize("run queries read file") == ["run", "query", "read", "fil"]


@pytest.mark.parametrize("query,tool", [
    ("send an email", "mail/send_message"), ("run sql queries", "db/runQuery"), ("reading files", "fs/read_file")])
def test_ranking(query, tool):
    assert ToolIndex(DEFS).select(query, 2).hits[0].name == tool


def test_trigram_fallback_handles_typos():
    sel = ToolIndex(DEFS).select("calender evnt", 2)
    assert sel.fallback == "trigram" and sel.hits[0].name == "cal/create_event"


def test_a_miss_is_reported_not_padded():
    idx = ToolIndex(DEFS)
    sel = idx.select("zzzz qqqq", 3)
    assert sel.definitions == [] and sel.fallback == "servers" and idx.servers() == ["cal", "db", "fs", "mail"]


def test_budget_drops_definitions_instead_of_overflowing():
    budget = ContextBudget(size_of(DEFS[0]) + 5)
    sel = ToolIndex(DEFS).select("read file send message", 4, budget)
    assert len(sel.definitions) == 1 and sel.dropped_for_budget and budget.total <= budget.limit_bytes


def test_budget_exhaustion_raises():
    budget = ContextBudget(10)
    with pytest.raises(BudgetExceeded):
        budget.charge("skill", "x" * 11)
    assert budget.total == 0 and budget.denied == 1


def test_ranking_is_deterministic():
    assert ToolIndex(DEFS).select("message event", 4).hits == ToolIndex(DEFS).select("message event", 4).hits
