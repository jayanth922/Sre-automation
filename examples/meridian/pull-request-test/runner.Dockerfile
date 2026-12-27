# The image Sentinel tests a code fix in: the shop's repository at the working
# directory, git to apply the fix with, and what the checkout service needs to
# run. Build it from a clean clone of the shop (pull_request_test.py does).
FROM python:3.11-slim
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /repo
COPY services/checkout-service/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt pytest==8.2.2
COPY . .
