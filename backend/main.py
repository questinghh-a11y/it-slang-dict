"""
Онлайн-словарь ИТ-сленга — бэкенд.
Локально:  uvicorn main:app --reload --port 8000
Env:       DATABASE_URL, ADMIN_USERNAME, ADMIN_PASSWORD,
           SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD,
           SMTP_FROM, SMTP_FROM_NAME, SMTP_USE_SSL
"""
from __future__ import annotations

import os
import asyncio
import json
import csv
import io
import random
import secrets
import smtplib
import hashlib
import html as html_lib
import time
from threading import Lock
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.utils import formataddr
from pathlib import Path
from typing import Optional

from fastapi import (FastAPI, HTTPException, Query, Depends, Cookie,
                     BackgroundTasks, Request, Response)
from fastapi.responses import StreamingResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, EmailStr, field_validator
from sqlalchemy import (create_engine, Column, Integer, String, Text,
                        Boolean, DateTime, ForeignKey, func, or_, and_,
                        text, inspect)
from sqlalchemy.orm import (declarative_base, sessionmaker, Session,
                            relationship)
from passlib.hash import pbkdf2_sha256


# ---------------- пути и БД ----------------
BASE_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = BASE_DIR.parent / "frontend"

# Layero передаёт строку подключения кmanaged-базе в LAYERO_DATABASE_URL.
DATABASE_URL = (
    os.environ.get("LAYERO_DATABASE_URL")
    or os.environ.get("DATABASE_URL")
    or f"sqlite:///{BASE_DIR / 'slang.db'}"
)
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg2://", 1)
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg2://", 1)

connect_args = {}
if DATABASE_URL.startswith("sqlite"):
    connect_args = {"check_same_thread": False}

engine = create_engine(DATABASE_URL, connect_args=connect_args, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()

SESSION_COOKIE_NAME = os.getenv("SESSION_COOKIE_NAME", "it_slang_session")
SESSION_TTL_HOURS = max(1, int(os.getenv("SESSION_TTL_HOURS", "12")))
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "true").lower() == "true"
PRIVACY_POLICY_VERSION = os.getenv("PRIVACY_POLICY_VERSION", "2026-12-22")
LOG_RETENTION_DAYS = max(1, int(os.getenv("LOG_RETENTION_DAYS", "180")))
ALLOWED_ORIGINS = [v.strip().rstrip("/") for v in os.getenv("ALLOWED_ORIGINS", "").split(",") if v.strip()]
_RATE_BUCKETS: dict[str, list[float]] = {}
_RATE_LOCK = Lock()


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def csv_safe(value) -> str:
    value = "" if value is None else str(value)
    probe = value.lstrip(" \t\r\n")
    return "'" + value if probe.startswith(("=", "+", "-", "@")) else value


def enforce_rate_limit(request: Request, bucket: str, limit: int, window: int) -> None:
    # client_info honors proxy headers only when TRUST_PROXY_HEADERS is explicitly enabled.
    address = client_info(request)[0] or "unknown"
    key = f"{bucket}:{address}"
    now = time.monotonic()
    with _RATE_LOCK:
        recent = [stamp for stamp in _RATE_BUCKETS.get(key, []) if now - stamp < window]
        if len(recent) >= limit:
            retry = max(1, int(window - (now - recent[0])))
            _RATE_BUCKETS[key] = recent
            raise HTTPException(429, "Слишком много запросов. Повторите позже.", headers={"Retry-After": str(retry)})
        recent.append(now)
        _RATE_BUCKETS[key] = recent
        if len(_RATE_BUCKETS) > 10_000:
            stale_before = now - 3600
            for candidate in [
                key for key, stamps in _RATE_BUCKETS.items()
                if not stamps or stamps[-1] < stale_before
            ]:
                _RATE_BUCKETS.pop(candidate, None)


def session_ref_for_request(request: Request) -> Optional[str]:
    raw = request.cookies.get(SESSION_COOKIE_NAME)
    return hash_session_token(raw)[:8] if raw else None


# ---------------- модели ----------------
class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    username = Column(String(50), unique=True, nullable=False, index=True)
    password_hash = Column(String(200), nullable=False)
    email = Column(String(150), nullable=True)
    consent_at = Column(DateTime, nullable=True)
    consent_version = Column(String(40), nullable=True)
    role = Column(String(20), nullable=False, default="user")
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class SessionToken(Base):
    __tablename__ = "sessions"
    token = Column(String(64), primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"),
                     nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    expires_at = Column(DateTime, nullable=True, index=True)
    user = relationship("User")


class Term(Base):
    __tablename__ = "terms"
    id = Column(Integer, primary_key=True)
    term = Column(String(200), nullable=False, unique=True, index=True)
    definition = Column(Text, nullable=False)
    example = Column(Text, nullable=False, default="")
    category = Column(String(80), nullable=False, index=True)
    created_by_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"),
                           nullable=True)
    created_by = Column(String(50), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow,
                        onupdate=datetime.utcnow)


class EditLog(Base):
    __tablename__ = "edit_log"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=True)
    username = Column(String(50), nullable=False, index=True)
    action = Column(String(30), nullable=False, index=True)
    target_type = Column(String(20), nullable=False)
    target_id = Column(Integer, nullable=True)
    target_name = Column(String(200), nullable=True)
    details = Column(Text, nullable=True)
    ip_address = Column(String(64), nullable=True)
    user_agent = Column(String(300), nullable=True)
    session_ref = Column(String(12), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow,
                        index=True)


# ---------------- миграция ----------------
def migrate():
    inspector = inspect(engine)
    tables = inspector.get_table_names()

    if "users" in tables:
        cols = {c["name"] for c in inspector.get_columns("users")}
        with engine.begin() as conn:
            if "email" not in cols:
                conn.execute(text("ALTER TABLE users ADD COLUMN email VARCHAR(150)"))
            if "consent_at" not in cols:
                conn.execute(text("ALTER TABLE users ADD COLUMN consent_at TIMESTAMP"))
            if "consent_version" not in cols:
                conn.execute(text("ALTER TABLE users ADD COLUMN consent_version VARCHAR(40)"))

    if "sessions" in tables:
        cols = {c["name"] for c in inspect(engine).get_columns("sessions")}
        if "expires_at" not in cols:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE sessions ADD COLUMN expires_at TIMESTAMP"))
                conn.execute(text("DELETE FROM sessions"))

    if "edit_log" in tables:
        cols = {c["name"] for c in inspector.get_columns("edit_log")}
        with engine.begin() as conn:
            if "ip_address" not in cols:
                conn.execute(text("ALTER TABLE edit_log ADD COLUMN ip_address VARCHAR(64)"))
            if "user_agent" not in cols:
                conn.execute(text("ALTER TABLE edit_log ADD COLUMN user_agent VARCHAR(300)"))
            if "session_ref" not in cols:
                conn.execute(text("ALTER TABLE edit_log ADD COLUMN session_ref VARCHAR(12)"))


# ---------------- SMTP ----------------
SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_FROM = os.environ.get("SMTP_FROM", SMTP_USER or "noreply@example.com")
SMTP_FROM_NAME = os.environ.get("SMTP_FROM_NAME", "Словарь ИТ-сленга")
SMTP_USE_SSL = os.environ.get("SMTP_USE_SSL", "false").lower() == "true"


def smtp_configured() -> bool:
    return bool(SMTP_HOST and SMTP_USER and SMTP_PASSWORD)


def send_email(to_email: str, subject: str, body_text: str,
               body_html: Optional[str] = None) -> bool:
    if not smtp_configured():
        print("[smtp] не настроен, письмо не отправлено")
        return False

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = formataddr((SMTP_FROM_NAME, SMTP_FROM))
    msg["To"] = to_email

    msg.attach(MIMEText(body_text, "plain", "utf-8"))
    if body_html:
        msg.attach(MIMEText(body_html, "html", "utf-8"))

    try:
        if SMTP_USE_SSL or SMTP_PORT == 465:
            server = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=20)
        else:
            server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20)
            server.starttls()
        server.login(SMTP_USER, SMTP_PASSWORD)
        server.sendmail(SMTP_FROM, [to_email], msg.as_string())
        server.quit()
        return True
    except Exception as e:
        print(f"[smtp] ошибка отправки на {to_email}: {e}")
        return False


