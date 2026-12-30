FROM ghcr.io/tarkilhk/hermes-voice-bridge:latest

USER root
COPY run.py /usr/local/bin/hermes-addon-run.py
RUN chmod 0755 /usr/local/bin/hermes-addon-run.py

ENTRYPOINT ["python3", "/usr/local/bin/hermes-addon-run.py"]
