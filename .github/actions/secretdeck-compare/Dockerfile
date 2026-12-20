FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl openssh-client \
    && rm -rf /var/lib/apt/lists/* \
    && curl --fail --silent --show-error --location \
       https://github.com/jdx/fnox/releases/download/v1.52.0/fnox-x86_64-unknown-linux-gnu.tar.gz \
       -o /tmp/fnox.tar.gz \
    && echo '5263f0ce4cfdebc9f7461baddfd3ff1303f75395ec549f412872aa2d9966ee48  /tmp/fnox.tar.gz' | sha256sum -c - \
    && tar -xzf /tmp/fnox.tar.gz -C /usr/local/bin fnox \
    && echo '319d982aef5a3adcdc05f6baeb36a0549cb5098b7763f6a5f48b5a2e236a4326  /usr/local/bin/fnox' | sha256sum -c - \
    && chmod 0755 /usr/local/bin/fnox \
    && rm -f /tmp/fnox.tar.gz

WORKDIR /opt/secretdeck-compare
COPY compare_github_secrets.py record_github_comparison.py registry.py /opt/secretdeck-compare/
RUN chmod 0444 /opt/secretdeck-compare/*.py
ENTRYPOINT ["python3", "/opt/secretdeck-compare/compare_github_secrets.py"]