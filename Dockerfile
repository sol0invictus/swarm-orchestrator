# The image agents run in when [sandbox] kind = "docker".
#   docker build -t agent-swarm .
# It holds git, the `swarm` command, and the Claude Code and Codex CLIs. Leave the CLIs out with
#   docker build -t agent-swarm --build-arg HARNESSES= .
FROM python:3.12-slim
ARG HARNESSES="@anthropic-ai/claude-code @openai/codex"
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates ${HARNESSES:+nodejs npm} \
    && rm -rf /var/lib/apt/lists/* \
    && if [ -n "$HARNESSES" ]; then npm install -g $HARNESSES; fi \
    # Worktrees are mounted from the host and owned by its user.
    && git config --system --add safe.directory '*'
COPY pyproject.toml README.md /opt/swarm/
COPY src /opt/swarm/src
RUN pip install --no-cache-dir /opt/swarm
