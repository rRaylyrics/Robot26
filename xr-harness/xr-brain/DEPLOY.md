# Deploy XR Brain

Use the [root deployment guide](../DEPLOY.md) for a managed core. The XR Harness installer builds Brain, installs the XR plugin suite, and creates the managed profile from the site file's `harness` settings.

## Standalone installation

Run these commands from `xr-brain/` in the XR Harness checkout. Install Node 24.9 or newer, pnpm, and the [native build prerequisites](docs/development.md). Use a dedicated profile and data directory for this process.

```sh
CI=true pnpm install --frozen-lockfile
pnpm run build
export DSH_HOME="$PWD/../var/brain-dev"
export XR_CEREBELLUM_URL=http://127.0.0.1:5006
node contrib/xr-agent-plugin/install.mjs xr
node apps/cli/lib/bin.js --profile xr --no-open
```

Open the URL printed at startup. The default Web port is 5008. Set `XR_CEREBELLUM_URL` to the actual platform address when using a separate instance.

## Configuration

| Setting | Managed core | Standalone |
| --- | --- | --- |
| Profile, listener, and data | `harness.profile`, `harness.host`, `harness.port`, and `dataRoot` in the site file | `--profile` and `DSH_HOME`. For profile options, see [DSH plugin configuration](docs/user/develop/basic/config.md). |
| Model endpoint, API key, and model ID | `harness.model` and the private `XR_API_KEY` credential | Use [provider and model setup](docs/user/guide/providers.md) in the Models UI. |
| Cerebellum connection and XR plugins | The installer uses the managed Cerebellum address and `harness` settings | Set `XR_CEREBELLUM_URL` and check the connection in [XR Embodied Platform](contrib/xr-agent-plugin/packages/xr-cerebellum/README.md). See [the XR plugin suite](contrib/xr-agent-plugin/README.md) for the profile entry point. |

Apply managed changes using the root installer. Keep API keys out of the profile configuration and tracked files.

## Voice input

In Brain's **Plugins**, open the built-in **Voice Input** bundle. Enable it if needed, then prepare its local SenseVoice model. The model runs on the Brain host. In the integrated stack, Cerebellum sends completed recordings to the same Brain recognizer through the embedded connection. See [the DSH voice input guide](packages/experimental/voice-input-bundle/README.md#use-this-package) for setup and model downloads.

## Verify

Open Brain and check the selected model and the Cerebellum tool catalog. In an integrated deployment, check that Brain also opens and can create a session through Cerebellum. For voice input, verify recognition with a short test recording after model preparation.
