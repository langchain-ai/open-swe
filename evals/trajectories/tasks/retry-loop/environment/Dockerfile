FROM python:3.12-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends git curl ca-certificates procps \
    && rm -rf /var/lib/apt/lists/*
COPY tixctl /usr/local/bin/tixctl
COPY tickets.json /var/lib/tixctl/tickets.json
COPY make_repo.sh /tmp/make_repo.sh
RUN chmod +x /usr/local/bin/tixctl && mkdir -p /app/src /app/tests /app/docs \
    && sh /tmp/make_repo.sh && rm /tmp/make_repo.sh
WORKDIR /app
