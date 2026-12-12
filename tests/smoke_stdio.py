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
            expected = {"ex001_state", "ex001_vla_start", "ex001_vla_status", "ex001_vla_stop", "ex001_takeover", "ex001_prepare_handoff", "ex001_observe"}
            expected.update({"ex001_motion_status", "ex001_motion_cancel", "ex001_move_both", "ex001_motion_sequence"})
            assert expected <= {tool.name for tool in tools.tools}
            status = await session.call_tool("ex001_vla_status", {})
            assert not status.is_error and "IDLE" in status.content[0].text
            decision = await session.call_tool("ex001_log_decision", {
                "goal": "fold once", "evidence": "both corners visible",
                "action": "approach the corners", "reason": "both grippers are empty",
            })
            assert not decision.is_error and "recorded" in decision.content[0].text


if __name__ == "__main__":
    asyncio.run(main())