def render_welcome(username: str):
    subject = "Добро пожаловать в Словарь ИТ-сленга"
    text = (f"Привет, {username}!\n\n"
            f"Твой аккаунт создан.\n\n— Словарь ИТ-сленга")
    safe_username = html_lib.escape(username)
    html = f"""<!doctype html>
<html><body style="font-family:sans-serif;background:#0f1117;color:#e6e9ef;padding:24px">
<div style="max-width:520px;margin:auto;background:#171a23;border-radius:16px;padding:28px;border:1px solid #2a2f3d">
<h2 style="color:#22d3ee;margin:0 0 16px">Привет, {safe_username}!</h2>
<p style="line-height:1.6;color:#cdd3e0">Твой аккаунт создан.</p>
<p style="color:#8b93a7;font-size:13px;margin-top:24px">— Словарь ИТ-сленга</p>
</div></body></html>"""
    return subject, text, html


# ---------------- пароли и логи ----------------
def hash_password(pw: str) -> str:
    return pbkdf2_sha256.using(rounds=600_000).hash(pw)


def verify_password(pw: str, hashed: str) -> bool:
    try:
        return pbkdf2_sha256.verify(pw, hashed)
    except Exception:
        return False


def client_info(request: Optional[Request]) -> tuple[Optional[str], Optional[str]]:
    if request is None:
        return None, None
    ip = request.client.host if request.client else None
    if os.getenv("TRUST_PROXY_HEADERS", "false").lower() == "true":
        forwarded = request.headers.get("x-forwarded-for")
        real_ip = request.headers.get("x-real-ip")
        # The platform appends its trusted hop to this chain; use the final value.
        candidate = real_ip or (forwarded.split(",")[-1].strip() if forwarded else "")
        if candidate:
            ip = candidate[:64]
    ua = request.headers.get("user-agent")
    if ua and len(ua) > 300:
        ua = ua[:297] + "..."
    return ip, ua


def log_action(db: Session, user, action: str, target_type: str,
               target_id: Optional[int] = None,
               target_name: Optional[str] = None,
               details: Optional[str] = None,
               request: Optional[Request] = None,
               session_ref: Optional[str] = None):
    ip, ua = client_info(request)
    db.add(EditLog(
        user_id=user.id if user else None,
        username=user.username if user else "guest",
        action=action,
        target_type=target_type,
        target_id=target_id,
        target_name=target_name,
        details=details,
        ip_address=ip,
        user_agent=ua,
        session_ref=session_ref,
    ))


# ---------------- зависимости ----------------
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_current_user(
    session_cookie: Optional[str] = Cookie(None, alias=SESSION_COOKIE_NAME),
    db: Session = Depends(get_db),
) -> Optional[User]:
    if not session_cookie:
        return None
    sess = db.get(SessionToken, hash_session_token(session_cookie))
    if not sess:
        return None
    if not sess.expires_at or sess.expires_at <= datetime.utcnow():
        db.delete(sess)
        db.commit()
        return None
    return sess.user


def require_user(user: Optional[User] = Depends(get_current_user)) -> User:
    if not user:
        raise HTTPException(401, "Требуется вход")
    return user


def require_admin(user: User = Depends(require_user)) -> User:
    if user.role != "admin":
        raise HTTPException(403, "Только для администратора")
    return user


# ---------------- схемы Pydantic ----------------
class RegisterIn(BaseModel):
    username: str = Field(..., min_length=3, max_length=50)
    password: str = Field(..., min_length=12, max_length=200)
    email: Optional[EmailStr] = None
    privacy_consent: bool = Field(...)

    @field_validator("username", mode="before")
    @classmethod
    def trim_username(cls, value):
        return value.strip() if isinstance(value, str) else value


class LoginIn(BaseModel):
    username: str = Field(..., min_length=3, max_length=50)
    password: str = Field(..., min_length=1, max_length=200)

    @field_validator("username", mode="before")
    @classmethod
    def trim_username(cls, value):
        return value.strip() if isinstance(value, str) else value


class ProfileIn(BaseModel):
    email: Optional[EmailStr] = None


class UserOut(BaseModel):
    id: int
    username: str
    role: str
    email: Optional[str] = None
    created_at: datetime
    class Config:
        from_attributes = True


class RoleIn(BaseModel):
    role: str


class TermBase(BaseModel):
    term: str = Field(..., min_length=1, max_length=200)
    definition: str = Field(..., min_length=1)
    example: str = ""
    category: str = Field(..., min_length=1, max_length=80)


class TermCreate(TermBase):
    pass


class TermUpdate(BaseModel):
    term: Optional[str] = Field(None, min_length=1, max_length=200)
    definition: Optional[str] = Field(None, min_length=1)
    example: Optional[str] = None
    category: Optional[str] = Field(None, min_length=1, max_length=80)


class TermOut(TermBase):
    id: int
    created_by: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    class Config:
        from_attributes = True


