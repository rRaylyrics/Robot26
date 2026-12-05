---
kind: upgrade-guide
description: "The default Web listener moves from port 3080 to port 5008."
---

# Web defaults to port 5008

English | [中文](guide.zh.md)

## Change

Web profiles without an explicit listener port now use `http://127.0.0.1:5008` instead of port 3080. This includes the XR profile created from the Web template. An explicit `webserver.config.port` patch or `--port` argument still selects that port.

## Migration

1. Update browser bookmarks and reverse proxy upstreams that used the default port to `http://127.0.0.1:5008`. For a separate Cerebellum deployment, update `CEREBELLUM_XRH_HARNESS_URL` to the reachable Harness URL.
2. Check the `webserver` row in `$DSH_HOME/profiles/<profile>/cordis.patch.yml`. Change an explicit `port: 3080` to `port: 5008` to migrate that profile, or keep an explicit port when another deployment requires it.
3. Restart the profile with `dsh --profile <profile> --no-open` and open the printed URL. To retain the former port, pass `--port 3080`.
