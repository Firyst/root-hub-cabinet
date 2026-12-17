# Задачи на Compute

Кабинет на VM100 управляет очередью и проверяет права на [тома](volumes.md).
Podman под rh-worker на VM101 получает по SSH отдельные команды для каждой
попытки. Ему не нужны БД, права root и сетевой доступ из контейнера.
Перед первым запуском настрой [исходящую сеть](egress.md). Для общей очереди запускай только один тип воркера.
Перед включением проверь уже ожидающие задачи с реальными образами.

## Первый запуск

Обнови репозиторий на обеих ВМ. Подключение томов должно уже работать.
На VM100 из репозитория под пользователем деплоя выполни

```bash
./deploy/setup.sh
./deploy/volumes.sh runtime key
```

Скопируй выведенный публичный ключ. На Compute выполни

```bash
sudo loginctl enable-linger rh-worker
sudo ./deploy/volumes.sh runtime compute
```

Вставь именно новый публичный ключ. Вторая команда устанавливает обработчик
и добавляет ключ с ограничением по адресу VM100 и принудительной командой.
Проверка ключа хоста уже настроена для томов. При обновлении обработчика
повтори установку на Compute с тем же публичным ключом.

На VM100 примени миграцию и зарегистрируй образы, уже имеющиеся у rh-worker.

```bash
./deploy/apply.sh
./deploy/manage.sh register_task_image --engine compute --name 'Ubuntu 26.04 · CPU' docker.io/library/ubuntu:26.04
./deploy/manage.sh register_task_image --engine compute --name 'Python 3.12 · CPU' docker.io/library/python:3.12-slim-bookworm
sudo systemctl enable --now root-hub-tasks.service
systemctl status root-hub-tasks.service
```

Дальше apply.sh перезапускает включённый воркер. Диагностика доступна через
`journalctl -u root-hub-tasks.service -n 50`. При недоступности SSH попытка
остаётся закреплена за контейнером. После восстановления связи воркер
сверяет имя и метку UUID и продолжает наблюдение. При потере связи Podman
сам ограничивает время выполнения. Отмена через кабинет требует связи.

## Проверка в кабинете

Выбери Python 3.12 · CPU, 0 GPU, 1 vCPU, 256 МиБ, 1 минуту, один собственный
том и пустое поле порта. Вставь команду

```text
python -c "import json; from pathlib import Path; p=next(Path('/volumes').iterdir()); (p/'hello.txt').open('x').write('Hello from Compute'); print('PROGRESS',json.dumps(dict(done=1,total=1)))"
```

После окончания проверь файл hello.txt в менеджере. Для повторного запуска
выбери новое имя. Чужой общий том монтируется только для чтения.
Система файлов образа доступна для чтения, временные файлы можно писать
в /tmp. Для результатов используй /volumes/UUID, указанный рядом с галочкой.
Сеть отключена. Бюджет очереди ограничен 14 vCPU и 68 ГиБ. Квот по объёму
записи в том из контейнера пока нет. Используй только с доверенными пользователями.

Для регистрации предустановленного образа PyTorch на VM100 выполни

```bash
./deploy/manage.sh register_task_image --engine compute --name 'PyTorch 2.5.1 · ROCm 6.2' localhost/rh-torch:rocm62
```

Регистрация добавляет готовое окружение всем пользователям. Для GPU установи [обработчик запуска](gpu.md). [Проверка PyTorch на GPU](../ops/thermal/README.md)
запускается отдельно на Compute.
