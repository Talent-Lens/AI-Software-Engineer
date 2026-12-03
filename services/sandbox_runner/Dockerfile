FROM python:3.11-slim

RUN useradd -m -u 1000 runner && pip install --no-cache-dir fastapi uvicorn pytest pydantic
WORKDIR /app
COPY app.py /app/app.py
USER 1000:1000
EXPOSE 9000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "9000"]
