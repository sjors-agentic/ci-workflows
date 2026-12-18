# Deliberately unpinned base image that runs as root (ci-workflows self-test).
FROM alpine:3.12
RUN echo fixture > /fixture.txt
USER root
HEALTHCHECK NONE
