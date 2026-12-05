# Build context: test-platform repository root. Supply the EXISTING adapter image.
ARG ADAPTER_IMAGE
ARG MEDIA_IMAGE
FROM ${MEDIA_IMAGE} AS media-runtime
FROM ${ADAPTER_IMAGE}
USER root
ARG ADAPTER_DESCRIPTOR_HELPER
COPY cerebellum/adapter/ /opt/xr-system0/
COPY cerebellum/bindings/ /opt/xr-system0/bindings/
COPY cerebellum/machine_profiles/ /opt/xr-system0/machine_profiles/
COPY cerebellum/system0_registry.yaml /opt/xr-system0/system0_registry.yaml
COPY cerebellum/deploy/container_init.py /opt/xr-system0/container_init.py
COPY cerebellum/motion/system0_descriptor.py /opt/xr-system0/system0_descriptor.py
COPY --from=media-runtime /mediamtx /mediamtx
# This path is specific to the adapter image, never part of System1.
RUN test -n "$ADAPTER_DESCRIPTOR_HELPER" && test -f "$ADAPTER_DESCRIPTOR_HELPER" \
 && cp /opt/xr-system0/system0_descriptor.py "$ADAPTER_DESCRIPTOR_HELPER" \
 && command -v openssl && command -v ffmpeg
# Restore the UID used by the original adapter image via build argument.
ARG ADAPTER_USER=root
USER ${ADAPTER_USER}
