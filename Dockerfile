FROM mcr.microsoft.com/playwright/python:v1.66.0-noble

# تعيين مجلد العمل
WORKDIR /app

# نسخ وتثبيت متطلبات بايثون
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# نسخ كود التطبيق
COPY . .

# متغيرات البيئة
ENV PORT=10000
ENV PYTHONUNBUFFERED=1
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

# أمر التشغيل
CMD ["python", "app.py"]
