# Словарь ИТ-сленга

FastAPI + статический фронтенд в одном приложении. Бэкенд отдаёт `/api/*`, фронтенд раздаётся с `/`.

## Локальный запуск

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\.venv\Scripts\python -m uvicorn backend.main:app --reload --port 8000
```

Откройте http://127.0.0.1:8000. При первом старте создаётся администратор
(по умолчанию `admin` / `admin12345`) и словарь заполняется стартовыми терминами.

## Переменные окружения

| Переменная | Назначение |
| --- | --- |
| `LAYERO_DATABASE_URL` | Строка подключения PostgreSQL, которую выдаёт платформа |
| `DATABASE_URL` | Своя строка подключения (fallback: файл `backend/slang.db`) |
| `ADMIN_USERNAME`, `ADMIN_PASSWORD` | Учётка администратора при первом старте |
| `SMTP_*` | Отправка писем (необязательно) |

## Деплой на Layero

1. Проект уже настроен: `layero.json` объявляет `python_web` и запуск `uvicorn backend.main:app --host 0.0.0.0 --port $PORT`.
2. В панели проекта подключите базу PostgreSQL — платформа сама передаст `LAYERO_DATABASE_URL`.
3. Задайте в переменных окружения `ADMIN_USERNAME` и `ADMIN_PASSWORD`, иначе останется `admin` / `admin12345`.
4. Задеплойте: `npx layero@latest deploy --json`.

Диск контейнера временный, поэтому SQLite годится только для локальной разработки:
без `LAYERO_DATABASE_URL` данные пропадут при перезапуске.