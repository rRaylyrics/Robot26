---
name: rap-runtime-deploy
description: Install, configure, or troubleshoot a RAP Runtime instance for a mock device, supported robot, or simulator.
---

# RAP Runtime deployment

1. Inspect any configured RAP endpoint first. Use Describe and Read to verify the target identity, actual capabilities, and fresh data. If it is usable for the request, connect it to XR Harness.
2. If RAP needs provisioning, start with [Deploy an existing adapter](docs/onboarding/deploy-existing.md). Discover the current options from the README files under `rap/adapters/`. The selected adapter's README leads to its SDK, driver or simulator installation, assets, calibration, and RAP startup. For an offline source test, use the synthetic fixture under `rap/tests/support/mock/`.
3. Use the target and host already specified by the user. If either is still unknown, show the matching options from this checkout and ask for the information needed to proceed. When authorized and prerequisites are available, install and launch with the selected guide, verify Describe and Read, then register the reachable endpoint in XR Harness. Use [Install RAP](../DEPLOY.md#install-rap) for an XR Harness-managed container.

If the requested native layout or SDK requires source changes, use [AGENTS.md](AGENTS.md) and [Add a machine](docs/onboarding/add-machine.md). For other tasks, see the [onboarding index](docs/onboarding/README.md). Physical writes require authorization for the specific device and action.
