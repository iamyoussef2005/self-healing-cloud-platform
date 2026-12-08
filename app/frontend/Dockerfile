# Stage 1: Prepare static frontend assets
FROM alpine:3.20 AS builder

WORKDIR /build
COPY index.html nginx.conf entrypoint.sh ./

# Stage 2: Unprivileged Nginx runtime image
FROM nginx:1.27-alpine AS runtime

ENV BACKEND_HOST=backend \
    BACKEND_PORT=8000

RUN addgroup -S -g 10001 appuser && \
    adduser -S -u 10001 -G appuser appuser && \
    sed -i 's,/run/nginx.pid,/tmp/nginx.pid,' /etc/nginx/nginx.conf && \
    sed -i 's,/etc/nginx/conf.d/\*.conf,/tmp/default.conf,' /etc/nginx/nginx.conf && \
    mkdir -p /etc/nginx/templates && \
    chown -R 10001:10001 /var/cache/nginx /var/log/nginx /etc/nginx/templates /usr/share/nginx/html

COPY --from=builder --chown=10001:10001 /build/nginx.conf /etc/nginx/templates/default.conf.template
COPY --from=builder --chown=10001:10001 /build/index.html /usr/share/nginx/html/index.html
COPY --from=builder --chmod=0755 --chown=10001:10001 /build/entrypoint.sh /entrypoint.sh

USER 10001:10001

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD ["wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8080/"]

CMD ["/entrypoint.sh"]
