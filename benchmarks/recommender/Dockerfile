FROM golang:1.26.12-alpine@sha256:4d2cf55d41880773be5cf6ad35fbdd53d3555d44e476a7892594482eac973bbe AS build
WORKDIR /src
ENV CGO_ENABLED=0 GOMAXPROCS=3 GOTOOLCHAIN=local
COPY go.mod go.sum ./
RUN --mount=type=cache,target=/go/pkg/mod go mod download
COPY main.go .
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build go build -mod=readonly -trimpath -o /vpa .

FROM scratch
COPY --from=build /vpa /vpa
USER 65532:65532
ENTRYPOINT ["/vpa"]
