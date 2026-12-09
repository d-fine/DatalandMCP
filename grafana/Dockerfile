# Base image from Grafana (same version as in the Dataland stack)
FROM grafana/grafana:12.4.14@sha256:ae509d9ae8c1021ca32ec370a9ca975d40165eda9fccd1e1102d317ff8787cd7

# Copy the pre-configured provisioning directory into the image
COPY ./provisioning /etc/grafana/provisioning

# Use root to update permissions and then switch back
USER root
RUN chown -R grafana /etc/grafana/provisioning
USER grafana

HEALTHCHECK --interval=30s --timeout=5s --start-period=180s --start-interval=60s --retries=6 CMD curl --fail http://localhost:3000/api/health || exit 1
