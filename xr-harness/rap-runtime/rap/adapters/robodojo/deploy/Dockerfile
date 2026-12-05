# Requires a provisioned Isaac 5.1 + IsaacLab + cuRobo base, not a stock Python image.
ARG BASE_IMAGE
FROM bluenviron/mediamtx:1.21.3 AS mediamtx
FROM ${BASE_IMAGE}
USER root
COPY --from=mediamtx /mediamtx /usr/local/bin/mediamtx
ARG ISAAC_PYTHON
RUN apt-get update && apt-get install -y --no-install-recommends git ffmpeg \
 && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml /opt/rap-runtime/pyproject.toml
COPY rap /opt/rap-runtime/rap
RUN test -n "$ISAAC_PYTHON" && test -x "$ISAAC_PYTHON" \
 && "$ISAAC_PYTHON" -m venv /opt/rap-venv \
 && /opt/rap-venv/bin/pip install /opt/rap-runtime \
 && git config --system --add safe.directory /opt/RoboDojo
ARG RAP_REVISION
ENV RAP_REVISION=${RAP_REVISION} \
    ROBODOJO_PYTHON=${ISAAC_PYTHON} ROBODOJO_ROOT=/opt/RoboDojo \
    ROBODOJO_EXPERIENCE=/workspace/RoboDojo/third_party/IsaacLab/apps/isaaclab.python.headless.rendering.kit \
    PYTHONPATH=/opt/rap-runtime:/workspace/RoboDojo/third_party/IsaacLab/source/isaaclab:/workspace/RoboDojo/third_party/IsaacLab/source/isaaclab_tasks:/workspace/RoboDojo/third_party/curobo \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    OMP_NUM_THREADS=6 OPENBLAS_NUM_THREADS=4 PXR_WORK_THREAD_LIMIT=8
WORKDIR /var/lib/rap
EXPOSE 50056
HEALTHCHECK --interval=30s --timeout=15s --start-period=600s --retries=3 \
    CMD ["/opt/rap-venv/bin/python", "-m", "rap.adapters.robodojo.tools.probe", "--address", "127.0.0.1:50056", "--health"]
ENTRYPOINT ["/opt/rap-venv/bin/rap"]
CMD ["--adapter", "robodojo", "--bind", "0.0.0.0:50056", "--output", "/var/lib/rap/output"]
