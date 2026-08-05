FROM golang:1.26.12 AS build
WORKDIR /src
COPY controlplane/go.mod controlplane/go.sum ./
RUN go mod download
COPY controlplane/ ./
RUN CGO_ENABLED=0 go build -o /out/tracewaked ./cmd/tracewaked

FROM alpine:3.22
RUN addgroup -S -g 10001 tracewake && adduser -S -u 10001 -G tracewake tracewake \
    && mkdir -p /run/tracewake /var/lib/tracewake/artifacts \
    && chown -R tracewake:tracewake /run/tracewake /var/lib/tracewake
USER tracewake
COPY --from=build /out/tracewaked /usr/local/bin/tracewaked
COPY contracts/schemas/v1/result-envelope.schema.json /usr/share/tracewake/contracts/result-envelope.schema.json
ENTRYPOINT ["tracewaked"]
