FROM golang:1.27.4 AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download && go mod verify
COPY *.go ./
COPY profiles/ profiles/
COPY chart/profiles.json chart/profiles.json
RUN CGO_ENABLED=0 go build -mod=readonly -trimpath -o /agent .

FROM scratch
COPY --from=build /agent /agent
COPY profiles/LICENSE /licenses/azure-hpc.txt
ENTRYPOINT ["/agent"]
