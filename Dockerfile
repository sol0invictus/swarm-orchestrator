# The image agents run in when [sandbox] kind = "docker".
#   docker build -t agent-swarm .
# It holds git, the `swarm` command, and the Claude Code and Codex CLIs. Leave the CLIs out with
#   docker build -t agent-swarm --build-arg HARNESSES= .
# Each container runs one agent turn or one gate command and exits: there is no server to health-check.
FROM python:3.12-slim
ARG HARNESSES="@anthropic-ai/claude-code @openai/codex"
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates ${HARNESSES:+nodejs npm} \
    && rm -rf /var/lib/apt/lists/* \
    && if [ -n "$HARNESSES" ]; then npm install -g $HARNESSES; fi \
    # Worktrees are mounted from the host and owned by its user.
    && git config --system --add safe.directory '*' \
    && useradd --create-home --uid 1000 swarm
# Exactly the versions in uv.lock; a lockfile that no longer matches pyproject.toml fails the build.
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock README.md /opt/swarm/
COPY src /opt/swarm/src
RUN cd /opt/swarm \
    && UV_PROJECT_ENVIRONMENT=/opt/swarm/venv uv sync --locked --no-dev --no-editable --no-cache \
    && rm /usr/local/bin/uv
ENV PATH="/opt/swarm/venv/bin:$PATH"
USER swarm
