# gateway container: nginx reverse proxy in front of the frontend and the backend services.
# Build context is the repository root so the published OpenAPI spec can be included.
FROM nginx:1.27-alpine

COPY gateway/nginx.conf /etc/nginx/conf.d/default.conf
COPY gateway/docs.html /usr/share/nginx/gateway/docs.html
COPY docs/openapi.json /usr/share/nginx/gateway/openapi.json

EXPOSE 80

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
  CMD wget -q -O /dev/null http://127.0.0.1/health || exit 1
