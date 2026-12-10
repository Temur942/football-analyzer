# nginx для footballinho.ru

Живая конфигурация с сервера (`/etc/nginx/sites-enabled/football-landing`), чтобы
изменения не жили только на машине. Копировать вручную: `provision.sh` этот файл
не разворачивает (он закрывает ufw и на этом хосте не применяется).

Правило от 11.12.2026: страницы матчей живут ограниченное время, сборщик их удаляет.
Ссылки на старые матчи раньше отдавали 404 (в логах 1 645 адресов, Google обошёл 431),
теперь — 301 на `/match-center/`:

```nginx
location ~ ^/match/[0-9]+/?$ {
    limit_req zone=site burst=40 nodelay;
    try_files $uri $uri/ @match_moved;
}

location @match_moved {
    return 301 /match-center/;
}
```