# ---------------- СТАРТОВЫЕ ДАННЫЕ И ИНИЦИАЛИЗАЦИЯ ----------------
# (Твой огромный массив SEED я скрыл для краткости ответа,
#  вставь свой список SEED = [...] прямо сюда!)
# ---------------- СТАРТОВЫЕ ДАННЫЕ ----------------
SEED = [
    ("Спринт", "Процесс разработки", "Короткий отрезок времени (1–2 недели), за который команда делает выбранный набор задач.", "Взяли в спринт три задачи."),
    ("Стендап", "Процесс разработки", "Ежедневная встреча команды: что сделал, что сделаю, что мешает.", "Стендап в 10:00, уложились за 15 минут."),
    ("Бэклог", "Процесс разработки", "Список всех задач проекта, упорядоченный по приоритету.", "Идея ушла в бэклог."),
    ("Код-ревью", "Процесс разработки", "Проверка чужого кода коллегой перед вливанием в основную ветку.", "Пушни — я на ревью гляну."),
    ("Деплой", "Процесс разработки", "Выкатка кода на сервер, где им пользуются пользователи.", "Деплой в пятницу — плохая примета."),
    ("Баг", "Код и качество", "Ошибка в программе, из-за которой она работает не так.", "Поймал баг в пустом поле."),
    ("Фича", "Код и качество", "Новая функциональность продукта.", "За фичу отвечает фронт."),
    ("Рефакторинг", "Код и качество", "Изменение внутренней структуры кода без изменения внешнего поведения, чтобы улучшить читаемость и сопровождаемость.", "Разбил функцию на три, сохранив поведение."),
    ("Костыль", "Код и качество", "Временное некрасивое решение.", "Поставил костыль перед релизом."),
    ("Сервер", "Инфраструктура", "Компьютер или программа, принимающая запросы.", "Упал сервер — половина клиентов легла."),
    ("Docker", "Инфраструктура", "Платформа контейнеризации: приложение и его зависимости упаковываются в образ и запускаются в изолированных контейнерах.", "Запустили сервис в Docker-контейнере."),
    ("Мониторинг", "Инфраструктура", "Слежение за состоянием сервиса.", "Настроили мониторинг."),
    ("Тимлид", "Команда и роли", "Руководитель команды разработчиков.", "Тимлид раздал задачи."),
    ("Сеньор", "Команда и роли", "Опытный разработчик, решающий сложные задачи сам.", "Сеньор за 20 минут нашёл баг."),
    ("Джун", "Команда и роли", "Начинающий разработчик.", "Джун сделал первую фичу."),
    ("Фронтенд", "Веб и API", "Клиентская часть приложения.", "Кнопку поправит фронт."),
    ("Бэкенд", "Веб и API", "Серверная часть приложения.", "Бэкенд на FastAPI."),
    ("API", "Веб и API", "Интерфейс взаимодействия программ.", "Фронт получает данные по API."),
    ("База данных", "Базы данных", "Организованное хранилище информации.", "Подключились к базе данных."),
    ("SQL", "Базы данных", "Язык структурированных запросов.", "Написал сложный SQL-запрос."),
    ("Тест", "Тестирование", "Проверка работоспособности кода.", "Написал юнит-тест на парсер."),
    ("Мок", "Тестирование", "Заглушка, имитирующая реальный объект.", "Замокал внешний API."),
    ("Хэш", "Безопасность", "Преобразование в строку фиксированной длины.", "Пароли хранят хэшами."),
    ("Уязвимость", "Безопасность", "Слабое место в системе.", "Закрыли уязвимость в библиотеке."),
    ("Коммит", "Git", "Зафиксированное изменение кода.", "Сделал три коммита за день."),
    ("Мерж", "Git", "Слияние одной ветки с другой.", "Мерж в main прошёл без конфликтов."),
    ("Модель", "Data Science / ML", "Обученный алгоритм для предсказаний.", "Модель 92% точности."),
    ("SDK", "Мобильная разработка", "Software Development Kit.", "Скачал Android SDK."),
    ("IP", "Сети", "Уникальный адрес устройства.", "Сервер на 10.0.0.1."),
    ("DNS", "Сети", "Перевод домена в IP.", "DNS не резолвит домен."),
    # --- Процесс разработки ---
    ("Ретро", "Процесс разработки", "Итоговая встреча спринта: что было хорошо, что улучшить.", "На ретро решили сократить созвоны."),
    ("Планирование", "Процесс разработки", "Встреча, где выбирают задачи в спринт.", "Планирование перенесли на утро."),
    ("Оценка", "Процесс разработки", "Прикидка, сколько времени займёт задача.", "Оценка задачи — два дня."),
    ("История", "Процесс разработки", "Пользовательская задача в формате «как... хочу... чтобы».", "Добавили историю про вход по коду."),
    ("Эпик", "Процесс разработки", "Крупная задача, разбитая на истории.", "Эпик по оплате растянулся на квартал."),
    ("Сторипоинты", "Процесс разработки", "Условные единицы сложности задачи.", "Задача потянула на пять сторипоинтов."),
    ("Веха", "Процесс разработки", "Ключевая контрольная точка проекта.", "Закрыли веху по MVP."),
    ("Waterfall", "Процесс разработки", "Каскадная модель: этапы идут строго друг за другом.", "Здесь до сих пор waterfall."),
    ("Agile", "Процесс разработки", "Гибкий подход: короткие циклы и быстрая обратная связь.", "Команда работает по Agile."),
    ("Scrum", "Процесс разработки", "Каркас гибкой разработки: спринты, роли, встречи.", "У нас Scrum с двухнедельными спринтами."),
    ("Kanban", "Процесс разработки", "Доска с колонками: видно движение задач.", "Задачи висят на Kanban-доске."),
    ("WIP", "Процесс разработки", "Работа в процессе; лимит задач одновременно.", "Поставил WIP-лимит на колонку."),
    ("Blocker", "Процесс разработки", "Препятствие, которое останавливает работу.", "Нет доступа к стенду — blocker."),
    ("Deadline", "Процесс разработки", "Крайний срок сдачи работы.", "Дедлайн в пятницу, успеваем."),
    ("Овертайм", "Процесс разработки", "Переработка сверх обычного графика.", "Перед релизом вышел овертайм."),
    ("Phase gate", "Процесс разработки", "Контрольная точка: переход к следующему этапу разрешается после проверки и утверждения результатов предыдущего.", "Проект прошёл phase gate."),
    ("DoD", "Процесс разработки", "Definition of Done: критерии готовности задачи.", "DoD включает тесты и документацию."),
    ("Спайки", "Процесс разработки", "Экспериментальная задача ради исследования.", "Взяли спайк по новой библиотеке."),
    ("Risk", "Процесс разработки", "Возможная проблема, которая может сорвать сроки.", "Главный риск — сменился подрядчик."),
    ("Scope creep", "Процесс разработки", "Неконтролируемый рост требований в ходе проекта.", "Scope creep съел весь спринт."),
    # --- Код и качество ---
    ("Legacy", "Код и качество", "Старый код, который страшно менять.", "Правим legacy без тестов."),
    ("Техдолг", "Код и качество", "Накопленные shortcuts в коде, которые тормозят развитие.", "Погасили техдолг перед новым релизом."),
    ("Линтер", "Код и качество", "Инструмент, находящий подозрительный код до запуска.", "Линтер ругается на пробелы."),
    ("Юнит-тест", "Код и качество", "Проверка отдельной функции изолированно.", "Юнит-тест упал — фиксим функцию."),
    ("Интеграционный тест", "Код и качество", "Проверка совместной работы модулей.", "Интеграционный тест гоняет API целиком."),
    ("E2E-тест", "Код и качество", "Сквозной тест: имитация действий пользователя.", "E2E прогнал заказ от корзины до оплаты."),
    ("Покрытие", "Код и качество", "Доля кода, затронутая тестами.", "Покрытие выросло до 80%."),
    ("CI", "Код и качество", "Continuous Integration: автоматическая сборка и проверка кода.", "CI красный — тест упал."),
    ("CD", "Код и качество", "Continuous Delivery/Deployment: автоматический выпуск версий.", "CD катит релиз каждый вечер."),
    ("Pipeline", "Код и качество", "Цепочка шагов: сборка → тест → выкладка.", "Пайплайн прошёл за 6 минут."),
    ("Хардкод", "Код и качество", "Вбитые в код значения вместо конфига.", "Здесь захардкожен путь к базе."),
    ("Флаг", "Код и качество", "feature flag — переключатель включения функции.", "Фича скрыта за флагом."),
    ("Hotfix", "Код и качество", "Срочный фикс проблемы прямо на проде.", "Выкатили hotfix авторизации."),
    ("Tech debt backlog", "Код и качество", "Список накопленных задач по улучшению кода.", "Техдолг ушёл в отдельный бэклог."),
    ("Dead code", "Код и качество", "Код, который больше не используется.", "Вычистили dead code из модуля."),
    ("Цикломатическая сложность", "Код и качество", "Мера числа ветвлений в функции.", "Сложность функции 14 — пора делить."),
    ("Code smell", "Код и качество", "Признак того, что код устроен плохо.", "Длинный метод — типичный code smell."),
    ("Копипаста", "Код и качество", "Повторение кусков кода вместо выделения общего.", "Опять копипаста вместо функции."),
    ("Anemic model", "Код и качество", "Модель без логики, только поля.", "Домен состоит из анемичных моделей."),
    ("God object", "Код и качество", "Один класс, отвечающий за всё.", "Manager стал god object."),
    ("Side effect", "Код и качество", "Изменение состояния вне самой функции.", "Функция пишет в файл — side effect."),
    ("Immutable", "Код и качество", "Неизменяемый после создания объект.", "Держим immutable-конфиг."),
    ("Деприкейтед", "Код и качество", "Устаревшая функция, которую скоро уберут.", "Метод помечен deprecated."),
    ("Coverage gap", "Код и качество", "Участок кода, не покрытый тестами.", "У аутентификации coverage gap."),
    ("Regression", "Код и качество", "Повторная поломка того, что раньше работало.", "Ловим regression после рефакторинга."),
    ("Sanity check", "Код и качество", "Быстрая проверка, что ничего не сломалось.", "Sanity прогнали перед демо."),
    ("Performance tuning", "Код и качество", "Оптимизация производительности приложения: поиск узких мест и снижение времени или стоимости выполнения операций.", "Tuning сделал запрос вдвое быстрее."),
    # --- Инфраструктура ---
    ("Контейнер", "Инфраструктура", "Изолированная среда для запуска приложения.", "Контейнер поднялся за секунду."),
    ("Оркестрация", "Инфраструктура", "Автоуправление множеством контейнеров.", "Оркестрацию отдали Kubernetes."),
    ("Kubernetes", "Инфраструктура", "Система управления контейнерами.", "Kubernetes перезапустил упавший pod."),
    ("Pod", "Инфраструктура", "Минимальная единица в Kubernetes — один или несколько контейнеров.", "Pod уходит в OOM."),
    ("Кластер", "Инфраструктура", "Группа серверов, работающих как единая система.", "Кластер пережил отказ узла."),
    ("Load balancer", "Инфраструктура", "Распределяет запросы по серверам.", "LB перевёл трафик на второй инстанс."),
    ("Reverse proxy", "Инфраструктура", "Прокси, принимающий запросы вместо приложения.", "Nginx стоит reverse-proxy."),
    ("VPS", "Инфраструктура", "Виртуальный выделенный сервер.", "Сайт крутится на дешёвом VPS."),
    ("Cloud", "Инфраструктура", "Аренда инфраструктуры по требованию.", "Мигнули в облако."),
    ("IaC", "Инфраструктура", "Infrastructure as Code — инфраструктура описывается кодом.", "Сервера разворачиваются через IaC."),
    ("Terraform", "Инфраструктура", "Инструмент декларативного описания инфраструктуры.", "План Terraform показал новые машины."),
    ("Ansible", "Инфраструктура", "Автоматизация настройки серверов по SSH.", "Ansible поставил nginx на десяток машин."),
    ("Бэкап", "Инфраструктура", "Резервная копия данных.", "Бэкап сняли ночью."),
    ("Restore", "Инфраструктура", "Восстановление из бэкапа.", "Restore занял сорок минут."),
    ("Uptime", "Инфраструктура", "Время бесперебойной работы сервиса.", "Uptime держится 99.9%."),
    ("Failover", "Инфраструктура", "Автопереход на резервный узел.", "Failover сработал мгновенно."),
    ("Автоскейлинг", "Инфраструктура", "Автоматическое добавление мощностей под нагрузкой.", "Autoscaling поднял три инстанса."),
    ("SRE", "Инфраструктура", "Site Reliability Engineer: инженер надёжности сайта.", "SRE отключил шумный алерт."),
    ("DevOps", "Инфраструктура", "Специалист, связывающий разработку и эксплуатацию.", "DevOps поправил CI."),
    ("Latency", "Инфраструктура", "Задержка ответа системы.", "Latency выросла из-за сети."),
    ("Throughput", "Инфраструктура", "Число запросов, обрабатываемых в секунду.", "Throughput упёрся в базу."),
    ("Rate limit", "Инфраструктура", "Ограничение частоты запросов.", "API вернул 429 — rate limit."),
    ("Кеш", "Инфраструктура", "Быстрое хранилище часто используемых данных.", "Кеш отбил половину запросов."),
    ("Redis", "Инфраструктура", "Популярное in-memory хранилище и брокер.", "Сессии вынесли в Redis."),
    ("Bare metal", "Инфраструктура", "Собственные физические серверы без виртуализации.", "Базу вывели на bare metal."),
    ("Idempotency", "Инфраструктура", "Повторный запрос даёт тот же результат.", "Retry оказался безопасным благодаря идемпотентности."),
    ("Probe", "Инфраструктура", "Проверка живости или готовности сервиса.", "Probe вернул 200 — alive."),
    # --- Команда и роли ---
    ("PM", "Команда и роли", "Product Manager: управляет продуктом и приоритетами.", "PM расставил приоритеты на месяц."),
    ("PO", "Команда и роли", "Product Owner: владелец бэклога продукта.", "PO принял историю на демо."),
    ("SA", "Команда и роли", "System Analyst: аналитик, переводящий требования в спецификации.", "SA собрал требования по биллингу."),
    ("Стример", "Команда и роли", "Разработчик, ведущий прямые трансляции работы.", "Стример на coding-stream набрал фоловеров."),
    ("Middle", "Команда и роли", "Разработчик среднего уровня, работает уверенно и самостоятельно.", "Middle закрыл эпик на неделю."),
    ("Миддл", "Команда и роли", "Разговорный вариант слова middle.", "Наш миддл закрыл две задачи."),
    ("Техлид", "Команда и роли", "Технический руководитель направления.", "Техлид утвердил стек."),
    ("Тиммат", "Команда и роли", "Член команды, исполняющий задачи.", "Тиммат взял первый тикет."),
    ("Onboarding", "Команда и роли", "Введение новичка в проект и процессы.", "Onboarding занял три дня."),
    ("Buddy", "Команда и роли", "Наставник нового сотрудника.", "Buddy помог разобраться в структуре кода."),
    ("Standup notes", "Команда и роли", "Письменные заметки вместо голосового стендапа.", "Сегодня standup notes в чате."),
    ("1:1", "Команда и роли", "Регулярная личная встреча с руководителем.", "На 1:1 обсудили карьерный план."),
    ("Feedback", "Команда и роли", "Отзыв о работе коллеги или продукта.", "Дали честный feedback на PR."),
    ("Peer review", "Команда и роли", "Взаимная оценка качества работы внутри команды.", "Peer review вскрывает слепые зоны."),
    ("Retrospective", "Команда и роли", "Формальное ретро: разбор успехов и проблем.", "Ретро прошло спокойно, договорились о фичах."),
    ("Hiring freeze", "Команда и роли", "Временный запрет на найм.", "В компании hiring freeze до весны."),
    ("Offer", "Команда и роли", "Предложение о приёме на работу.", "Принял offer."),
    ("Notice period", "Команда и роли", "Срок отработки перед уходом.", "Notice period два месяца."),
    ("Handover", "Команда и роли", "Передача дел перед уходом.", "Handover растянулся на неделю."),
    ("Burnout", "Команда и роли", "Эмоциональное истощение от работы.", "Пора взять отпуск — burnout близко."),
    ("Soft skills", "Команда и роли", "Навыки общения и командной работы.", "Soft skills ускорили ревью."),
    ("Hard skills", "Команда и роли", "Профессионально-технические навыки.", "Хардскилл по Kafka подтянул senior."),
    ("Team lead sync", "Команда и роли", "Встреча тимлидов разных команд.", "Sync тимлидов свёл Roadmap воедино."),
    ("Team building", "Команда и роли", "Мероприятия для сплочения команды.", "Team building в escape-room."),
    ("Offsite", "Команда и роли", "Совместный выезд команды для работы или отдыха.", "Offsite прошёл в Казани."),
    # --- Веб и API ---
    ("REST", "Веб и API", "Стиль API на HTTP-методах и ресурсах.", "Эндпоинт соответствует REST."),
    ("GraphQL", "Веб и API", "Язык запросов, где клиент сам выбирает поля.", "GraphQL вернул ровно нужные поля."),
    ("WebSocket", "Веб и API", "Постоянное двустороннее соединение поверх HTTP.", "Чаты работают на WebSocket."),
    ("Webhook", "Веб и API", "HTTP-коллбек: сторонний сервис уведомляет ваш URL.", "Платёж пришёл вебхуком."),
    ("HTTP", "Веб и API", "Протокол передачи гипертекста.", "Ответ пришёл с HTTP 200."),
    ("HTTPS", "Веб и API", "HTTP поверх шифрования TLS.", "Всё меню на HTTPS."),
    ("Cookie", "Веб и API", "Небольшие данные браузера с сайтом.", "Сессия хранится в cookie."),
    ("Session", "Веб и API", "Продолжение работы пользователя между запросами.", "Сессия истекла через час."),
    ("JWT", "Веб и API", "JSON Web Token — подписанный токен входа.", "JWT истёк, надо relogin."),
    ("OAuth", "Веб и API", "Протокол авторизации у сторонних провайдеров.", "Вход через Google — OAuth."),
    ("CORS", "Веб и API", "Политика доступа страниц к чужим API.", "CORS заблокировал fetch."),
    ("CSRF", "Веб и API", "Атака, заставляющая пользователя сделать нежелательное действие.", "CSRF-токен вставили в форму."),
    ("DOM", "Веб и API", "Структура HTML-документа в виде дерева объектов.", "DOM перерисовался слайдером."),
    ("SPA", "Веб и API", "Одностраничное приложение.", "SPA швыряет роуты без перезагрузки."),
    ("SSR", "Веб и API", "Server-Side Rendering: страница собирается на сервере.", "SSR улучшил SEO."),
    ("Middleware", "Веб и API", "Слой обработки между запросом и логикой.", "Middleware добавил логирование."),
    ("Endpoint", "Веб и API", "Конкретный маршрут API.", "POST /api/terms — endpoint создания."),
    ("Payload", "Веб и API", "Тело запроса или ответа.", "Payload превысил лимит."),
    ("Status code", "Веб и API", "Код ответа HTTP: 200, 404, 500...", "Сервис вернул 503."),
    ("Retry", "Веб и API", "Повтор запроса после сбоя.", "Retry с backoff спас систему."),
    ("Backoff", "Веб и API", "Увеличение паузы между попытками.", "Exponential backoff снизил пики."),
    ("Throttling", "Веб и API", "Замедление или отсечение лишних запросов.", "Throttling защитил базу."),
    ("Graceful degradation", "Веб и API", "Сервис продолжает работать, пусть и хуже.", "Без карты сайт остался читаемым."),
    ("Polling", "Веб и API", "Регулярный опрос сервера о состоянии.", "Клиенты стоят на polling каждые 5 секунд."),
    ("Long polling", "Веб и API", "Polling, где ответ задерживается до события.", "Уведомления переехали на long polling."),
    # --- Базы данных ---
    ("PostgreSQL", "Базы данных", "Промышленная открытая СУБД.", "Переехали на PostgreSQL."),
    ("MySQL", "Базы данных", "Одна из самых популярных открытых СУБД.", "WordPress живёт на MySQL."),
    ("NoSQL", "Базы данных", "Нереляционные хранилища.", "Логи лежат в NoSQL."),
    ("MongoDB", "Базы данных", "Документоориентированная СУБД.", "Модели хранятся в MongoDB."),
    ("Schema", "Базы данных", "Описание структуры данных.", "Схема таблицы обновилась."),
    ("Index", "Базы данных", "Структура для быстрого поиска по таблице.", "По user_id построили индекс."),
    ("Транзакция", "Базы данных", "Группа операций «всё или ничего».", "Транзакция откатилась при ошибке."),
    ("ACID", "Базы данных", "Свойства надёжных транзакций.", "ACID гарантирует целостность."),
    ("JOIN", "Базы данных", "Объединение таблиц по условию.", "JOIN по двум ключам."),
    ("Migration", "Базы данных", "Скрипт изменения схемы БД.", "Миграция добавила поле email."),
    ("ORM", "Базы данных", "Object-Relational Mapping: работа с БД через объекты.", "ORM скрыл сырые SQL-запросы."),
    ("Sharding", "Базы данных", "Разбиение большой таблицы по нескольким серверам.", "Sharding поднял throughput."),
    ("Replication", "Базы данных", "Копирование данных на другие узлы.", "Replication держит три копии."),
    ("Backup snapshot", "Базы данных", "Мгновенная копия состояния БД.", "Snapshot сняли перед обновлением."),
    ("Connection pool", "Базы данных", "Набор переиспользуемых соединений.", "Pool порезал таймауты."),
    ("Lock", "Базы данных", "Блокировка строки или таблицы.", "UPDATE залочил строку."),
    ("Deduplication", "Базы данных", "Удаление повторов данных.", "Dedup чистит справочник телефонов."),
    ("Constraint", "Базы данных", "Ограничение целостности (NOT NULL, UNIQUE...).", "UNIQUE constraint не пропустил дубль."),
    ("N+1 problem", "Базы данных", "Классическая ORM-ошибка: сотни мелких запросов вместо одного.", "Оптимизировали N+1 join’ом."),
    # --- Тестирование ---
    ("Bug report", "Тестирование", "Описание дефекта с шагами воспроизведения.", "Оформил bug report в Jira."),
    ("Test case", "Тестирование", "Пошаговая проверка какого-то сценария.", "Составили test case на вход."),
    ("Smoke test", "Тестирование", "Быстрая проверка главного сценария.", "Smoke прошёл — катим дальше."),
    ("Exploratory testing", "Тестирование", "Свободный поиск проблем без готовых сценариев.", "Exploratory нашёл три краша."),
    ("Stub", "Тестирование", "Минимальная заглушка без поведения.", "Stub вернул фиксированные данные."),
    ("Fixture", "Тестирование", "Подготовленные данные для теста.", "Fixture с 1000 строк едет в CI."),
    ("Assertion", "Тестирование", "Проверка соответствия результата ожиданию.", "Assertion сравнил сумму заказа."),
    ("Flaky test", "Тестирование", "Тест, падающий то и дело без изменений в коде.", "Flaky переписали на deterministic."),
    ("Mock server", "Тестирование", "Фальшивый сервер для автономной разработки.", "Front dev смотрит на mock server."),
    ("Load testing", "Тестирование", "Проверка под искусственно высокой нагрузкой.", "Load test выдержал 500 rps."),
    ("Stress testing", "Тестирование", "Поиск предела прочности системы.", "Stress добил слабое звено."),
    ("Canary release", "Тестирование", "Выпуск новой версии маленькой части пользователей.", "Canary прикрыли через час."),
    ("A/B тест", "Тестирование", "Сравнение двух вариантов между пользователями.", "A/B поднял конверсию на 4%."),
    ("UAT", "Тестирование", "User Acceptance Testing: приемка заказчиком.", "UAT прошёл без замечаний."),
    ("Regression suite", "Тестирование", "Набор старых тестов на постоянные проверки.", "Suite гоняют каждую ночь."),
    ("Static analysis", "Тестирование", "Автоматический разбор кода без запуска.", "Static analysis поймал null path."),
    # --- Безопасность ---
    ("SQL injection", "Безопасность", "Внедрение SQL через параметры запроса.", "Защитились от SQL injection."),
    ("XSS", "Безопасность", "Cross-Site Scripting: внедрение чужого JS на страницу.", "Экранируем input против XSS."),
    ("Brute force", "Безопасность", "Перебор паролей атакующим.", "После 5 попыток аккаунт блокируется."),
    ("Two-factor auth", "Безопасность", "Вход с дополнительным вторым фактором.", "Включили two-factor по SMS."),
    ("Token", "Безопасность", "Строка-доступ вместо логина в каждый запрос.", "Bearer token передаётся в header."),
    ("Salt", "Безопасность", "Случайная добавка к паролю перед хэшированием.", "Salt усложняет радужные таблицы."),
    ("Encryption", "Безопасность", "Шифрование данных.", "Данные шифруются at rest."),
    ("TLS", "Безопасность", "Протокол защищённой связи.", "Renewal TLS прошёл штатно."),
    ("Firewall", "Безопасность", "Сетевой фильтр трафика.", "Firewall закрыл порт 3306."),
    ("VPN", "Безопасность", "Приватный канал поверх публичной сети.", "Админка доступна только через VPN."),
    ("Security audit", "Безопасность", "Плановая проверка безопасности.", "Audit нашёл старую зависимость."),
    ("Patch management", "Безопасность", "Своевременное обновление компонентов.", "Patch management prevents CVE reuse."),
    ("CVE", "Безопасность", "Индекс опубликованной уязвимости.", "PoC для CVE-2026-xxxx готов."),
    # --- Git ---
    ("Репозиторий", "Git", "Хранилище кода с историей изменений.", "Клонировали репозиторий."),
    ("Branch", "Git", "Отдельная линия разработки.", "Фичи живут в своём branch."),
    ("Merge conflict", "Git", "Столкновение изменений при слиянии.", "Решил merge conflict руками."),
    ("Pull request", "Git", "Предложение влить ветку после ревью.", "PR завис на ревью."),
    ("Rebase", "Git", "Перенос коммитов на новую базу.", "Rebase пригладил историю."),
    ("Squash", "Git", "Объединение серии коммитов в один.", "Squash подготовил чистый commit."),
    ("Tag", "Git", "Метка на определённой точке истории.", "Срелизили tag v1.2.0."),
    ("Cherry-pick", "Git", "Перенос конкретного коммита в другую ветку.", "Cherry-picked фикс на prod-ветку."),
    ("Detached HEAD", "Git", "Работа не на ветке, а на конкретном коммите.", "Зашёл в detached HEAD при отладке."),
    ("Submodule", "Git", "Вложенный репозиторий внутри другого.", "Общая либа живёт в submodule."),
    ("Stash", "Git", "Временно спрятанные локальные изменения.", "Stash забрал правки перед pull."),
    ("Blame", "Git", "Кто и когда менял каждую строку.", "git blame раскрыл автора бага."),
    ("Fork", "Git", "Своя копия чужого репозитория.", "Форк пошёл вверх по stream."),
    ("Clone", "Git", "Локальная копия удалённого репозитория.", "Clone вытянул всю историю."),
    ("Origin", "Git", "Имя основного удалённого репозитория.", "Push в origin/main ушёл успешно."),
    ("Ignore file", "Git", "Файл с перечнем исключений из контроля версий.", ".gitignore прячет slang.db."),
    # --- Data Science / ML ---
    ("Dataset", "Data Science / ML", "Набор данных для обучения или проверки.", "Dataset почистили от дубликатов."),
    ("Feature", "Data Science / ML", "Отдельный признак объекта в данных.", "Прикрутили feature возраста."),
    ("Label", "Data Science / ML", "Правильный ответ для обучающего примера.", "Labels разметили вручную."),
    ("Overfitting", "Data Science / ML", "Модель зазубрила обучение и не работает на новых данных.", "Overfitting виден по разнице метрик."),
    ("Underfitting", "Data Science / ML", "Модель слишком проста и плохо учит даже train.", "Underfitting — увеличим слой."),
    ("Train/test split", "Data Science / ML", "Разделение данных на обучение и проверку.", "Split держит 80/20."),
    ("Accuracy", "Data Science / ML", "Доля правильных ответов модели.", "Accuracy вышла 94%."),
    ("Precision", "Data Science / ML", "Насколько предсказания «да» действительно верны.", "Precision важна при расходах на ложные срабатывания."),
    ("Recall", "Data Science / ML", "Какую долю настоящих positives нашли.", "Recall приоритетен для мошенничества."),
    ("Confusion matrix", "Data Science / ML", "Таблица типов ошибок классификатора.", "Matrix показала перекос класса B."),
    ("Hyperparameter", "Data Science / ML", "Настройка модели, задаётся до обучения.", "Подбираем hyperparameters через grid search."),
    ("Gradient descent", "Data Science / ML", "Метод обучения, шагающий вниз по ошибке.", "Learning rate крутит gradient descent."),
    ("Neural network", "Data Science / ML", "Модель из слоёв нейронов.", "Network научилась читать капчу."),
    ("LLM", "Data Science / ML", "Большая языковая модель.", "LLM переписали письма."),
    ("Prompt", "Data Science / ML", "Текстовая инструкция модели.", "Prompt уточнили — ответы стали строже."),
    ("Fine-tuning", "Data Science / ML", "Дообучение готовой модели под свою задачу.", "Fine-tuning поднял F1 на 6 пунктов."),
    ("Embedding", "Data Science / ML", "Векторное представление смысла.", "Embeddings сравнили похожие отзывы."),
    ("Vector DB", "Data Science / ML", "База поиска по векторам.", "Поиск соседей идёт в vector DB."),
    ("ETL", "Data Science / ML", "Extract–Transform–Load: перенос данных между хранилищами.", "Nightly ETL льёт данные в warehouse."),
    ("Dashboard", "Data Science / ML", "Визуальная панель метрик.", "Dashboard обновился за ночь."),
    ("BI", "Data Science / ML", "Business Intelligence: анализ данных для бизнеса.", "BI отвечает на вопрос «почему упали продажи»."),
    ("EDA", "Data Science / ML", "Первичный осмотр данных: распределения, аномалии.", "EDA показал выбросы в age."),
    ("Correlation", "Data Science / ML", "Статистическая связь величин.", "Корреляция уровней дохода и просмотров — 0.2."),
    ("Anomaly detection", "Data Science / ML", "Автопоиск необычных событий в данных.", "Anomaly detection поймал всплеск списаний."),
    ("Inference", "Data Science / ML", "Работа обученной модели на боевых данных.", "Inference держит 50 ms."),
    # --- Мобильная разработка ---
    ("APK", "Мобильная разработка", "Установочный пакет Android-приложения.", "APK собрали debug-сертификатом."),
    ("IPA", "Мобильная разработка", "Установочный пакет iOS-приложения.", "IPA прошла через TestFlight."),
    ("Flutter", "Мобильная разработка", "Google-фреймворк кроссплатформенных приложений.", "Мобильный клиент на Flutter."),
    ("React Native", "Мобильная разработка", "Meta-фреймворк мобильных приложений на React.", "RN пережил официальный upgrade."),
    ("Emulator", "Мобильная разработка", "Виртуальное устройство для запуска приложения.", "Эмулятор Android Pixel показал белый экран."),
    ("Push notification", "Мобильная разработка", "Серверное сообщение на телефон.", "Push пришёл через APNs."),
    ("Store review", "Мобильная разработка", "Проверка приложения модератором маркета.", "Review отклонил сборку."),
    ("OTA update", "Мобильная разработка", "Обновление приложения «по воздуху».", "OTA накатился без переустановки."),
    ("Crash report", "Мобильная разработка", "Автоматический отчет о падении приложения.", "Crash report открыл сессию от 12:03."),
    ("Deep link", "Мобильная разработка", "Ссылка, открывающая конкретный экран приложения.", "Deep link ведёт в профиль."),
    # --- Сети ---
    ("TCP", "Сети", "Надёжный потоковый протокол соединений.", "TCP гарантирует порядок пакетов."),
    ("UDP", "Сети", "Быстрый протокол без гарантий доставки.", "Голос идёт по UDP."),
    ("Port", "Сети", "Номер сервиса на машине.", "Порт 443 отвечает HTTPS."),
    ("Proxy", "Сети", "Посредник в сетевом трафике.", "Доступ к API через proxy."),
    ("SSH", "Сети", "Протокол удалённого управления сервером.", "Заходим по SSH на прод."),
    ("Firewall rule", "Сети", "Правило, разрешающее или запрещающее трафик.", "Rule пустил office IP внутрь."),
    ("LAN", "Сети", "Локальная сеть.", "LAN до 1 Gbps."),
    ("Bandwidth", "Сети", "Пропускная способность канала.", "Bandwidth переполнен ночью."),
    ("Traceroute", "Сети", "Диагностика пути пакета до сервера.", "Traceroute показал узкий hop."),
    ("CDN", "Сети", "Сеть серверов, отдающих статику ближе к пользователю.", "JS раздается через CDN."),
    # --- DevOps ---
    ("Monolith", "DevOps", "Приложение в виде единого большого блока.", "Monolith распилили на модули."),
    ("Microservices", "DevOps", "Набор небольших независимых сервисов.", "Микросервисы складируют logs в S3."),
    ("Observability", "DevOps", "Возможность понять состояние системы по данным.", "Traces закрыли observability."),
    ("Alerting", "DevOps", "Автооповещения о проблемах.", "Pager разбудил дежурного в 4 утра."),
    ("Incident", "DevOps", "Зарегистрированный случай сбоя сервиса.", "Incident закрыли за 20 минут."),
    ("Post-mortem", "DevOps", "Разбор аварии после ее устранения.", "Post-mortem назначил owner каждому пункту."),
    ("Runbook", "DevOps", "Инструкция дежурного по действиям при аварии.", "Runbook помог без паники."),
    ("On-call", "DevOps", "График дежурств по сервису.", "Next week я on-call."),
    ("Blue-green deployment", "DevOps", "Схема переключения трафика между двумя одинаковыми средами.", "Blue-green откатывается за секунды."),
    ("Rolling update", "DevOps", "Пошаговое обновление узлов без простоя.", "Rolling update прошёл тихо."),
]
# ------------------------------------------------

