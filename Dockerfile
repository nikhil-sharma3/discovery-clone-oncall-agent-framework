FROM 084690408984.dkr.ecr.us-east-1.amazonaws.com/python-3.13:2025.08.08-13.22.22-121b0ab

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ src/
COPY configs/ configs/
COPY specs/ specs/

ENV APP_ENV=local
EXPOSE 8080

CMD ["python", "src/hotstar_service/app.py"]
