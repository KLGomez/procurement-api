FROM python:3.12-slim-bookworm
WORKDIR /service
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/home/appuser
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --uid 10001 --create-home appuser
COPY app ./app
USER appuser
EXPOSE 8000
CMD ["sh","-c","exec python -m uvicorn app.portal:create_app --factory --host 0.0.0.0 --port ${PORT:-8000}"]