def ensure_admin_exists():
    db = SessionLocal()
    try:
        username = os.getenv("ADMIN_USERNAME", "").strip()
        password = os.getenv("ADMIN_PASSWORD", "")
        force_reset = os.getenv("FORCE_ADMIN_PASSWORD_RESET", "false").lower() == "true"
        admin = db.query(User).filter(User.role == "admin").first()
        if admin and force_reset:
            if len(password) < 16 or len(username) < 3:
                raise RuntimeError("Для сброса задайте ADMIN_USERNAME и ADMIN_PASSWORD не короче 16 символов")
            target = db.query(User).filter(func.lower(User.username) == username.lower(), User.role == "admin").first()
            if not target:
                raise RuntimeError("ADMIN_USERNAME не совпадает с существующим администратором")
            target.password_hash = hash_password(password)
            db.query(SessionToken).delete(synchronize_session=False)
            db.commit()
            print("[init] пароль администратора обновлён; все сессии отозваны")
            return
        if admin:
            return
        if len(username) < 3 or len(password) < 16:
            raise RuntimeError("Не найден администратор. Задайте ADMIN_USERNAME и ADMIN_PASSWORD (не менее 16 символов).")
        existing = db.query(User).filter(func.lower(User.username) == username.lower()).first()
        if existing:
            raise RuntimeError("ADMIN_USERNAME уже занят обычной учётной записью")
        db.add(User(username=username, password_hash=hash_password(password), role="admin"))
        db.commit()
        print(f"[init] создан администратор: {username}")
    finally:
        db.close()


