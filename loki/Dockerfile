# Static busybox, only for the wget of the docker health check (the Loki image has no shell or HTTP client)
FROM busybox:1.37-musl@sha256:ab3c17bffe320906cb217e1ef8d840a2c188a4a133b53216f6f10acb6360981d AS busybox

# basis image from grafana loki
FROM grafana/loki:3.7.9@sha256:0db216b630ae1f348a1584c67f3cead8b4c1fc839169a39501db664744158e28

COPY --from=busybox /bin/busybox /bin/busybox
COPY ./config /etc/loki

CMD ["-config.file=/etc/loki/loki-config.yaml"]
