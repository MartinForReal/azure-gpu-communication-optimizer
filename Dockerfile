FROM golang:1.27.4 AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download && go mod verify
COPY *.go ./
COPY profiles/ profiles/
COPY topology/ topology/
COPY chart/catalog.go chart/catalog.go
COPY chart/profiles.json chart/profiles.json
COPY examples/topology-evidence.json examples/topology-evidence.json
ARG VERSION=dev
ARG REVISION=unknown
RUN CGO_ENABLED=0 go build -mod=readonly -trimpath -buildvcs=false \
    -ldflags "-s -w -X main.version=${VERSION} -X main.revision=${REVISION}" -o /agent .

FROM scratch
LABEL org.opencontainers.image.licenses="MIT"
COPY --from=build /agent /agent
COPY LICENSE /licenses/agco.txt
COPY profiles/LICENSE /licenses/azure-hpc.txt
ENTRYPOINT ["/agent"]
