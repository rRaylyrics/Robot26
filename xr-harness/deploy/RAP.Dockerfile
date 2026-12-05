ARG BASE_IMAGE
FROM ${BASE_IMAGE}
ARG RAP_PYTHON=/opt/xr/py_env/bin/python
ARG RAP_REVISION
USER root
COPY rap_runtime-*.whl /tmp/xr-harness-wheel/
RUN set -- /tmp/xr-harness-wheel/rap_runtime-*.whl \
    && "$RAP_PYTHON" -m pip install --upgrade "$1[robodojo]" \
    && "$RAP_PYTHON" -m pip install --no-deps --force-reinstall "$1" \
    && "$RAP_PYTHON" -m pip check && rm -rf /tmp/xr-harness-wheel
COPY rap-entrypoint.sh /usr/local/bin/xr-harness-rap-entrypoint
COPY probe_rap.py /usr/local/lib/xr-harness/probe_rap.py
COPY source-manifest.json /usr/local/lib/xr-harness/source-manifest.json
COPY rap_health.py /usr/local/lib/xr-harness/rap_health.py
RUN chmod +x /usr/local/bin/xr-harness-rap-entrypoint
ENV RAP_REVISION=${RAP_REVISION} RAP_PYTHON=${RAP_PYTHON}
LABEL org.opencontainers.image.revision=${RAP_REVISION}
ENTRYPOINT ["/usr/local/bin/xr-harness-rap-entrypoint"]
HEALTHCHECK --interval=20s --timeout=10s --start-period=30s --retries=3 CMD /usr/local/bin/xr-harness-rap-entrypoint "$RAP_PYTHON" /usr/local/lib/xr-harness/rap_health.py
