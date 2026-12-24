"""Rules that decide whether a captcha answer may be sent at all."""

from app.services.captcha import (
    MAX_ANSWER_LENGTH,
    asks_for_personal_data,
    clean_answer,
    find_button,
    find_pressable_button,
    format_captcha_log,
    ordinal_index,
    pressable_options,
    wait_seconds,
)


def test_personal_data_prompts_are_recognised() -> None:
    assert asks_for_personal_data("Напишите ваш номер телефона")
    assert asks_for_personal_data("Введите пароль от аккаунта")
    assert asks_for_personal_data("Send your phone number")
    assert not asks_for_personal_data("Сколько будет 7 + 5?")
    assert not asks_for_personal_data("")


def test_clean_answer_keeps_short_single_lines() -> None:
    assert clean_answer("  12  ") == "12"
    assert clean_answer("4f9a\n") == "4f9a"
    assert clean_answer("два  слова") == "два слова"


def test_clean_answer_refuses_unusable_answers() -> None:
    assert clean_answer("") is None
    assert clean_answer("   ") is None
    assert clean_answer("/start") is None
    assert clean_answer("x" * (MAX_ANSWER_LENGTH + 1)) is None


def test_pressable_options_skip_links_and_destructive_buttons() -> None:
    rows = [["12", "Отмена"], [""], ["7"]]
    assert pressable_options(rows) == ("12", "7")


def test_find_button_matches_regardless_of_spacing_and_case() -> None:
    rows = [[" 12 ", "7"], ["Отмена"]]
    assert find_button(rows, "12") == (0, 0)
    assert find_button(rows, "отмена") == (1, 0)
    assert find_button(rows, "9") is None
    assert find_button(rows, "") is None


def test_pressable_lookup_never_returns_a_destructive_button() -> None:
    rows = [["12", "7"], ["Отмена"]]
    assert find_pressable_button(rows, "12") == (0, 0)
    assert find_pressable_button(rows, "отмена") is None
    assert find_pressable_button(rows, "9") is None


def test_ordinal_index_reads_digits_and_words() -> None:
    assert ordinal_index("Нажмите на 3-ю кнопку") == 3
    assert ordinal_index("Выберите вторую кнопку") == 2
    assert ordinal_index("press the 4th button") == 4
    assert ordinal_index("Нажмите на кнопку ниже") is None
    assert ordinal_index(None) is None


def test_wait_seconds_is_parsed_and_capped() -> None:
    assert wait_seconds("Подождите 30 секунд и нажмите кнопку") == 30
    assert wait_seconds("wait 5 seconds") == 5
    assert wait_seconds("Подождите 9999 секунд") == 120
    assert wait_seconds("Нажмите кнопку") == 0


def test_captcha_log_contains_question_and_reason() -> None:
    log = format_captcha_log(
        account_id=7,
        account_name="Rita",
        chat_title="My group",
        sender_name="LolsBot",
        prompt="  Сколько   будет 7 + 5?  ",
        reason="режим «только уведомлять»",
    )
    assert "Капча не пройдена автоматически" in log
    assert "Rita · #7" in log
    assert "Сколько будет 7 + 5?" in log
    assert "только уведомлять" in log


def test_captcha_log_handles_missing_prompt() -> None:
    log = format_captcha_log(
        account_id=1,
        account_name="A",
        chat_title="",
        sender_name="",
        prompt=None,
        reason="нет ответа",
    )
    assert "Вопрос: без текста" in log
