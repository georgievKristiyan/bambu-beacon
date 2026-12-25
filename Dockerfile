FROM python:3-alpine
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py index.html ./
ENV DATA_DIR=/data
USER nobody
CMD ["python", "app.py"]