def seed_terms_if_empty():
    """Добавляет только те SEED-термины, которых ещё нет в базе."""
    db = SessionLocal()
    try:
        admin = db.query(User).filter(User.role == "admin").first()
        admin_id = admin.id if admin else None
        admin_name = admin.username if admin else "system"
        existing = {t.lower() for (t,) in db.query(Term.term).all()}
        added = 0
        for term, category, definition, example in SEED:
            if term.lower() in existing:
                continue
            existing.add(term.lower())
            db.add(Term(term=term, category=category,
                        definition=definition, example=example,
                        created_by_id=admin_id, created_by=admin_name))
            added += 1
        db.commit()
        if added:
            print(f"[seed] добавлено терминов: {added} (из {len(SEED)})")
    finally:
        db.close()


def migrate_dictionary_corrections():
    """Correct known seed mistakes without overwriting user-edited content."""
    db = SessionLocal()
    try:
        phase = db.query(Term).filter(func.lower(Term.term) == "phase gate").first()
        if phase and "�" in (phase.definition or ""):
            phase.definition = "Контрольная точка: переход к следующему этапу разрешается после проверки и утверждения результатов предыдущего."

        wrong_perf = db.query(Term).filter(Term.term == "Perfomance tuning").first()
        correct_perf = db.query(Term).filter(func.lower(Term.term) == "performance tuning").first()
        if wrong_perf and not correct_perf:
            wrong_perf.term = "Performance tuning"

        wrong_docker = db.query(Term).filter(Term.term == "Докер").first()
        correct_docker = db.query(Term).filter(func.lower(Term.term) == "docker").first()
        if wrong_docker and not correct_docker:
            wrong_docker.term = "Docker"
            if wrong_docker.definition == "Упаковка приложения со всеми зависимостями.":
                wrong_docker.definition = "Платформа контейнеризации: приложение и его зависимости упаковываются в образ и запускаются в изолированных контейнерах."
        refactor = db.query(Term).filter(Term.term == "Рефакторинг").first()
        if refactor and refactor.definition == "Переписывание кода без изменения поведения.":
            refactor.definition = "Изменение внутренней структуры кода без изменения внешнего поведения, чтобы улучшить читаемость и сопровождаемость."
        db.commit()
    finally:
        db.close()


