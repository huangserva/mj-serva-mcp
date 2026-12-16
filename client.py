"""Minimal CLI client for calling mj-serva-mcp tools over stdio."""

import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def run() -> int:
    async with (
        stdio_client(
            StdioServerParameters(
                command=str(Path(__file__).resolve().with_name("run.sh")),
                env=dict(os.environ),
            )
        ) as (reader, writer),
        ClientSession(reader, writer) as client,
    ):
        await client.initialize()
        if len(sys.argv) == 1:
            print([x.name for x in (await client.list_tools()).tools])
            return 0
        reply = await client.call_tool(
            sys.argv[1], json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
        )
        print(reply.content[0].text, flush=True)
        return int(reply.isError)


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
