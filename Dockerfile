# Build stage: compile the proxy (Alpine uses musl, so a static binary resolves hostnames fine)
FROM alpine:3.20 AS build
# openssl-libs-static has the .a files needed to link OpenSSL into a static binary
RUN apk add --no-cache build-base openssl-dev openssl-libs-static
WORKDIR /src
COPY main.c .
RUN gcc -O2 -pthread -static -o proxy main.c -lssl -lcrypto

# Run stage: a tiny image with just the binary
FROM alpine:3.20
# Root certificates, so HTTPS upstreams (UPSTREAM=https://...) can be verified
RUN apk add --no-cache ca-certificates
COPY --from=build /src/proxy /usr/local/bin/proxy
ENV PROXY_PORT=8080 \
    PROXY_BIND=0.0.0.0 \
    UPSTREAM=host.docker.internal:11434 \
    CACHE_CAPACITY=100
EXPOSE 8080
USER nobody
ENTRYPOINT ["proxy"]
