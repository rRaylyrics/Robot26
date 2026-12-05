# XR plugins for XR Brain

English | [中文](README.zh.md)

This bundle adds the XR Agent preset, Cerebellum tools, mailbox, operator UI to XR Brain. It can be installed by the XR Harness installer or in an existing XR Brain profile.

To install locally after building XR Brain:

    node contrib/xr-agent-plugin/install.mjs xr

Set the Cerebellum URL with XR_CEREBELLUM_URL and configure a model provider in Models. Use the XR Harness installer to configure the paired services and their connection to RAP Runtime.

Start the profile with:

    node apps/cli/lib/bin.js --profile xr --no-open

Enable the native DSH Voice Input bundle from Plugins and prepare its local SenseVoice model.

See [source attribution](ORIGINS.md) and the README for each plugin in [packages](packages/).
