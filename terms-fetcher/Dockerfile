FROM python:3.12-slim
WORKDIR /app
COPY terms-fetcher/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY starsector_glossary/*.py ./starsector_glossary/
COPY terms-fetcher/*.py ./
CMD ["python", "main.py"]
