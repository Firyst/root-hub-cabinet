# root-hub-cabinet

Локальная основа кабинета и лендинг на Python 3.12 и Django 5.2 LTS. Шаблоны, стили, шрифты и JavaScript обслуживает Django. Сборка фронтенда не нужна.

## Локальный запуск

Из корня репозитория установите зависимости в виртуальное окружение.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Для работы с PostgreSQL создайте локальную базу и роль с правом записи в неё. Например, в `psql` под администратором PostgreSQL выполните:

```sql
CREATE ROLE root_hub_cabinet LOGIN;
\password root_hub_cabinet
CREATE DATABASE root_hub_cabinet OWNER root_hub_cabinet;
```

Для подключения укажите `PGDATABASE`, `PGUSER`, `PGPASSWORD`, `PGHOST` и `PGPORT` по необходимости. По умолчанию имя базы и пользователя — `root_hub_cabinet`, адрес — `127.0.0.1:5432`. Для быстрого просмотра без PostgreSQL выполните `export DJANGO_USE_SQLITE=1` в текущей оболочке.

```bash
python manage.py migrate
python manage.py runserver
```

Лендинг доступен на [127.0.0.1:8000](http://127.0.0.1:8000/). Для входа в [админку Django](http://127.0.0.1:8000/admin/) создайте локального администратора командой `python manage.py createsuperuser`.

## Вход в кабинет

Создайте обычного пользователя в админке Django. Затем откройте [кабинет](http://127.0.0.1:8000/cabinet/) и войдите под этим аккаунтом. Публичной регистрации пока нет.

Кабинет использует собственную модель пользователя на базе Django. Для неё нужна свежая база. При запуске с SQLite проект использует `cabinet.sqlite3`, а файл `db.sqlite3` от версии лендинга остаётся на диске. Если вы уже применяли миграции предыдущей версии к PostgreSQL, укажите новую базу через `PGDATABASE` перед запуском миграций. Старые аккаунты, если они были созданы, хранятся в прежней базе.

Калькулятор использует тарифы и скидки текущего сайта. Приём заявок в локальной версии отключён.
