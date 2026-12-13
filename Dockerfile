FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir "stellar-sdk>=17,<18"
COPY orbitpay.py server.py ./
USER nobody
ENV PORT=8000
EXPOSE 8000
CMD ["python", "server.py"]









