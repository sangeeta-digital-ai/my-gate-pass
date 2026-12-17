FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 GATE_HOME=/gate GATE_HOST=0.0.0.0 TZ=Asia/Kolkata
RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# download the recognition models now, so the container starts without internet
RUN python -c "from engine import Reader; Reader()"
EXPOSE 8080
CMD ["python", "app.py"]
