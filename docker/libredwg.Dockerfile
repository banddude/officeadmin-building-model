FROM ubuntu:24.04 AS builder
ENV DEBIAN_FRONTEND=noninteractive
ARG LIBREDWG_VERSION=0.15.9622
ARG LIBREDWG_SHA256=f0c30ee09ab512675afed15bd0e01b544ecc668ab1ce693a175bdca905340534
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl xz-utils build-essential pkg-config libpcre2-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
RUN curl -fsSL -o libredwg.tar.xz \
    "https://github.com/LibreDWG/libredwg/releases/download/${LIBREDWG_VERSION}/libredwg-${LIBREDWG_VERSION}.tar.xz" \
    && echo "${LIBREDWG_SHA256}  libredwg.tar.xz" | sha256sum -c - \
    && tar -xf libredwg.tar.xz \
    && cd "libredwg-${LIBREDWG_VERSION}" \
    && ./configure --prefix=/opt/libredwg --disable-bindings --disable-python --disable-shared --enable-write --disable-docs --disable-werror \
    && make -j"$(nproc)" \
    && make install

FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates libpcre2-8-0 libpcre2-16-0 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=builder /opt/libredwg /opt/libredwg
ENV PATH="/opt/libredwg/bin:${PATH}"
WORKDIR /work
ENTRYPOINT ["/opt/libredwg/bin/dxf2dwg"]
