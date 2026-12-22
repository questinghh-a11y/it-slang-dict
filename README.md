# Словарь ИТ-сленга

FastAPI + статический фронтенд в одном приложении. Backend отдаёт `/api/*`, frontend — с `/`.

## Локальный запуск

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
$env:ADMIN_USERNAME = "admin"
$env:ADMIN_PASSWORD = "<случайный пароль минимум 16 символов>"
$env:COOKIE_SECURE = "false" # только локальный HTTP
python -m uvicorn backend.main:app --reload --port 8000
```

Без `ADMIN_USERNAME` и `ADMIN_PASSWORD` новый администратор не создаётся. Известных паролей по умолчанию нет. Если база уже содержит администратора, он сохраняется. Миграция не удаляет словарь и пользователей.

## Переменные окружения

| Переменная | Назначение |
|---|---|
| `LAYERO_DATABASE_URL` | PostgreSQL DSN от Layero |
| `DATABASE_URL` | Альтернативный DSN; локально — SQLite |
| `ADMIN_USERNAME` | Имя администратора при первичной инициализации |
| `ADMIN_PASSWORD` | Случайный секрет для администратора, минимум 16 символов |
| `FORCE_ADMIN_PASSWORD_RESET` | Однократная смена пароля существующего администратора и отзыв сессий; после успешного запуска выключить |
| `COOKIE_SECURE` | `true` для HTTPS; `false` только для локального HTTP |
| `SESSION_TTL_HOURS` | Срок жизни сессии, по умолчанию 12 часов |
| `ALLOWED_ORIGINS` | Разрешённые CORS origins через запятую; по умолчанию cross-origin доступ закрыт |
| `TRUST_PROXY_HEADERS` | `true` только если доверенный reverse proxy перезаписывает forwarded headers; для Layero включено в `layero.json` по исходному комментарию проекта об `X-Real-IP` |
| `LOG_RETENTION_DAYS` | Срок хранения журналов, по умолчанию 180 дней |
| `PRIVACY_POLICY_VERSION` | Версия текста согласия |
| `SMTP_*` | Необязательная отправка почты |

## Деплой Layero

1. Используйте managed PostgreSQL и проверьте наличие `LAYERO_DATABASE_URL`.
2. В панели Layero задайте `ADMIN_USERNAME` и новый `ADMIN_PASSWORD` как secrets. Не записывайте секрет в `layero.json`, Git, README или логи.
3. Старый пароль был опубликован в публичном Git — считайте его скомпрометированным. Для существующей базы задайте новый пароль, точное существующее имя администратора и на один запуск включите `FORCE_ADMIN_PASSWORD_RESET=true`. После успешного запуска отключите флаг.
4. Для production оставьте `COOKIE_SECURE=true`; приложение должно обслуживаться по HTTPS.
5. Если нужен реальный IP клиента, включайте `TRUST_PROXY_HEADERS=true` только если прокси перезаписывает заголовки.
6. Перед запуском регистрации заполните placeholders в `frontend/privacy.html` сведениями об операторе, инфраструктуре, местах хранения и контактах.

SQLite годится только для локальной разработки: без постоянной БД данные могут пропасть при перезапуске контейнера.

## Реализованные изменения

- Убран опубликованный пароль и удалены fallback credentials.
- HttpOnly/SameSite cookie, хэш токена в БД, срок жизни сессии, отзыв старых сессий.
- CSRF-маркер для изменяющих API-запросов; CORS без wildcard.
- CSP и security headers на backend; `script-src` без `unsafe-inline`.
- Вывод пользовательского контента через DOM `textContent`, экранирование полей журналов и приветственного email.
- CSV-экспорт нейтрализует формульные значения.
- Согласие проверяется и фиксируется сервером.
- Ограничены попытки входа и регистрации (лимит в памяти процесса; для нескольких worker/реплик нужен Redis/gateway limiter).
- Старые журналы удаляются по `LOG_RETENTION_DAYS`.
- Добавлены регрессионные тесты и CI.

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m compileall -q backend
python -m pytest -q
```
