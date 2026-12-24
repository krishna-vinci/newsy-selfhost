# Newsy MCP server — dedicated lightweight image (Go).
# Serves streamable-http on 8766; see docs/mcp.md.
FROM golang:1.25-alpine AS builder
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY . .
RUN CGO_ENABLED=0 GOOS=linux go build -ldflags="-s -w" -o /out/newsy-mcp ./cmd/newsy-mcp

FROM alpine:latest
RUN apk add --no-cache ca-certificates wget
COPY --from=builder /out/newsy-mcp /usr/local/bin/newsy-mcp
EXPOSE 8766
# Service mode for the compose `newsy-mcp` container; stdio clients run the
# binary directly without these flags.
ENTRYPOINT ["newsy-mcp", "--transport", "http", "--host", "0.0.0.0", "--port", "8766"]
