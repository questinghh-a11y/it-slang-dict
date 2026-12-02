# Проект: Словарь ИТ-сленга (учебный)

## Назначение
Учебный проект для колледжа, демонстрационный «сырой продукт». Стабильность важнее продакшн-требований.

## Стек и структура
- FastAPI (`backend/main.py`): API `/api/*`, раздача статики из `frontend/`.
- Фронтенд без сборки: `frontend/index.html`, `app.js`, `style.css`.
- БД: SQLAlchemy. Локально SQLite, на Layero — `LAYERO_DATABASE_URL`, если передан.

## Деплой
- Платформа Layero, проект `it-slang-dict`, стенд: https://it-slang-dict-cli.layero.app/
- Панель: https://app.layero.ru/projects/3148a230-e939-4b38-b633-2a3bdeee1225
- Конфиг `layero.json`: `runtime: python_web`, запуск `uvicorn backend.main:app`, админ через `env`.
- Деплой: `$env:LAYERO_TOKEN='...'; npx layero deploy --json --yes --root . -t python_web`
- Тариф free: диск эфемерный, SQLite обнуляется при деплое и сне контейнера. `db create` требует Pro.

## Решения
- Кэш-заголовки статики `no-store`, поэтому старые версии файлов не залипают.
- IP в журнале берётся из `X-Real-IP` (ставит платформа), иначе последний элемент `X-Forwarded-For`.
- Главная показывает секторы; кнопка «[ ВСЕ ТЕРМИНЫ ]» открывает все записи.
- `/health` проверяет БД.

## UI-провер��и
Playwright в `C:\Users\subin\Temp\pwcheck` (chromium установлен). `browser_verify` в сборке Zipply недоступен — playwright-core отсутствует.
