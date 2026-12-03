# One image for the receiver and the scenario runner.
FROM node:22-slim AS node

FROM python:3.12-slim
# The node binary needs libstdc++.
RUN apt-get update && apt-get install -y --no-install-recommends libstdc++6 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=node /usr/local/bin/node /usr/local/bin/node
RUN node --version
COPY vendor/ /vendor/
WORKDIR /app
COPY capstone/ /app/capstone/
ENV PYTHONUNBUFFERED=1 VENDOR_DIR=/vendor OUT_DIR=/out
CMD ["python", "-m", "capstone.receiver"]
