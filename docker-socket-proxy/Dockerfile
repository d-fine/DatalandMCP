# Read-only proxy of the Docker API for alloy (see nginx.conf)
FROM nginx:1.31.9@sha256:08f354a3b44c422021a5c0f5efb3e27f8f90236b5447d3bac4053f5f50ab6760

RUN rm -rf /etc/nginx/conf.d /docker-entrypoint.d/*
COPY nginx.conf /etc/nginx/nginx.conf

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 CMD curl -fsS http://localhost:2375/health || exit 1
