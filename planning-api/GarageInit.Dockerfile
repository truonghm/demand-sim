FROM dxflrs/garage:v2.1.0 AS garage
FROM alpine:3
RUN apk add --no-cache jq
COPY --from=garage /garage /garage
