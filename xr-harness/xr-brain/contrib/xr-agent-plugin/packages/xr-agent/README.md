# @x2robot/xr-agent

English | [中文](README.zh.md)

XR writes use the current session's permission selector. Read Only blocks writes, Workspace Write asks for approval, and Full access sends writes to Cerebellum for native authorization without another prompt. Emergency stop is available in every preset.

In the Robot26 profile, [EX001 tools](src/ex001.mjs) use the laptop relay for observations and run control. Each dispatch forwards the desktop job’s RTC selection, and the bridge returns the Client launch arguments. System 2 verifies physical outcomes through fresh observations.

See the [suite guide](../../README.md) for installation, configuration, model/token effects, verification and deployment limitations.
