FROM mcr.microsoft.com/playwright/python:v1.52.0-noble
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
ENV PORT=10000
CMD ["python", "app.py"]
