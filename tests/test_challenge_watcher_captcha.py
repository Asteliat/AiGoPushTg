"""Watcher behaviour for captchas that need an answer instead of a button press."""

from types import SimpleNamespace

import pytest

from app.services.captcha_client import CaptchaSolverError, SolverAnswer
from app.services.challenge_monitor import ChallengeMode
from app.workers import challenge_watcher as watcher_module
from app.workers.challenge_watcher import AccountIdentity, ChallengeWatcher

IDENTITY = AccountIdentity(
    account_id=7,
    name="Rita",
    user_id=4242,
    username="rita",
    names=("Rita Petrova", "Rita", "Petrova"),
)

BOT_PROMPT = "Перейдите в бота @JoinCaptchaBot и нажмите Start."
BOT_URL = "https://t.me/JoinCaptchaBot?start=abc123"


class FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True


class FakeButton:
    def __init__(self, text: str, url: str | None = None) -> None:
        self.text = text
        self.url = url


class FakeMessage:
    def __init__(
        self,
        text: str,
        buttons: list[list[str | tuple[str, str]]] | None = None,
        *,
        message_id: int = 11,
        photo: object | None = None,
    ) -> None:
        self.message = text
        self.buttons = [
            [FakeButton(*label) if isinstance(label, tuple) else FakeButton(label) for label in row]
            for row in (buttons or [])
        ]
        self.id = message_id
        self.out = False
        self.reply_to = None
        self.mentioned = False
        self.photo = photo
        self.document = None
        self.clicks: list[tuple[int, int]] = []
        self.downloads = 0

    async def click(self, row: int, column: int):
        self.clicks.append((row, column))
        return None

    async def download_media(self, file=None):
        self.downloads += 1
        return b"png-bytes"


class FakeBotClient:
    """Telethon surface used while a verification bot is open."""

    def __init__(self, replies=()) -> None:
        self.replies = list(replies)
        self.sent: list[tuple[object, str]] = []
        self._next_id = 100

    async def get_entity(self, username: str):
        return SimpleNamespace(bot=True, username=username, id=555)

    async def send_message(self, entity, text: str):
        self._next_id += 10
        self.sent.append((entity, text))
        return SimpleNamespace(id=self._next_id)

    async def get_messages(self, entity, *, min_id: int = 0, limit: int = 1):
        for reply in self.replies:
            if reply.id > min_id:
                return [reply]
        return []


class FakeEvent:
    def __init__(self, message: FakeMessage, *, replied=None, client=None) -> None:
        self.is_group = True
        self.chat_id = -100123
        self.message = message
        self.client = client or FakeBotClient()
        self._sender = SimpleNamespace(bot=True, username="LolsBot", id=1)
        self._replied = replied
        if replied is not None:
            message.reply_to = message.reply_to or object()
        self.replies: list[str] = []

    async def get_sender(self):
        return self._sender

    async def get_chat(self):
        return SimpleNamespace(title="Тестовая группа")

    async def get_reply_message(self):
        return self._replied

    async def reply(self, text: str, **_kwargs):
        self.replies.append(text)
        return SimpleNamespace(id=500 + len(self.replies))


class FakeSolver:
    def __init__(self) -> None:
        self.text: SolverAnswer | None = None
        self.image: SolverAnswer | None = None
        self.error: Exception | None = None
        self.calls: list[tuple[str, object, tuple[str, ...]]] = []

    async def solve_text(self, prompt: str, options=()):
        self.calls.append(("text", prompt, tuple(options)))
        if self.error is not None:
            raise self.error
        return self.text

    async def solve_image(self, image: bytes, options=()):
        self.calls.append(("image", bytes(image), tuple(options)))
        if self.error is not None:
            raise self.error
        return self.image


def _settings(url: str = "http://solver:8081"):
    return SimpleNamespace(
        captcha_solver_url=url,
        captcha_solver_timeout=1.0,
        captcha_min_confidence=0.5,
    )


@pytest.fixture
def logs() -> list[tuple[str, str]]:
    return []


@pytest.fixture
def solver() -> FakeSolver:
    return FakeSolver()


@pytest.fixture
def watcher(logs, solver, monkeypatch):
    async def send_log(text: str, category: str = "main") -> bool:
        logs.append((category, text))
        return True

    monkeypatch.setattr(watcher_module, "CaptchaSolverClient", lambda **_kwargs: solver)
    return ChallengeWatcher(redis=FakeRedis(), send_log=send_log)


@pytest.fixture(autouse=True)
def modes(monkeypatch):
    async def challenge_mode() -> ChallengeMode:
        return ChallengeMode.AUTO

    async def captcha_mode() -> ChallengeMode:
        return ChallengeMode.AUTO

    monkeypatch.setattr(watcher_module, "read_challenge_mode", challenge_mode)
    monkeypatch.setattr(watcher_module, "read_captcha_mode", captcha_mode)
    monkeypatch.setattr(watcher_module, "get_settings", _settings)


def _own_event(message: FakeMessage, **kwargs) -> FakeEvent:
    return FakeEvent(message, replied=SimpleNamespace(sender_id=IDENTITY.user_id), **kwargs)


async def test_typed_answer_is_sent_in_the_group(watcher, solver, logs) -> None:
    solver.text = SolverAnswer(answer="12", solver="arithmetic", confidence=0.95)
    message = FakeMessage("Rita, подтвердите, что вы не бот: напишите, сколько будет 7 + 5")
    event = _own_event(message)

    await watcher.handle(event, IDENTITY)

    assert event.replies == ["12"]
    assert message.clicks == []
    assert solver.calls == [("text", message.message, ())]
    assert len(logs) == 1
    assert logs[0][0] == "main"
    assert "ответ «12»" in logs[0][1]


