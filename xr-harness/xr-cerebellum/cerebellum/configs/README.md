# Deployment configuration

English | [中文](README.zh.md)

Configure the RAP address and model endpoints for each deployment. The Client image starts with no built-in site template. To seed an installation, mount a private template and set `CEREBELLUM_CONFIG_TEMPLATE` to its path inside the container. The Client creates missing configuration files on startup and preserves existing data.

## Example files

- `system0-connections.example.json` uses documentation and loopback addresses. Copy it into the private data root and set your own RAP endpoint as described in [System0](../../docs/reference/SYSTEM0.md).
- `standard_bag.json.example` is a blank upload template. Copy it to a private location and point `CEREBELLUM_STANDARD_BAG_UPLOAD_CONFIG` to it. See [recording upload](../../DEPLOY.md#recording-upload).