def cleanup_expired_records():
    db = SessionLocal()
    try:
        now = datetime.utcnow()
        db.query(SessionToken).filter(
            (SessionToken.expires_at.is_(None)) | (SessionToken.expires_at <= now)
        ).delete(synchronize_session=False)
        cutoff = now - timedelta(days=LOG_RETENTION_DAYS)
        db.query(EditLog).filter(EditLog.created_at < cutoff).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


async def retention_worker():
    """Re-apply the retention policy daily while the server is running."""
    while True:
        await asyncio.sleep(24 * 60 * 60)
        await asyncio.to_thread(cleanup_expired_records)


@asynccontextmanager
async def lifespan(app: FastAPI):
    print("Запуск сервера...")
    Base.metadata.create_all(engine)
    migrate()
    ensure_admin_exists()
    migrate_dictionary_corrections()
    seed_terms_if_empty()
    cleanup_expired_records()

    retention_task = asyncio.create_task(retention_worker())
    try:
        yield
    finally:
        retention_task.cancel()
        with suppress(asyncio.CancelledError):
            await retention_task
        print("Остановка сервера...")


# ---------------- приложение ----------------
app = FastAPI(title="IT Slang Dictionary API", version="4.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-CSRF-Guard"],
)


@app.middleware("http")
async def security_headers_and_csrf(request: Request, call_next):
    if (request.url.path.startswith("/api/")
            and request.method in {"POST", "PUT", "PATCH", "DELETE"}
            and request.headers.get("x-csrf-guard") != "1"):
        response = JSONResponse(status_code=403, content={"detail": "CSRF validation failed"})
    else:
        response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; base-uri 'self'; object-src 'none'; frame-ancestors 'none'; "
        "form-action 'self'; script-src 'self'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'"
    )
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
    return response


