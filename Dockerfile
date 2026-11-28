FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Re-generate forecasts if results are missing (normally shipped pre-computed)
RUN test -f outputs/results.json || python engine/run_pipeline.py
EXPOSE 7860
CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "7860"]
