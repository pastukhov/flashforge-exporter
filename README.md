# FlashForge Exporter

Экспортер для Guider II и совместимых принтеров FlashForge с текстовым протоколом TCP 8899.
Проверен на Guider II. Модели только с HTTP API не поддерживаются.

## Образ и запуск

Compose использует образ `ghcr.io/pastukhov/flashforge-exporter:latest`.
После первой публикации при наличии доступа к пакету выполните на Linux

```sh
docker compose pull
docker compose up -d --no-build --wait
curl -fsS http://localhost:9877/metrics
```

PR в main требует зелёных тестов Python 3.12 и 3.13, запуска Docker Compose, CodeQL для Python и Actions
и завершённого ревью Codex без нерешённых замечаний для текущего коммита.
Публикация идёт только после успешных проверок первого запуска CI на push в main.
GitHub Actions публикует тег `sha-<полный SHA коммита>`, подписывает образ по digest через Cosign,
проверяет подпись и обновляет `latest` для актуального main. Digest указан в сводке запуска.

Для проверки подставьте digest из сводки вместо `sha256:…`

```sh
cosign verify --certificate-identity https://github.com/pastukhov/flashforge-exporter/.github/workflows/ci.yml@refs/heads/main \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  ghcr.io/pastukhov/flashforge-exporter@sha256:…
```

## Локальная проверка на Linux

Из каталога проекта выполните

```sh
export COMPOSE_FILE=compose.yaml:compose.local.yaml
docker compose build
docker compose up --no-build --wait
curl -fsS http://localhost:9877/metrics
docker compose down -v
unset COMPOSE_FILE
```

Compose запускает два непривилегированных контейнера из одного образа. Доступ к Docker socket им не нужен.

* `discovery` использует сеть хоста для [UDP-поиска FlashForge](https://github.com/Parallel-7/flashforge-api-docs/wiki/Discovery-Protocol).
  Каждую минуту отправляет запросы multicast на 225.0.0.9 (19000 и 8899) и broadcast на 255.255.255.255 (48899).
  За две секунды собирает уникальные IPv4 отправителей с объявленным портом 8899 и атомарно заменяет список в общем томе.
  Обнаружение ограничено доступным сегментом LAN. Изоляция Wi-Fi, VLAN и фильтрация multicast могут помешать поиску.
* `flashforge-exporter` читает том в режиме read-only. Каждый принтер опрашивается независимо с паузой 10 с и таймаутом 5 с.
  Используются только M119, M105 и M27 без захвата управления. HTTP-запрос читает снимки из памяти.
  Имена файлов в метрики не попадают.

Для запуска одним контейнером образ без аргументов выполняет обе функции с `--network host`.
В таком режиме Docker не публикует отдельный порт, что может помешать обнаружению скрейпером.

## Docker SD

Порт 9877 опубликован на всех интерфейсах без авторизации. Ограничьте доступ доверенной сетью мониторинга.
Образ содержит `prometheus.io/scrape=true`, `prometheus.io/port=9877`, `prometheus.io/path=/metrics` и
`prometheus.io/scheme=http`. Для discovery в Compose задано `prometheus.io/scrape=false`.
Prometheus или vmagent должен читать Docker SD этого хоста и учитывать эти метки.
При выборе опубликованного порта оставляйте только IPv4, чтобы исключить дублирование с IPv6.

## Метрики

У всех метрик префикс `flashforge_`. Первые две относятся ко всему экспортеру, остальные содержат метку `printer` с адресом IPv4.

| Имя | Значение |
|---|---|
| printers | Число известных принтеров |
| last_discovery_timestamp_seconds | Время последнего завершённого поиска, даже если список пуст |
| up | 1 при успешном последнем опросе, иначе 0 |
| last_success_timestamp_seconds | Время последнего успешного опроса или 0 |
| temperature_celsius, target_temperature_celsius | Фактическая и заданная температура, heater=B для стола, T0, T1 для сопел |
| state_info | 1 с меткой state из MachineStatus |
| print_progress_ratio | Доля от 0 до 1, отсутствует при нулевом размере задания |
| led_on | 1 при включённой подсветке, если принтер сообщает её состояние |

При ошибке остаются только up и время последнего успеха для этого принтера.
После 15 минут без обнаружения и успешных опросов устройство исключается при следующей очистке.
GET /healthz возвращает 503, если поиск ещё не завершался или не обновлялся более трёх минут.

## Тесты без принтера

```sh
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest -v
```

## Автоматическое обновление сервера

В каталоге `deploy/` лежат статические файлы сервера. Root управляет Compose,
обоими юнитами systemd и правилом sudoers. Каталог `/opt/flashforge-exporter`
принадлежит root. Только файл `.env` в нём принадлежит `flashforge-runner`
и имеет права 0600. Он хранит `IMAGE_SHA256` без префикса, по 64 шестнадцатеричных
символа. Оба контейнера используют один digest из фиксированного репозитория.

Для окружения GitHub `production` разрешена только ветка main. Выделенный
runner с меткой `flashforge-deploy` работает без стандартных меток, без
доступа к Docker и без checkout. Для запуска workflow из внешних форков
требуется подтверждение. После проверки подписи на GitHub-hosted runner
задание поставки сверяет текущий main, записывает digest и запрашивает
перезапуск только `flashforge-exporter.service`. Systemd ждёт готовности
обоих контейнеров. Изменения статических файлов требуют отдельной установки
администратором. Для отката изменений приложения используется новый PR.

## Grafana

Импортируйте [дашборд FlashForge](grafana/flashforge.json) и выберите источник
Prometheus или VictoriaMetrics и IP принтера. Запросы используют job
`flashforge-exporter`. Дашборд обновляется каждые 15 секунд и показывает
последние три часа. Пунктир на графиках температуры обозначает заданное
значение. Прочерк означает отсутствие данных, например прогресса без задания.

«Печать идёт» отсчитывает время с появления или сброса прогресса за
последние 72 часа при интервале сбора 15 секунд. Начало наблюдения
может быть позже фактического старта, например после разрыва связи.
«Осталось ≈» экстраполирует скорость изменения прогресса M27 за последние
три минуты. Требуются четыре точки без сброса и изменение за последнюю
минуту. При смене скорости печати прогноз может заметно меняться.