# ---------------- auth ----------------
@app.post("/api/auth/register", response_model=UserOut, status_code=201)
def register(payload: RegisterIn, background: BackgroundTasks,
             request: Request, db: Session = Depends(get_db)):
    enforce_rate_limit(request, "register", 5, 3600)
    if not payload.privacy_consent:
        raise HTTPException(400, "Необходимо принять политику обработки персональных данных")
    exists = (db.query(User)
                .filter(func.lower(User.username) == payload.username.lower())
                .first())
    if exists:
        raise HTTPException(409, "Такое имя уже занято")

    user = User(
        username=payload.username.strip(),
        password_hash=hash_password(payload.password),
        email=str(payload.email) if payload.email else None,
        consent_at=datetime.utcnow(),
        consent_version=PRIVACY_POLICY_VERSION,
        role="user",
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    log_action(db, user, "register", "user", user.id, user.username,
               details=json.dumps({"email": bool(user.email)}, ensure_ascii=False),
               request=request)
    db.commit()

    if user.email and smtp_configured():
        subject, text_body, html = render_welcome(user.username)
        background.add_task(send_email, user.email, subject, text_body, html)

    return user


@app.post("/api/auth/login")
def login(payload: LoginIn, request: Request, response: Response,
          db: Session = Depends(get_db)):
    enforce_rate_limit(request, "login", 8, 900)
    user = (db.query(User)
              .filter(func.lower(User.username) == payload.username.lower())
              .first())
    if not user or not verify_password(payload.password, user.password_hash):
        fake = type("U", (), {"id": None, "username": payload.username})()
        log_action(db, fake, "login_failed", "user", None, payload.username,
                   details="неверное имя или пароль", request=request)
        db.commit()
        raise HTTPException(401, "Неверное имя или пароль")
    raw_token = secrets.token_urlsafe(32)
    digest = hash_session_token(raw_token)
    expires_at = datetime.utcnow() + timedelta(hours=SESSION_TTL_HOURS)
    db.add(SessionToken(token=digest, user_id=user.id, expires_at=expires_at))
    log_action(db, user, "login", "user", user.id, user.username,
               session_ref=digest[:8], request=request)
    db.commit()
    response.set_cookie(
        key=SESSION_COOKIE_NAME, value=raw_token,
        max_age=SESSION_TTL_HOURS * 3600, httponly=True,
        secure=COOKIE_SECURE, samesite="lax", path="/",
    )
    return {"user": UserOut.model_validate(user).model_dump()}


@app.post("/api/auth/logout", status_code=204)
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    raw_token = request.cookies.get(SESSION_COOKIE_NAME)
    if raw_token:
        digest = hash_session_token(raw_token)
        session = db.get(SessionToken, digest)
        if session:
            user = session.user
            log_action(db, user, "logout", "user", user.id, user.username,
                       session_ref=digest[:8], request=request)
            db.delete(session)
            db.commit()
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/", httponly=True,
                           secure=COOKIE_SECURE, samesite="lax")
    response.status_code = 204
    return response


@app.get("/api/auth/me", response_model=UserOut)
def me(user: User = Depends(require_user)):
    return user


@app.get("/api/auth/profile", response_model=UserOut)
def get_profile(user: User = Depends(require_user)):
    return user


@app.put("/api/auth/profile", response_model=UserOut)
def update_profile(payload: ProfileIn,
                   request: Request,
                   db: Session = Depends(get_db),
                   user: User = Depends(require_user)):
    changes = {}
    data = payload.model_dump(exclude_unset=True)

    if "email" in data:
        new_email = str(data["email"]) if data["email"] else None
        if user.email != new_email:
            changes["email"] = {"from": user.email, "to": new_email}
            user.email = new_email

    if changes:
        db.commit()
        db.refresh(user)
        log_action(db, user, "update_profile", "user", user.id, user.username,
                   details=json.dumps(changes, ensure_ascii=False),
                   request=request,
                   session_ref=session_ref_for_request(request))
        db.commit()

    return user


