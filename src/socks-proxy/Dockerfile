FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0 AS base

ARG DANTE_VER=1.4.4
ARG DANTE_URL=https://fossies.org/linux/misc/dante-$DANTE_VER.tar.gz
ARG DANTE_SHA256=1973c7732f1f9f0a4c0ccf2c1ce462c7c25060b25643ea90f9b98f53a813faec

RUN <<EOR
set -e
apt-get update
DEBIAN_FRONTEND="noninteractive" apt-get install -y build-essential curl
rm -rf /var/lib/apt/lists/*
EOR

RUN <<EOR
set -eu
curl -fsSL -o dante.tar.gz $DANTE_URL
echo "$DANTE_SHA256 dante.tar.gz" | sha256sum -c -
tar -xzf dante.tar.gz
cd dante-$DANTE_VER
./configure
make
make install
EOR

FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0 AS runtime

# Bump to force an apt refresh + security upgrade of the base OS.
ENV MIN_UPDATE_DATE="2026-12-07"

RUN <<EOR
set -e
apt-get update
DEBIAN_FRONTEND="noninteractive" apt-get upgrade -y
rm -rf /var/lib/apt/lists/*
EOR

COPY --from=base /usr/local/sbin/sockd /usr/local/sbin/sockd
COPY --chmod=0755 entrypoint.sh /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
HEALTHCHECK --interval=30s --timeout=3s --start-interval=5s \
  CMD cat /proc/$(cat /var/run/sockd.pid)/status | grep State | grep -E 'R \(running\)|S \(sleeping\)'
CMD ["/usr/local/sbin/sockd"]
