# Build the relay from the fetched source in vendor/event-relay-go.
FROM golang:1.25-alpine AS build
WORKDIR /src
COPY vendor/event-relay-go/ ./
RUN mkdir -p /bin-out && CGO_ENABLED=0 go build -o /bin-out/ ./... && ls /bin-out
# Use the binary named relay; else the only binary that the build made.
RUN if [ -f /bin-out/relay ]; then cp /bin-out/relay /relay; \
    elif [ "$(ls /bin-out | wc -l)" = "1" ]; then cp /bin-out/* /relay; \
    else echo "cannot pick the relay binary" >&2; exit 1; fi

FROM alpine:3.22
COPY --from=build /relay /usr/local/bin/relay
RUN mkdir -p /data
CMD ["relay", "-addr", ":8080", "-data", "/data"]
