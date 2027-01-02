FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app

RUN pip install --no-cache-dir fastapi==0.115.8 uvicorn==0.34.0 \
    && mkdir /data && chown 65532:65532 /data

COPY backend/fwrouter_api/adapters/dns_events_contract.py backend/fwrouter_api/adapters/metrics_contract.py /app/fwrouter_api/adapters/
COPY integrations/fw-metrics/app.py integrations/fw-metrics/sampler.py integrations/fw-metrics/client_metrics.py integrations/fw-metrics/observations.py integrations/fw-metrics/periods.py /app/
COPY integrations/fw-metrics/dns_inputs /app/dns_inputs/

USER 65532:65532
CMD ["uvicorn", "app:app", "--host", "127.0.0.1", "--port", "9393"]
