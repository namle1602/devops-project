FROM cgr.dev/chainguard/python@sha256:3d4f2ec8241f8eca4077f17e763d3f78d20541499d39ae391856f1abc0b89d4f AS dependencies
USER 0
WORKDIR /build
COPY requirements-runtime.txt .
RUN /usr/bin/python -m pip install --no-cache-dir --only-binary=:all: \
    --target=/opt/app-deps -r requirements-runtime.txt

FROM cgr.dev/chainguard/python@sha256:49893241d7999e25ad1da6c09e3378287ac9a54a0c0a22d306f14a95e3671cdf
WORKDIR /app
COPY --from=dependencies /opt/app-deps /opt/app-deps
COPY --chmod=0444 app.py /app/app.py
ARG COMMIT_SHA=local
ENV COMMIT_SHA=${COMMIT_SHA} PYTHONPATH=/opt/app-deps PYTHONDONTWRITEBYTECODE=1
USER 65532:65532
EXPOSE 5000
ENTRYPOINT ["/usr/bin/python", "-m", "gunicorn"]
CMD ["--bind", "0.0.0.0:5000", "app:app"]
