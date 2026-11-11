# Hotstar Python Flask Service Template

This repository is a **base template** for building Python services using Flask.

---

## Features
- Python 3.13
- Flask Hello World API (`/`)
- Configs for multiple environments (`configs/`)
- OpenAPI spec (`specs/openapi.yaml`)
- Pytest tests
- Dockerized
- GitHub Actions CI

---

## Run Service
```bash
pip install -r requirements.txt
export APP_ENV=local
python src/hotstar_service/app.py
