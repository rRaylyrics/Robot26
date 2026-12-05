---
name: xr-harness-deploy
description: Install, configure, upgrade, or troubleshoot the integrated XR Harness stack and its connections between Brain, Cerebellum, and RAP Runtime.
---

# XR Harness deployment

Choose the guide that matches the scope of the task.

| Scope | Open |
| --- | --- |
| Entire stack, first installation, or a connection between components | [Deployment](DEPLOY.md) and [sample site configuration](deploy/site.example.json) |
| Agent service, model provider, profile, or voice input | [XR Brain skill](xr-brain/SKILL.md) |
| Operator UI, platform configuration, or Brain embedding | [XR Cerebellum skill](xr-cerebellum/SKILL.md) |
| RAP instance, device SDK, simulator, or adapter configuration | [RAP Runtime skill](rap-runtime/SKILL.md) |

For an integrated install, verify the checkout and configure the model and data root. A core install can leave the RAP address blank and start with an empty device list. When device access is needed, use the [RAP Runtime skill](rap-runtime/SKILL.md) to find and deploy the adapter for the device or simulator. Verify it with Describe and Read, then register its reachable address in the operator UI or set the address and stable connection ID in the site file. Follow [Deployment](DEPLOY.md) for the managed stack.

For an existing deployment, locate the owning processes or containers and their actual configuration before making changes. Start diagnosis with `./xr-harness doctor` and logs under `dataRoot`. Follow the relevant component guide to investigate failures. Use RAP Describe and Read for initial device checks. Keep physical actions within the operator's authorization.
