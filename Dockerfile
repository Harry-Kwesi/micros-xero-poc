FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOST=0.0.0.0 PORT=8000
WORKDIR /app
COPY poc ./poc
COPY config ./config
COPY demo ./demo
COPY sample_data ./sample_data
RUN useradd --system --uid 10001 app && mkdir -p out && chown app out
USER app
EXPOSE 8000
VOLUME ["/app/out"]
CMD ["python", "-m", "poc.server"]
