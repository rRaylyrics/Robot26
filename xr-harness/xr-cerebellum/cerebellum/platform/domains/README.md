# Domain modules for server.py

English | [中文](README.zh.md)

`server.py` provides HTTP dispatch, shared cross-domain state, and re-exports used by patches. Domain modules build payloads, read and write ledgers, run sampling threads, and bridge external services. Move a domain as a unit and keep `server.<original_name>` available so callers and tests keep their entry points.

Use the same conventions as `platform/routes/` and `platform/launch/`.

- Avoid a module-level `import server` because the server imports this package.
- Resolve server state, tools, and constants with `_srv().<name>` at call time. This keeps patches such as `mock.patch.object(server, "RUNS_ROOT", …)` effective.
- Import leaf dependencies directly, including the standard library, `motion_pb2` messages, and stateless tools.
- Each module's `__all__` matches the re-exports in `server.py`.

| Module | Domain |
| --- | --- |
| `takeover_audit.py` | Takeover audit events, 10 Hz trajectory sampling, and audit summaries |
