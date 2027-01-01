FROM python:3.12-slim

WORKDIR /app

COPY proxy-server/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY starsector_glossary/*.py ./starsector_glossary/
COPY proxy-server/*.py ./

EXPOSE 18080

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "18080"]
