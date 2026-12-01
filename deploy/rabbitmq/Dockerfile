FROM rabbitmq:4.4.1@sha256:aa82e78ca0dfa59f4eeb9e8086ac7b5c8e0b31a7bb978d948c6d32756802fb27
# The base ships a service manager the broker never runs; the image scan counts every binary in the image.
RUN rm /usr/bin/pebble
USER 999:999
