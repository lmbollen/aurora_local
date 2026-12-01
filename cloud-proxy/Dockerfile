FROM python:3.12-alpine
RUN apk add --no-cache openssl
WORKDIR /app
COPY proxy.py entrypoint.sh ./
COPY web ./web
RUN chmod +x entrypoint.sh
ENTRYPOINT ["/app/entrypoint.sh"]
