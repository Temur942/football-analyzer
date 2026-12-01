#!/usr/bin/env bash
# =============================================================================
# Переезд «только сайт»: новый сервер без бота, туннеля и платежей.
#
# Что делает: ставит nginx + PostgreSQL + Python, клонирует репозиторий,
# восстанавливает базу, собирает страницы, выпускает TLS и включает таймеры.
#
# Запуск (root, Ubuntu 22.04/24.04):
#   DOMAIN=footballinho.ru EMAIL=khidrov@yandex.ru \
#   DB_DUMP=/root/football_prod.dump bash deploy/site-only/setup-site.sh
#
# Бот, WireGuard, ЮKassa и комментарии не устанавливаются намеренно.
# =============================================================================
set -euo pipefail

DOMAIN="${DOMAIN:?укажите DOMAIN, например footballinho.ru}"
EMAIL="${EMAIL:?укажите EMAIL для сертификата}"
DB_DUMP="${DB_DUMP:-}"
APP_DIR=/var/www/football-analyzer
APP_USER=football
CONF_DIR=/etc/football-analyzer
DB_NAME=football
DB_USER=football

log() { printf '\n=== %s ===\n' "$*"; }

[ "$(id -u)" -eq 0 ] || { echo "запускать под root" >&2; exit 1; }

log "1/9 пакеты"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq nginx postgresql postgresql-contrib python3-venv python3-dev \
  build-essential git rsync curl certbot python3-certbot-nginx >/dev/null

log "2/9 пользователь и код"
id -u "$APP_USER" >/dev/null 2>&1 || useradd -m -s /bin/bash "$APP_USER"
mkdir -p /var/www
if [ ! -d "$APP_DIR/.git" ]; then
  sudo -u "$APP_USER" git clone -q https://github.com/Temur942/football-analyzer.git "$APP_DIR"
fi
sudo -u "$APP_USER" git -C "$APP_DIR" pull -q --ff-only || true

log "3/9 база"
DB_PASS=$(openssl rand -hex 16)
sudo -u postgres psql -tc "SELECT 1 FROM pg_roles WHERE rolname='$DB_USER'" | grep -q 1 || \
  sudo -u postgres psql -c "CREATE ROLE $DB_USER LOGIN PASSWORD '$DB_PASS'"
sudo -u postgres psql -tc "SELECT 1 FROM pg_database WHERE datname='$DB_NAME'" | grep -q 1 || \
  sudo -u postgres createdb -O "$DB_USER" "$DB_NAME"
if [ -n "$DB_DUMP" ] && [ -f "$DB_DUMP" ]; then
  sudo -u postgres pg_restore --clean --if-exists -d "$DB_NAME" "$DB_DUMP" || true
  # после restore объекты принадлежат postgres — возвращаем владельцу
  sudo -u postgres psql -d "$DB_NAME" -c "
    DO \$\$ DECLARE r RECORD; BEGIN
      FOR r IN SELECT tablename FROM pg_tables WHERE schemaname='public' LOOP
        EXECUTE format('ALTER TABLE public.%I OWNER TO $DB_USER', r.tablename);
      END LOOP;
      FOR r IN SELECT sequencename FROM pg_sequences WHERE schemaname='public' LOOP
        EXECUTE format('ALTER SEQUENCE public.%I OWNER TO $DB_USER', r.sequencename);
      END LOOP;
    END \$\$;"
fi

log "4/9 окружение"
mkdir -p "$CONF_DIR"
if [ ! -f "$CONF_DIR/prod.env" ]; then
  cat > "$CONF_DIR/prod.env" <<ENV
APP_ENV=prod
DATABASE_URL=postgresql://$DB_USER:$DB_PASS@127.0.0.1:5432/$DB_NAME?sslmode=disable
HTTP_TIMEOUT_SECONDS=20
LOG_LEVEL=INFO
FORECAST_LEAD_HOURS=5
SOCCERDATA_DIR=$APP_DIR/var/soccerdata
PAYMENTS_PAUSED=1
ENV
fi
chown root:"$APP_USER" "$CONF_DIR/prod.env"
chmod 640 "$CONF_DIR/prod.env"

log "5/9 python-окружение"
cd "$APP_DIR"
[ -d .venv ] || sudo -u "$APP_USER" python3 -m venv .venv
sudo -u "$APP_USER" .venv/bin/pip install -q --upgrade pip
sudo -u "$APP_USER" .venv/bin/pip install -q -e .
sudo -u "$APP_USER" env $(grep -v '^#' "$CONF_DIR/prod.env" | xargs) \
  .venv/bin/python -m football_analyzer.cli migrate | tail -1

log "6/9 nginx"
cat > /etc/nginx/sites-available/football-landing <<NGINX
limit_req_zone \$binary_remote_addr zone=site:10m rate=10r/s;

server {
    listen 80;
    listen [::]:80;
    server_name $DOMAIN www.$DOMAIN;
    root $APP_DIR/docs/landing;
    index index.html;
    charset utf-8;
    location / { try_files \$uri \$uri/ =404; }
}
NGINX
ln -sf /etc/nginx/sites-available/football-landing /etc/nginx/sites-enabled/football-landing
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl reload nginx

log "7/9 TLS"
if [ ! -d "/etc/letsencrypt/live/$DOMAIN" ]; then
  certbot --nginx -d "$DOMAIN" -d "www.$DOMAIN" --non-interactive --agree-tos \
    -m "$EMAIL" --redirect >/dev/null || echo "ВНИМАНИЕ: сертификат не выпущен — DNS ещё не указывает на этот сервер"
fi

log "8/9 таймеры"
cp deploy/site-only/football-*.service deploy/site-only/football-*.timer /etc/systemd/system/
cp deploy/football-db-backup.sh /usr/local/bin/football-db-backup.sh
chmod 755 /usr/local/bin/football-db-backup.sh
systemctl daemon-reload
for t in sync matchcenter live accuracy db-backup; do
  systemctl enable --now "football-$t.timer" >/dev/null 2>&1 || true
done

log "9/9 первая сборка страниц"
chown -R "$APP_USER":"$APP_USER" "$APP_DIR/docs"
sudo -u "$APP_USER" env $(grep -v '^#' "$CONF_DIR/prod.env" | xargs) \
  .venv/bin/python scripts/build_match_center.py | tail -1
for s in build_standings build_schedule build_results build_teams build_archive \
         build_betting_center build_partners build_blog build_seo_pages build_guides; do
  sudo -u "$APP_USER" env $(grep -v '^#' "$CONF_DIR/prod.env" | xargs) \
    .venv/bin/python "scripts/$s.py" >/dev/null 2>&1 || true
done
for i in inject_metrika inject_compliance inject_accuracy inject_breadcrumbs inject_requisites; do
  sudo -u "$APP_USER" ".venv/bin/python" "scripts/$i.py" >/dev/null 2>&1 || true
done

echo
echo "ГОТОВО. Проверка:"
echo "  curl -sI http://$DOMAIN/ | head -3"
echo "  systemctl list-timers 'football-*' --no-pager"
echo "  ls $APP_DIR/docs/landing | head"
