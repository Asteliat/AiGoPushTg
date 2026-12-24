# captcha-solver

Локальный сервис распознавания капч для AiGoPushTg. Отвечает на один вопрос: «что
аккаунту отправить в ответ на это сообщение?». Работает полностью офлайн, без
ключей, аккаунтов и платных сервисов.

## Что решает

| Тип | Как |
| --- | --- |
| Арифметика в тексте (`7 + 5`, `9 разделить на 3`, `сумма чисел 3 и 5`) | парсер с целочисленной арифметикой |
| «Напишите слово X», «введите код X», «отправьте «X»» | извлечение токена из инструкции |
| Картинка с кодом | OCR-модель ddddocr (ONNX, локально) |
| Картинка с арифметикой | OCR + арифметика |
| Кнопки-варианты | ответ сопоставляется с подписями кнопок |

Не решает: reCAPTCHA/hCaptcha в Mini App (это браузерный уровень), «выберите
правильную картинку» (нужен vision-анализ), капчи с личными данными (их нельзя
решать в принципе). В таких случаях сервис возвращает `solved: false`, и воркер
сообщает оператору.

## API

```
GET  /health      -> {"status":"ok","ocr":true,"model":"..."}
POST /v1/solve    -> {"solved":bool,"answer":str|null,"solver":str|null,
                      "confidence":float,"reason":str,"raw":str|null}
```

Запрос:

```json
{"kind": "text",  "prompt": "Сколько будет 7 + 5?", "options": ["7", "12"]}
{"kind": "image", "image_base64": "...", "options": []}
```

Если переданы `options`, ответ обязан совпасть с одной из подписей кнопок, иначе
`solved: false` — воркер не нажимает наугад.

## Модель

Файл `models/common_old.onnx` (13,6 МБ) не коммитится. Скачать:

```
python scripts/fetch_ocr_model.py captcha-solver/models
```

Модель лежит в колесе `ddddocr` 1.6.1 на PyPI (MIT). Без неё сервис поднимается и
решает текстовые капчи, а на картинки отвечает `solved: false`.

## Сборка и запуск

```
cargo build --release            # ONNX Runtime скачивается на сборке
CAPTCHA_MODEL_PATH=models/common_old.onnx PORT=8081 ./target/release/captcha-solver
```

Фичи:

* `ort-download` (по умолчанию) — ONNX Runtime подтягивается при сборке;
* `ort-dynamic` — библиотека грузится в рантайме из `ORT_DYLIB_PATH` (MinGW,
  сборки без сети): `cargo build --no-default-features --features ort-dynamic`.

## Тесты

```
cargo test                       # текстовые солверы и API
```

Тест распознавания картинок пропускается, если файла модели нет.

## Переменные окружения

| Переменная | По умолчанию | Что делает |
| --- | --- | --- |
| `PORT` | `8081` | Порт HTTP |
| `CAPTCHA_MODEL_PATH` | `models/common_old.onnx` | Путь к ONNX-модели |
| `RUST_LOG` | `info` | Уровень логов |
| `ORT_DYLIB_PATH` | — | Путь к `onnxruntime.dll/.so` для фичи `ort-dynamic` |

Сторонние компоненты перечислены в `NOTICE.md`.
