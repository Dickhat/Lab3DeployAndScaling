# Развёртывание сервера

## Запуск

Нужны Docker с Compose v2 и Python ≥ 3.9. Команды выполняются из корня проекта. На Windows Docker Desktop должен работать в режиме Linux-контейнеров. В Linux используйте `python3`, если `python` отсутствует.

1. Создайте `deploy/.env` из `deploy/.env.example`. Сгенерируйте ключ JWT командой `python -c 'import secrets; print(secrets.token_hex(32))'` и вставьте его в `TASKS_JWT_SECRET`. Сохраните один ключ для обеих версий.
2. Установите зависимость для выпуска учебного TLS-сертификата и укажите LAN-адрес ПК. На этом стенде используется `192.168.0.196`. Если сертификат для нужного адреса уже есть, переходите к запуску.

   ```sh
   python -m pip install cryptography
   python deploy/new-dev-cert.py --ip 192.168.0.196
   ```

3. Соберите активную пару и запустите nginx.

   ```sh
   python deploy/lab3.py start --build
   docker compose --env-file deploy/.env -f deploy/docker-compose.yml ps
   curl --cacert deploy/certs/fullchain.pem https://127.0.0.1:8443/healthz
   ```

`/healthz` проверяет доступность SQLite и возвращает `status`, `instance` и `release`. Повторные запросы показывают `blue-1` и `blue-2`. Веб-интерфейс и документация REST работают через этот же nginx на `/` и `/docs`.

При `TASKS_DEMO_USERS=1` учебная учётная запись `student` имеет пароль `student123`. Используйте её в закрытой учебной сети. Оба экземпляра работают с одним локальным Docker-томом SQLite. При остановке контейнеров том сохраняется. Защита рассчитана на отказ одного процесса приложения на этом хосте.

## Автозапуск через systemd

Разместите рабочую папку по пути `/opt/aurora-lab3` или создайте на неё ссылку. После первой сборки установите юнит.

```sh
sudo install -m 0644 deploy/systemd/aurora-tasks-compose.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now aurora-tasks-compose.service
systemctl is-enabled aurora-tasks-compose.service
systemctl is-active aurora-tasks-compose.service
```

В Ubuntu WSL юнит запускается при старте дистрибутива и ждёт готовности Docker Desktop с интеграцией WSL. На обычном Linux он запускает Compose после локального Docker. Активный цвет сохраняется в файле nginx и восстанавливается после запуска юнита.

## Blue-green, отказ и откат

```sh
python deploy/lab3.py switch green --release 1.1.0
python deploy/lab3.py failover green
python deploy/lab3.py switch blue --reuse-image
python deploy/lab3.py switch green --reuse-image
```

- Переключение собирает образ `1.1.0`, запускает оба green-контейнера, ждёт их готовности и выполняет плавную перезагрузку конфигурации nginx. Команда проверяет, что nginx отдаёт новую версию с обоих экземпляров, затем останавливает прежнюю пару. Во время переключения одновременно работают обе пары.
- Проверка отказа останавливает `green-1`, требует шесть успешных ответов от `green-2` и восстанавливает остановленный контейнер. Для проверки с телефона параллельно обновите список задач в приложении.
- Откат использует ранее собранный образ. База SQLite, URL балансировщика и JWT остаются общими. Для проверки отсутствия простоя непрерывно опрашивайте `/healthz` в отдельном терминале и сверяйте коды ответа и поле `release`.
- HTTPS продолжает обслуживаться во время переключения. WebSocket старого рабочего процесса nginx закрывается после периода ожидания, и приложение устанавливает новое соединение, затем догружает актуальные задачи по REST.

Если нужен PowerShell, используйте `deploy/blue-green.ps1 -Candidate green -Release 1.1.0` и `deploy/failover-check.ps1 -ActiveBackend green`.

## Результат проверки на ПК

- Юнит `aurora-tasks-compose.service` в Ubuntu WSL включён и активен. После проверки обслуживает green `1.1.0`.
- При развёртывании `1.1.0`, откате на `1.0.0` и повторном переключении зарегистрировано 740 успешных HTTPS-ответов без ошибок. Список задач и JWT сохранились между переключениями.
- После остановки `green-1` шесть последовательных запросов успешно обслужил `green-2`. Остановленный экземпляр вернулся в ротацию.
- Два WebSocket-клиента получили событие изменения, а после переключения и переподключения получено событие с версией `1.1.0`. Серверные тесты `pytest` — 8 из 8.
