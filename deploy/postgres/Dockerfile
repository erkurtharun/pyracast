FROM postgres:18.7-alpine3.24@sha256:0115267ab5a509022df9319c77be365cef335adb71556c75f60f5360ee247e71
RUN rm /usr/local/bin/gosu
# Drop each once the pinned base image carries that version or later.
RUN apk add --no-cache 'libxml2>=2.13.9-r3' 'libssl3>=3.5.9-r2' 'libcrypto3>=3.5.9-r2' 'busybox>=1.37.0-r32' 'busybox-binsh>=1.37.0-r32' 'ssl_client>=1.37.0-r32'
COPY pg_hba.conf /etc/postgresql/pg_hba.conf
USER 70:70
