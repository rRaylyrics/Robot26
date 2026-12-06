# @x2robot/xr-preset

English | [中文](README.zh.md)

XR embodied persona over the installed Web standard roster, using the v2 platform tool protocol.

The bundled planning skill uses visible garment identities and separate criteria for sorting and folding. Setting `XR_EX001_CLIENT_URL` selects the official-client persona and disables native Fast Fly. The EX001 persona plans each action from the latest observation and checks the physical outcome after stopping before choosing the next action.

In Robot26, the desktop job carries the operator’s RTC selection into each EX001 Client request. With RTC selected, the official Client starts with `--infer-type async` and `algorithm=training_time_rtc`. The Windows console displays the launch parameters. The Client can fall back to sync under high latency. The bridge does not report the effective mode or fallback events. Both modes use the same physical verification loop after a confirmed stop, using fresh images and measured arm state. Mock coverage verifies parameter forwarding and the launch receipt. End-to-end RTC on hardware is pending.

The persona uses verified execution feedback to update scoped task memory through the platform when the Brain memory source is enabled. The session's write permissions also apply to memory updates.

See the [suite guide](../../README.md) for installation, configuration, model/token effects, verification and deployment limitations.
