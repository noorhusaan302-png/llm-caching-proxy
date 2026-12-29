# Base images are pinned by digest. Packages are pinned to an upstream version and
# may pick up Alpine security revisions (-rN). Update both deliberately, then rescan.
# Build stage: compile the proxy (Alpine uses musl, so a static binary resolves hostnames fine)
FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e AS build
RUN apk add --no-cache "build-base=~0.5" "gcc=~15.2.0" "musl-dev=~1.2.6"
WORKDIR /src
COPY main.c .
RUN gcc -Wall -Wextra -Werror -O2 -pthread -static -o proxy main.c

# Run stage: a tiny image with just the binary
FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e
RUN apk add --no-cache "apk-tools=~3.0.15" "busybox=~1.38.0" "busybox-binsh=~1.38.0" "ssl_client=~1.38.0" \
    && apk upgrade --no-cache
COPY --from=build /src/proxy /usr/local/bin/proxy
ENV PROXY_PORT=8080 \
    UPSTREAM=host.docker.internal:11434 \
    CACHE_CAPACITY=100
EXPOSE 8080
USER nobody
ENTRYPOINT ["proxy"]
