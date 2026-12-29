# Build the TLS-capable proxy with a pinned Alpine base.
FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e AS build
RUN apk add --no-cache build-base openssl-dev openssl-libs-static
WORKDIR /src
COPY main.c .
RUN gcc -Wall -Wextra -Werror -O2 -pthread -static -o proxy main.c -lssl -lcrypto

FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e
RUN apk add --no-cache ca-certificates && apk upgrade --no-cache
COPY --from=build /src/proxy /usr/local/bin/proxy
ENV PROXY_PORT=8080 PROXY_BIND=0.0.0.0 UPSTREAM=host.docker.internal:11434 CACHE_CAPACITY=100
EXPOSE 8080
USER nobody
ENTRYPOINT ["proxy"]