async def test_image_captcha_is_recognised(watcher, solver, logs) -> None:
    solver.image = SolverAnswer(answer="4f9a", solver="ocr", confidence=0.98)
    message = FakeMessage(
        "Rita, подтвердите, что вы не бот: введите код с картинки", photo=object()
    )
    event = _own_event(message)

    await watcher.handle(event, IDENTITY)

    assert event.replies == ["4f9a"]
    assert message.downloads == 1
    assert solver.calls[0][0] == "image"
    assert logs[0][0] == "main"


async def test_matching_option_is_pressed_instead_of_typing(watcher, solver, logs) -> None:
    solver.text = SolverAnswer(answer="Москва", solver="instruction", confidence=0.9)
    message = FakeMessage(
        "Rita, подтвердите, что вы не бот: выберите столицу России",
        [["Москва", "Казань"]],
    )
    event = _own_event(message)

    await watcher.handle(event, IDENTITY)

    assert message.clicks == [(0, 0)]
    assert event.replies == []
    assert solver.calls[0][2] == ("Москва", "Казань")
    assert logs[0][0] == "main"


async def test_ordinal_button_is_pressed(watcher, logs) -> None:
    message = FakeMessage(
        "Rita, подтвердите, что вы не бот: нажмите на 2-ю кнопку", [["А", "Б", "В"]]
    )
    event = _own_event(message)

    await watcher.handle(event, IDENTITY)

    assert message.clicks == [(0, 1)]
    assert logs[0][0] == "main"


async def test_notify_mode_reports_the_captcha(watcher, solver, logs, monkeypatch) -> None:
    async def notify_mode() -> ChallengeMode:
        return ChallengeMode.NOTIFY

    monkeypatch.setattr(watcher_module, "read_captcha_mode", notify_mode)
    message = FakeMessage("Rita, подтвердите, что вы не бот: напишите, сколько будет 7 + 5")
    event = _own_event(message)

    await watcher.handle(event, IDENTITY)

    assert event.replies == []
    assert solver.calls == []
    assert len(logs) == 1
    assert logs[0][0] == "main"
    assert "Капча не пройдена автоматически" in logs[0][1]


async def test_personal_data_prompt_is_never_answered(watcher, solver, logs) -> None:
    message = FakeMessage("Rita, подтвердите, что вы не бот: напишите ваш номер телефона")
    event = _own_event(message)

    await watcher.handle(event, IDENTITY)

    assert event.replies == []
    assert solver.calls == []
    assert logs[0][0] == "errors"
    assert "личные данные" in logs[0][1]


async def test_unavailable_solver_falls_back_to_a_failure_log(watcher, solver, logs) -> None:
    solver.error = CaptchaSolverError("connection refused")
    message = FakeMessage("Rita, подтвердите, что вы не бот: напишите, сколько будет 7 + 5")
    event = _own_event(message)

    await watcher.handle(event, IDENTITY)

    assert event.replies == []
    assert len(logs) == 1
    assert logs[0][0] == "errors"
    assert "не пройдена" in logs[0][1]


async def test_without_solver_url_captchas_are_reported(watcher, logs, monkeypatch) -> None:
    monkeypatch.setattr(watcher_module, "get_settings", lambda: _settings(""))
    message = FakeMessage("Rita, подтвердите, что вы не бот: напишите, сколько будет 7 + 5")
    event = _own_event(message)

    await watcher.handle(event, IDENTITY)

    assert event.replies == []
    assert logs[0][0] == "errors"
    assert "не пройдена" in logs[0][1]


async def test_bot_question_is_answered_in_private_chat(watcher, solver, logs) -> None:
    solver.text = SolverAnswer(answer="12", solver="arithmetic", confidence=0.95)
    question = FakeMessage("Сколько будет 7 + 5? Отправьте ответ", message_id=115)
    confirmation = FakeMessage("Вы подтверждены ✅", message_id=125)
    client = FakeBotClient(replies=[question, confirmation])
    message = FakeMessage(BOT_PROMPT, [[("Проверить", BOT_URL)]])
    event = _own_event(message, client=client)

    await watcher.handle(event, IDENTITY)

    assert [text for _entity, text in client.sent] == ["/start abc123", "12"]
    assert logs[0][0] == "main"
    assert "пройдена" in logs[0][1]


async def test_bot_question_without_answer_needs_an_operator(watcher, solver, logs) -> None:
    question = FakeMessage("Напишите любое слово", message_id=115)
    client = FakeBotClient(replies=[question])
    message = FakeMessage(BOT_PROMPT, [[("Проверить", BOT_URL)]])
    event = _own_event(message, client=client)

    await watcher.handle(event, IDENTITY)

    assert [text for _entity, text in client.sent] == ["/start abc123"]
    assert logs[0][0] == "errors"
    assert "нужен оператор" in logs[0][1]


async def test_bot_asking_for_personal_data_is_refused(watcher, solver, logs) -> None:
    question = FakeMessage("Отправьте ваш номер телефона", message_id=115)
    client = FakeBotClient(replies=[question])
    message = FakeMessage(BOT_PROMPT, [[("Проверить", BOT_URL)]])
    event = _own_event(message, client=client)

    await watcher.handle(event, IDENTITY)

    assert [text for _entity, text in client.sent] == ["/start abc123"]
    assert solver.calls == []
    assert logs[0][0] == "errors"
    assert "личные данные" in logs[0][1]
