FROM alpine:3.23

RUN apk add --no-cache \
        bash \
        curl \
        git \
        gpg \
        gpg-agent \
        python3 \
        py3-cffi \
    && rm -rf /var/cache/apk/*

RUN python3 -m venv --system-site-packages /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir \
        awscli aws-encryption-sdk-cli \
    && ln -s /opt/venv/bin/aws /opt/venv/bin/aws-encryption-cli /usr/local/bin/

COPY sign.sh /sign.sh
