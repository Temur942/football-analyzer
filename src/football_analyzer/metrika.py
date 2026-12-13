"""Яндекс.Метрика: счётчик и разметка ссылок на бота."""

# Внутри — JavaScript встраиваемого счётчика, его строки длинные намеренно.
# ruff: noqa: E501

from __future__ import annotations

METRIKA_ID = "114174484"

# Ссылка на бота с меткой источника: бот запишет source=site.
BOT_LINK = "https://max.ru/id021904477296_3_bot?start=ch_site"

SNIPPET = """<!-- Yandex.Metrika counter: загружается только после согласия на cookie -->
<script type="text/javascript">
    window.__faMetricaId = "%(id)s";
    window.__faLoadMetrica = function () {
        if (window.__faMetricaStarted) { return; }
        window.__faMetricaStarted = true;
        (function(m,e,t,r,i,k,a){
            m[i]=m[i]||function(){(m[i].a=m[i].a||[]).push(arguments)};
            m[i].l=1*new Date();
            for (var j = 0; j < document.scripts.length; j++) {if (document.scripts[j].src === r) { return; }}
            k=e.createElement(t),a=e.getElementsByTagName(t)[0],k.async=1,k.src=r,a.parentNode.insertBefore(k,a)
        })(window, document,'script','https://mc.yandex.ru/metrika/tag.js?id=%(id)s', 'ym');

        ym(%(id)s, 'init', {ssr:true, webvisor:true, clickmap:true, ecommerce:"dataLayer", referrer: document.referrer, url: location.href, accurateTrackBounce:true, trackLinks:true});

        document.addEventListener('click', function (event) {
            var link = event.target.closest && event.target.closest('a[href*="max.ru/id021904477296_3_bot"]');
            if (link && window.ym) {
                window.ym(%(id)s, 'reachGoal', 'to_bot');
            }
        });
    };
</script>
<!-- /Yandex.Metrika counter -->
""" % {"id": METRIKA_ID}
