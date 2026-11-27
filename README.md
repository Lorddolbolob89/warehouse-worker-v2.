# Warehouse Worker 2.0 — тестовый контур

Telegram-бот для ручного учёта складских работ. Тестовый контур использует отдельный бот и отдельную таблицу Google Sheets. Сценарии покрываются тестами с моками Telegram и Google API.

## Локально на Windows

Выполните `.\setup_staging.bat`, заполните `.env.staging` тестовыми значениями по шаблону, затем запустите `.\start_staging.bat`. Для автотестов используйте `.\run_tests.bat`.

## Render

- Runtime — Python. Сборка — `pip install -r requirements.txt`. Запуск — `python telegram_bot_final.py --staging-webhook`.
- При `ENABLE_STAGING_BOT=0` доступен `/ping`, готовность `/ready` возвращает 503.
- Чтобы включить бота, добавьте через Environment только тестовые значения `BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET`, `GOOGLE_SPREADSHEET_ID`, `ALLOWED_TELEGRAM_IDS` и при необходимости `ADMIN_IDS`. Загрузите выделенный ключ Google как Secret File и укажите его абсолютный путь в `GOOGLE_APPLICATION_CREDENTIALS`. `LEGACY_EMPLOYEES_JSON` содержит синтетические имена. Название тестового листа по умолчанию — `Лист1`.
- Остановите локальный polling и установите `ENABLE_STAGING_BOT=1` и `REGISTER_WEBHOOK=1`. После сохранения переменных запустите тестовый деплой. Приложение сначала сверяет таблицу и подтверждает идентичность тестового бота через `getMe`. Публичный адрес берётся из `RENDER_EXTERNAL_URL`.
- Успешный `/ready` означает, что приложение поднято. Проверьте `/start`, сохранение синтетической записи и `/myreport` с разрешённого тестового ID.
