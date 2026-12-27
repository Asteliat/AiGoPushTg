from app.bot.ui import Flow, MAIN


def test_control_bot_has_no_telegram_credential_states() -> None:
    for field in ("phone_number", "phone_code", "phone_password", "qr_password"):
        assert not hasattr(Flow, field)


def test_main_menu_has_settings_and_no_help_button() -> None:
    callback_data = {
        button.callback_data
        for row in MAIN.inline_keyboard
        for button in row
    }
    assert "nav:settings" in callback_data
    assert "nav:help" not in callback_data
