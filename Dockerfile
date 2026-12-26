# shell-operator v1.21.10 (flant, Apache-2.0): Alpine with bash, jq, kubectl and tini.
# Pinned by its multi-arch index digest; bump both together.
FROM docker.io/flant/shell-operator:v1.21.10@sha256:6708bf5bce97c28a9ab1b673aa730351259aee06b1994914e66fca7f135577c5
ARG VERSION=dev
ARG COMMIT=unknown
LABEL org.opencontainers.image.title="hc-argo-registrar" \
      org.opencontainers.image.description="Registers an MCE's opted-in HostedClusters in its Argo CD, without ACM" \
      org.opencontainers.image.source="https://github.com/team-redbull/hc-argo-registrar" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${COMMIT}" \
      org.opencontainers.image.base.name="docker.io/flant/shell-operator:v1.21.10" \
      org.opencontainers.image.licenses="LicenseRef-TeamRedbull-Proprietary"
# No RUN step: the image builds for any platform without emulation.
COPY --chmod=0755 hooks/register.sh /hooks/register.sh
# Any UID works (OpenShift assigns one from the namespace's range); group 0 as OpenShift
# expects. Everything the hook writes goes to /tmp, an emptyDir in the chart.
USER 65532:0
