# Debian (glibc) rather than the Alpine-based Home Assistant images: ffsubsync's
# numpy, webrtcvad and cchardet dependencies ship prebuilt wheels for glibc on
# aarch64 and amd64, so nothing heavy has to compile on a Raspberry Pi.
FROM python:3.12-slim-bookworm

ARG BUILD_ARCH
ARG BUILD_VERSION

LABEL \
    io.hass.type="addon" \
    io.hass.arch="${BUILD_ARCH}" \
    io.hass.version="${BUILD_VERSION}"

# ffmpeg: audio for ffsubsync, ffprobe for track counts. mkvtoolnix: inspect,
# extract and remux MKVs (Debian bookworm ships 74.0 for amd64 and arm64).
# tzdata: run times are in the local time zone Home Assistant passes as TZ.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg mkvtoolnix tzdata \
    && rm -rf /var/lib/apt/lists/*

# auditok (a pure-Python dependency) is only published as a source package,
# so pip builds it locally; no compiler is needed for that.
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

ENV BELLYFIN_VERSION="${BUILD_VERSION}"

# Every module of the app (tests live outside this folder).
COPY *.py /app/

CMD ["python3", "-u", "/app/bellyfin.py"]
