# The sample shop as a container. Built by deploy/shop/build.sh from a shop-v* git tag, so each
# image runs exactly the code of that release (the build context gets the tag's app.py).
FROM python:3.12-slim
RUN pip install --no-cache-dir --retries 10 --root-user-action=ignore "fastapi==0.165.2" "uvicorn==0.55.0" "prometheus-client==0.22.1"
WORKDIR /app
COPY app.py config.toml logging.json metrics.py ./
ARG VERSION=dev
ENV SHOP_VERSION=${VERSION}
LABEL org.opencontainers.image.title="rca-shop" org.opencontainers.image.version=${VERSION}
RUN useradd --uid 10001 shop && mkdir logs && chown shop logs
USER shop
EXPOSE 8000
# Every line starts with a timestamp (uvicorn's too, via logging.json), so the log shipper can tell
# a new entry from a traceback's continuation lines. Everything goes to stderr, like the shop's own
# loggers: with two streams, Docker can interleave them and split a traceback from its entry.
# metrics:app is the release's app.py with Prometheus metrics added (see metrics.py).
CMD ["uvicorn", "metrics:app", "--host", "0.0.0.0", "--port", "8000", "--log-config", "logging.json"]
