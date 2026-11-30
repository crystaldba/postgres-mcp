"""Tests for the read-only annotations the server gives its tools in each access mode."""

import pytest
from mcp.types import ToolAnnotations

from postgres_mcp import server
from postgres_mcp.server import AccessMode
from postgres_mcp.server import register_access_mode_tools

ANALYSIS_TOOLS = [
    "list_schemas",
    "list_objects",
    "get_object_details",
    "analyze_workload_indexes",
    "analyze_query_indexes",
    "analyze_db_health",
    "get_top_queries",
]


def registered(name: str):
    tool = server.mcp._tool_manager.get_tool(name)  # type: ignore
    assert tool is not None, f"{name} is not registered"
    return tool


def annotations(name: str) -> ToolAnnotations:
    result = registered(name).annotations
    assert result is not None
    return result


@pytest.fixture(autouse=True)
def restore_registration():
    yield
    register_access_mode_tools(AccessMode.UNRESTRICTED)


def test_explain_query_is_not_read_only_in_unrestricted_mode():
    register_access_mode_tools(AccessMode.UNRESTRICTED)
    assert annotations("explain_query").readOnlyHint is False
    assert "rolled back" in registered("explain_query").description
    assert annotations("execute_sql").destructiveHint is True


def test_explain_query_is_read_only_in_restricted_mode():
    register_access_mode_tools(AccessMode.RESTRICTED)
    assert annotations("explain_query").readOnlyHint is True
    assert annotations("execute_sql").readOnlyHint is True


def test_registering_again_replaces_the_mode_dependent_tools():
    register_access_mode_tools(AccessMode.RESTRICTED)
    register_access_mode_tools(AccessMode.UNRESTRICTED)
    assert annotations("explain_query").readOnlyHint is False
    assert annotations("execute_sql").readOnlyHint is not True


def test_default_registration_does_not_mark_explain_query_read_only():
    """Before main() selects a mode the server is in its default (unrestricted) mode."""
    assert server.current_access_mode == AccessMode.UNRESTRICTED
    assert annotations("explain_query").readOnlyHint is False


@pytest.mark.parametrize("name", ANALYSIS_TOOLS)
def test_analysis_tools_are_read_only(name):
    assert annotations(name).readOnlyHint is True
