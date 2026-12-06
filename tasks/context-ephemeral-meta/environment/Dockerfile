FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# Self-contained build: no local-only base images. The checkout is pinned to the exact commit
# (tag 8.5.1) and verified, so a clean-room rebuild on any machine yields identical sources.
RUN git clone https://github.com/pallets/click.git /app \
 && git -C /app checkout --quiet cf19179e8e2fd54c601378cec9e0d21bb12b6fb1 \
 && test "$(git -C /app rev-parse HEAD)" = "cf19179e8e2fd54c601378cec9e0d21bb12b6fb1"

RUN pip install --no-cache-dir pytest==8.4.1 pytest-json-report==1.5.0 \
 && pip install --no-cache-dir -e /app

WORKDIR /app
