# Джарвіс — голосовий асистент для Windows

Слухає мікрофон, розуміє українську/російську/англійську, відповідає голосом
і виконує дії на комп'ютері.

```
мікрофон → VAD → Hex (STT, офлайн) → Gemini (мозок + інструменти) → Edge TTS → динаміки
```

- **Розпізнавання** — локальне, через ваш Hex CLI (`hex transcribe`), нічого не йде в хмару.
- **Мозок** — Gemini (розуміє команди, сам викликає потрібний інструмент).
- **Голос** — Edge TTS: `uk-UA-OstapNeural`, `ru-RU-DmitryNeural`, `en-GB-RyanNeural`.

## Встановлення

Уже зроблено в цій папці, але якщо розгортаєте заново:

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env   # і вставте свій ключ Gemini
```

Що потрібно:

1. **Python 3.11+** (у вас 3.13).
2. **Hex** зі встановленою моделлю (`parakeet_v3` або `whisper_large_v3_turbo`).
3. **Ключ Gemini** — https://aistudio.google.com/apikey

## Запуск

```powershell
run.bat
```

або

```powershell
.venv\Scripts\python.exe jarvis.py
```

Корисні режими:

```powershell
.venv\Scripts\python.exe jarvis.py --devices            # список мікрофонів
.venv\Scripts\python.exe jarvis.py --text "котра година?"   # одна команда без мікрофона
.venv\Scripts\python.exe jarvis.py --stt-test test_uk.mp3   # перевірити розпізнавання
.venv\Scripts\python.exe jarvis.py --no-tts             # без озвучення
```

Скажіть щось на кшталт:

- «Яка сьогодні дата?»
- «Відкрий калькулятор» / «Відкрий YouTube»
- «Зроби гучніше на п'ять» / «Вимкни звук»
- «Постав на паузу» / «Наступний трек»
- «Що в мене на екрані?» / «Прочитай, що тут написано»
- «Запиши нотатку: купити молоко»
- «Відкрий термінал і покажи список файлів» (спитає підтвердження)
- «Заблокуй екран»

## Інструменти

| Інструмент | Що робить |
|---|---|
| `open_app` | відкрити програму/сайт/папку за назвою (з пошуком ярликів) |
| `open_url`, `search_web` | відкрити посилання, знайти в Google |
| `volume`, `media` | гучність, mute, play/pause/next/prev |
| `type_text` | надрукувати текст у активному вікні |
| `screenshot`, `look_at_screen` | скріншот; питання про екран через Gemini Vision |
| `close_app` | закрити програму (з підтвердженням) |
| `run_command` | PowerShell-команда (з підтвердженням) |
| `lock_screen`, `sleep_pc`, `shutdown_pc` | блокування/сон/вимкнення (з підтвердженням) |
| `get_time`, `get_date` | година/дата |
| `write_note` | нотатка у `notes/notes-РРРР-ММ-ДД.md` |

## Налаштування (`.env`)

| Змінна | За замовчуванням | Опис |
|---|---|---|
| `GEMINI_API_KEY` | — | ключ Gemini (обов'язково) |
| `GEMINI_MODEL` | `gemini-3.5-flash` | модель-мозок |
| `STT_MODEL` | `parakeet_v3` | модель Hex для розпізнавання |
| `STT_LANGUAGE` | `auto` | `auto`, `uk`, `ru`, `en` |
| `MIC_DEVICE` | порожньо | частина назви мікрофона (напр. `fifine`) |
| `SENSITIVITY` | `1.0` | чутливість VAD (2.0 — чутливіше) |
| `TTS_VOICE_UK/RU/EN` | Ostap/Dmitry/Ryan | голоси Edge TTS |

## Як працює VAD

При старті 1 секунда калібрування тиші. Далі: 200 мс голосу → початок фрази,
1.1 с тиші → кінець фрази (максимум 30 с). Якщо асистент не чує вас —
підніміть `SENSITIVITY` або вкажіть `MIC_DEVICE`.

## Що можна додати далі

- **Wake word** («Джарвісе»): `openWakeWord` + `pvporcupine`, щоб не тримало мікрофон постійно.
- **Перебивання**: зупиняти озвучення, коли ви починаєте говорити.
- **Локальний мозок**: Ollama або `opencode run` замість Gemini.
- **Пам'ять**: SQLite з фактами про вас + підмішування в system prompt.
- **Барge-in** і черга фраз: зараз обробка послідовна.

## Безпека

- `run_command`, `close_app`, `sleep_pc`, `shutdown_pc` питають підтвердження в консолі.
- Ключ Gemini лежить у `.env` — не комітьте його (`.gitignore` уже налаштований).
- Мікрофон працює постійно, поки запущений скрипт.
