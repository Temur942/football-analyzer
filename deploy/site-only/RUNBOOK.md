# Переезд: только сайт, без бота

Задача: перенести footballinho.ru на новый сервер, оставить сайт и
автообновление, отказаться от Telegram-бота, туннеля, платежей и комментариев.

## Что переносится

| Переносится | Не переносится |
|---|---|
| код (git, публичный) | Telegram-бот (`football-analyzer-prod`) |
| база `football_prod` (26 МБ, дамп 1,5 МБ) | WireGuard-туннель |
| nginx + TLS | ЮKassa и подписка |
| таймеры: sync, страницы, live, точность, бэкап | канал/ВК-постинг |
| | комментарии (Telegram Login) |

## Требования к новому серверу

- Ubuntu 22.04 или 24.04, root по SSH.
- 1 vCPU, **1,5 ГБ RAM минимум** (сборка страниц пиково ~500 МБ), 10 ГБ диска.
- Открыты 22, 80, 443.

## Шаги

### 1. Дамп базы (на старом сервере)

```bash
sudo -u postgres pg_dump -Fc football_prod > /root/football_prod.dump
scp root@СТАРЫЙ_IP:/root/football_prod.dump ./
scp ./football_prod.dump root@НОВЫЙ_IP:/root/
```

### 2. DNS

A-запись `footballinho.ru` и `www` → IP нового сервера.
Проверка: `dig +short footballinho.ru`.

### 3. Развёртывание (на новом сервере)

```bash
apt-get update && apt-get install -y git
git clone https://github.com/Temur942/football-analyzer.git /opt/fa-setup
cd /opt/fa-setup
DOMAIN=footballinho.ru EMAIL=khidrov@yandex.ru \
DB_DUMP=/root/football_prod.dump \
bash deploy/site-only/setup-site.sh
```

Скрипт ставит nginx/PostgreSQL/Python, создаёт пользователя `football`,
восстанавливает базу с правильным владельцем, собирает venv, выпускает TLS,
включает таймеры и делает первую сборку страниц.

### 4. Проверка

```bash
curl -sI https://footballinho.ru/ | head -5
curl -s https://footballinho.ru/sitemap.xml | grep -c '<loc>'
systemctl list-timers 'football-*' --no-pager
sudo -u postgres psql -d football -tAc "select count(*) from matches"
```

Ожидаемо: 200, ~810 адресов в sitemap, 5 таймеров, ~23 500 матчей.

### 5. Что отключить на сайте

Сайт ссылается на бота в 18 местах, цены — на 11 страницах. После переезда
эти ссылки ведут в нерабочий бот. Варианты:

- **A (рекомендую):** убрать подписку и цены, кнопки бота заменить на «Матч-центр»;
- **B:** оставить страницы как есть до появления нового канала.

Скрипт замены (вариант A) — `scripts/inject_no_bot.py`, запускается один раз.

### 6. Выключение старого сервера

Через 2–3 дня после проверки: остановить сервисы, снять оплату.
Старый сервер полезен как резервная копия кода и данных — дампы уже есть
в `/var/backups/football`.

## Откат

DNS обратно на старый IP; старый сервер к этому моменту ещё оплачен.
