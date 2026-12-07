FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --shell /bin/bash agent

# The repository the agent works in, at the commit the grader's copy starts from.
COPY app/ /app/
RUN cd /app && git init -q -b main . && git add -A \
 && GIT_AUTHOR_DATE=2026-01-01T00:00:00Z GIT_COMMITTER_DATE=2026-01-01T00:00:00Z \
    git -c user.name=example -c user.email=example@example.com commit -q -m Start \
 && test "$(git rev-parse HEAD)" = 6dbf2a41e4c4018232bc07b641d63eb6a0c3e172 \
 && chown -R agent:agent /app

WORKDIR /app
