import asyncio
import sys
from pathlib import Path
from mcp.client.stdio import stdio_client, StdioServerParameters
from mcp.client import ClientSession

PY = sys.executable
SRV = str(Path(__file__).resolve().parents[1] / "server" / "ex001_mcp.py")

async def main():
    params = StdioServerParameters(command=PY, args=[SRV])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            print("server:", init.server_info.name, init.server_info.version)
            tools = await session.list_tools()
            print("tools:", [t.name for t in tools.tools])
            assert "ex001_state" in {tool.name for tool in tools.tools}


if __name__ == "__main__":
    asyncio.run(main())
