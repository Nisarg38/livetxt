FROM python:3.12-slim-trixie
WORKDIR /demo
RUN pip install --no-cache-dir livekit-agents==1.9.2 'uvicorn>=0.30' python-dotenv packaging
COPY --chown=65534:65534 src/livetxt/__init__.py src/livetxt/cli.py src/livetxt/selection.py livetxt/
COPY --chown=65534:65534 src/livetxt/core/ livetxt/core/
COPY --chown=65534:65534 worker.py examples/docker/start.py ./
ENV PYTHONDONTWRITEBYTECODE=1
USER 65534:65534
ENTRYPOINT ["python", "start.py"]
