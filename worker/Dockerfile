# Build with a private context containing only the two Linux binaries and LICENSE.
# The workload owns fsGroup: /out must be a writable, executable emptyDir for
# this non-root init. The launcher supplies the current grant only in the worker.
FROM ubuntu:24.04@sha256:b70dd3c4c01054b2d52f59986b17a9b070612a0a8eee1bc8a8dde885bd120e18
COPY LICENSE /licenses/agco.txt
COPY --chmod=0555 agco-access agco-access-probe /payload/
USER 65532:65532
ENTRYPOINT ["/usr/bin/install", "-m", "0555", "/payload/agco-access", "/payload/agco-access-probe", "/out/"]
