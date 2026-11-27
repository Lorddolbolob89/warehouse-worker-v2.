# Warehouse Worker 2.0 — тестовый контур

Telegram-бот для ручного учёта складских работ. Тестовый контур использует отдельный бот и отдельную таблицу Google Sheets. Сценарии покрываются тестами с моками Telegram и Google API.

На шаге длительности доступны кнопки `15 мин`, `30 мин`, `1 ч` и `2 ч`. Ручной ввод принимает число минут (`90`), часы и минуты (`1:30`, `1;30`, `1 ч 30 мин`) и прежний формат `ЧЧ:ММ:СС`. Если ввод отклонён, отправьте исправление новым сообщением. Запись в таблице сохраняется в формате `ЧЧ:ММ:СС`.

В тестовом webhook-режиме Render кнопка **Часы и минуты** открывает две прокручиваемые колонки. Выберите длительность и нажмите **Сохранить**. Дата регистрации заполняется автоматически.

Для первого запуска этапа 3 укажите хотя бы один тестовый ID в `ADMIN_IDS`. Эти ID должны входить в `ALLOWED_TELEGRAM_IDS`. Сотрудник подаёт заявку через `/start`. Администратор сверяет Telegram ID и подтверждает её в `/admin → Заявки`. Журнал работ сохраняет формат A:E.

## Локально на Windows

Выполните `.\setup_staging.bat`, заполните `.env.staging` тестовыми значениями по шаблону, затем запустите `.\start_staging.bat`. Для автотестов используйте `.\run_tests.bat`.

## Render

- Runtime — Python. Сборка — `pip install -r requirements.txt`. Запуск — `python telegram_bot_final.py --staging-webhook`.
- При `ENABLE_STAGING_BOT=0` доступен `/ping`, готовность `/ready` возвращает 503.
- Чтобы включить бота, добавьте через Environment только тестовые значения `BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET`, `GOOGLE_SPREADSHEET_ID`, `ALLOWED_TELEGRAM_IDS` и при необходимости `ADMIN_IDS`. Загрузите выделенный ключ Google как Secret File и укажите его абсолютный путь в `GOOGLE_APPLICATION_CREDENTIALS`. `LEGACY_EMPLOYEES_JSON` содержит синтетические имена. Название тестового листа по умолчанию — `Лист1`.
- Остановите локальный polling и установите `ENABLE_STAGING_BOT=1` и `REGISTER_WEBHOOK=1`. После сохранения переменных запустите тестовый деплой. Приложение сначала сверяет таблицу и подтверждает идентичность тестового бота через `getMe`. Публичный адрес берётся из `RENDER_EXTERNAL_URL`.
- Успешный `/ready` означает, что приложение поднято. Проверьте `/start`, сохранение синтетической записи и `/myreport` с разрешённого тестового ID.

### Google OAuth для тестов

Если создание ключей сервисного аккаунта запрещено, создайте OAuth-клиент **Desktop app** в Google Auth Platform. Дайте отдельному тестовому аккаунту право редактора на тестовую таблицу. Из папки проекта выполните:

```powershell
.\setup_staging.bat
.\.venv-staging\Scripts\python.exe authorize_staging_google.py "C:\путь\к\client_secret.json"
```

После согласия в браузере появится секретный файл `staging-oauth-token.json`. Для Render внесите его через **Environment → Secret Files** и задайте `GOOGLE_OAUTH_TOKEN_FILE=/etc/secrets/staging-oauth-token.json`. Для polling укажите путь к нему в локальной `.env.staging`. OAuth используется только в тестовых режимах. Если приложение External находится в Testing, Google обычно выдаёт refresh token на семь дней. [Документация Google](https://developers.google.com/identity/protocols/oauth2#expiration)
