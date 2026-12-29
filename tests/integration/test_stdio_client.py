import shutil
from datetime import timedelta

import pytest
from mcp import ClientSession
from mcp import StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["restricted", "unrestricted"])
async def test_stdio_access_modes(test_postgres_connection_string, mode):
    """Check the installed CLI, tool metadata and SQL results over the wire."""
    uri, _ = test_postgres_connection_string
    executable = shutil.which("postgres-mcp")
    assert executable is not None
    params = StdioServerParameters(command=executable, args=[f"--access-mode={mode}"], env={"DATABASE_URI": uri})
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=30)) as client:
        await client.initialize()
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        annotations = tools["execute_sql"].annotations
        assert annotations is not None
        if mode == "restricted":
            assert annotations.readOnlyHint is True
        else:
            assert annotations.destructiveHint is True

        query = await client.call_tool("execute_sql", {"sql": "SELECT 317 AS protocol_probe"})
        assert not query.isError
        assert isinstance(query.content[0], TextContent)
        assert "317" in query.content[0].text

        write = await client.call_tool("execute_sql", {"sql": "CREATE TABLE stdio_probe (n integer)"})
        assert write.isError == (mode == "restricted")
        listed = await client.call_tool("list_objects", {"schema_name": "public", "object_type": "table"})
        assert not listed.isError
        assert isinstance(listed.content[0], TextContent)
        assert ("stdio_probe" in listed.content[0].text) == (mode == "unrestricted")