# ---------------- users (admin) ----------------
@app.get("/api/users", response_model=list[UserOut])
def list_users(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    return db.query(User).order_by(User.id).all()


@app.put("/api/users/{user_id}/role", response_model=UserOut)
def change_role(user_id: int, payload: RoleIn,
                request: Request,
                db: Session = Depends(get_db),
                admin: User = Depends(require_admin)):
    if payload.role not in ("admin", "user"):
        raise HTTPException(400, "Роль: 'admin' или 'user'")
    u = db.get(User, user_id)
    if not u:
        raise HTTPException(404, "Пользователь не найден")
    if u.id == admin.id and payload.role != "admin":
        raise HTTPException(400, "Нельзя снять с себя админа")
    old = u.role
    u.role = payload.role
    db.commit()
    db.refresh(u)
    log_action(db, admin, "change_role", "user", u.id, u.username,
               details=json.dumps({"from": old, "to": u.role}, ensure_ascii=False),
               request=request,
               session_ref=session_ref_for_request(request))
    db.commit()
    return u


# ---------------- logs ----------------
@app.get("/api/logs")
def list_logs(
    username: Optional[str] = Query(None),
    action: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=300),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    q = db.query(EditLog)

    if user.role != "admin":
        q = q.filter(EditLog.user_id == user.id)
    elif username:
        q = q.filter(EditLog.username == username)

    if action:
        q = q.filter(EditLog.action == action)

    if date_from:
        try:
            dt = datetime.fromisoformat(date_from)
            q = q.filter(EditLog.created_at >= dt)
        except ValueError:
            pass

    if date_to:
        try:
            dt = datetime.fromisoformat(date_to) + timedelta(days=1)
            q = q.filter(EditLog.created_at < dt)
        except ValueError:
            pass

    total = q.count()
    rows = (q.order_by(EditLog.created_at.desc())
              .offset(offset).limit(limit).all())

    items = [{
        "id": r.id,
        "username": r.username,
        "action": r.action,
        "target_type": r.target_type,
        "target_id": r.target_id,
        "target_name": r.target_name,
        "details": r.details,
        "ip_address": r.ip_address,
        "user_agent": r.user_agent,
        "session_ref": r.session_ref,
        "created_at": r.created_at.isoformat(),
    } for r in rows]

    return {"total": total, "limit": limit, "offset": offset, "items": items}


@app.get("/api/logs/actions")
def list_log_actions(db: Session = Depends(get_db),
                     _: User = Depends(require_user)):
    rows = db.query(EditLog.action).distinct().all()
    return sorted({r[0] for r in rows})


@app.get("/api/logs/export")
def export_logs(
    username: Optional[str] = Query(None),
    action: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    q = db.query(EditLog)

    if user.role != "admin":
        q = q.filter(EditLog.user_id == user.id)
    elif username:
        q = q.filter(EditLog.username == username)

    if action:
        q = q.filter(EditLog.action == action)

    if date_from:
        try:
            dt = datetime.fromisoformat(date_from)
            q = q.filter(EditLog.created_at >= dt)
        except ValueError:
            pass

    if date_to:
        try:
            dt = datetime.fromisoformat(date_to) + timedelta(days=1)
            q = q.filter(EditLog.created_at < dt)
        except ValueError:
            pass

    rows = q.order_by(EditLog.created_at.desc()).all()

    buf = io.StringIO()
    buf.write("\ufeff")
    w = csv.writer(buf, delimiter=";", quoting=csv.QUOTE_MINIMAL)
    w.writerow(["id", "дата", "пользователь", "действие",
                "тип объекта", "id объекта", "объект",
                "ip", "браузер", "детали"])
    for r in rows:
        w.writerow([
            r.id,
            r.created_at.strftime("%Y-%m-%d %H:%M:%S"),
            csv_safe(r.username),
            csv_safe(r.action),
            csv_safe(r.target_type),
            r.target_id or "",
            csv_safe(r.target_name),
            csv_safe(r.ip_address),
            csv_safe(r.user_agent),
            csv_safe(r.details),
        ])

    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 f'attachment; filename="logs_{datetime.utcnow():%Y%m%d_%H%M}.csv"'},
    )


# ---------------- terms ----------------
@app.get("/api/terms")
def list_terms(
    q: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    sort: str = Query("term", pattern="^(term|created_at|updated_at)$"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    query = db.query(Term)
    if q:
        like = f"%{q.strip()}%"
        query = query.filter(or_(Term.term.ilike(like),
                                 Term.definition.ilike(like)))
    if category:
        query = query.filter(Term.category == category)
    total = query.count()
    items = (query.order_by(getattr(Term, sort))
                  .offset(offset).limit(limit).all())
    return {
        "total": total, "limit": limit, "offset": offset,
        "items": [TermOut.model_validate(t).model_dump() for t in items],
    }


@app.get("/api/terms/{term_id}", response_model=TermOut)
def get_term(term_id: int, db: Session = Depends(get_db)):
    t = db.get(Term, term_id)
    if not t:
        raise HTTPException(404, "Термин не найден")
    return t


@app.post("/api/terms", response_model=TermOut, status_code=201)
def create_term(payload: TermCreate,
                request: Request,
                db: Session = Depends(get_db),
                admin: User = Depends(require_admin)):
    exists = (db.query(Term)
                .filter(func.lower(Term.term) == payload.term.lower())
                .first())
    if exists:
        raise HTTPException(409, "Такой термин уже есть")
    t = Term(term=payload.term, definition=payload.definition,
             example=payload.example, category=payload.category,
             created_by_id=admin.id, created_by=admin.username)
    db.add(t)
    db.commit()
    db.refresh(t)
    log_action(db, admin, "create", "term", t.id, t.term,
               details=json.dumps({"category": t.category}, ensure_ascii=False),
               request=request,
               session_ref=session_ref_for_request(request))
    db.commit()
    return t


@app.put("/api/terms/{term_id}", response_model=TermOut)
def update_term(term_id: int, payload: TermUpdate,
                request: Request,
                db: Session = Depends(get_db),
                admin: User = Depends(require_admin)):
    t = db.get(Term, term_id)
    if not t:
        raise HTTPException(404, "Термин не найден")
    data = payload.model_dump(exclude_unset=True)
    if "term" in data:
        clash = (db.query(Term)
                   .filter(func.lower(Term.term) == data["term"].lower(),
                           Term.id != term_id).first())
        if clash:
            raise HTTPException(409, "Термин с таким именем уже есть")
    changes = {}
    for k, v in data.items():
        old = getattr(t, k)
        if old != v:
            changes[k] = {"from": old, "to": v}
            setattr(t, k, v)
    if changes:
        db.commit()
        db.refresh(t)
        log_action(db, admin, "update", "term", t.id, t.term,
                   details=json.dumps(changes, ensure_ascii=False),
                   request=request,
                   session_ref=session_ref_for_request(request))
        db.commit()
    return t


@app.delete("/api/terms/{term_id}", status_code=204)
def delete_term(term_id: int,
                request: Request,
                db: Session = Depends(get_db),
                admin: User = Depends(require_admin)):
    t = db.get(Term, term_id)
    if not t:
        raise HTTPException(404, "Термин не найден")
    name, tid = t.term, t.id
    db.delete(t)
    db.commit()
    log_action(db, admin, "delete", "term", tid, name,
               request=request,
               session_ref=session_ref_for_request(request))
    db.commit()


@app.get("/api/categories")
def list_categories(db: Session = Depends(get_db)):
    rows = (db.query(Term.category, func.count(Term.id))
              .group_by(Term.category)
              .order_by(Term.category).all())
    return [{"name": n, "count": c} for n, c in rows]


@app.get("/api/random", response_model=TermOut)
def random_term(db: Session = Depends(get_db)):
    ids = [r[0] for r in db.query(Term.id).all()]
    if not ids:
        raise HTTPException(404, "Словарь пуст")
    return db.get(Term, random.choice(ids))


@app.get("/health")
def health(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {"status": "ok"}


# ---------------- статика ----------------
app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")