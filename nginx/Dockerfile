ARG NGINX_IMAGE=nginx:alpine
FROM ${NGINX_IMAGE}

RUN apk add --no-cache openssl

COPY default.conf /etc/nginx/conf.d/default.conf.template
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

EXPOSE 8080 8443

ENTRYPOINT ["/entrypoint.sh"]
