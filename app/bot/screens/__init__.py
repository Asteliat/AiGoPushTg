"""Bot screens, imported in the order their handlers are registered.

Every module registers its handlers on the shared router from
:mod:`app.bot.core`. Import order is the handler priority order, so this file is the
single place that decides which screen answers a callback first.
"""

from __future__ import annotations

from app.bot import navigation
from app.bot.screens import (  # noqa: F401  (importing registers handlers)
    start,
    drafts,
    analytics,
    operations,
    diagnostics,
    policies,
    tools,
    profile,
    triggers,
    settings,
    runtime,
    accounts,
    login,
    account_card,
    account_messages,
    account_network,
    account_controls,
    account_menus,
    learning,
    agents,
    budgets,
    personas,
    examples,
    chats,
    channels,
    channel_search,
)


# Only read-only destinations belong here. A trailing colon accepts one ID by
# default. Multi-part routes specify the *entire* suffix, excluding any actions.
register = navigation.register_screen
register("draft:list:", drafts.inbox, r"[0-9]+:(?:all|chat|trigger|channel):[0-9]+")
register("draft:accounts:", drafts.accounts, r"(?:all|chat|trigger|channel):[0-9]+")
register("draft:view:", drafts.view, r"[0-9]+(?::[0-9]+:[0-9]+)?")
register("ops:status", operations.status)
register("stats:", analytics.overview, r"(1|7|30):(total|accounts|agents|chats):[0-9]+")
register("nav:settings", settings.settings_cb)
register("captcha:settings", settings.captcha_settings)
register("challenge:settings", settings.challenge_settings)
register("joinpolicy:menu", settings.join_floodwait_settings)
register("logs:menu", settings.logs_menu)
register("logs:category:", settings.logs_category, "|".join(settings.LOG_CATEGORIES))
register("runtime:menu", runtime.runtime_settings_menu)

register("tool:menu", tools.tools_menu)
register("tool:account-settings", tools.account_settings_start)
register("tool:account-settings:menu", tools.account_settings_menu_callback)
register("tool:groups", tools.tool_groups_accounts)
register("tool:channels", channel_search.tool_channels_accounts)
register("trigger:global", triggers.trigger_global_menu)
register("trigger:global:add", triggers.trigger_global_add)
register("trigger:account:", triggers.trigger_account_menu)
register("trigger:view:", triggers.trigger_view)

register("acc:list", accounts.acc_list)
register("acc:list:", accounts.acc_list)
register("acc:status:", accounts.acc_status, r"(?:work|training|idle)(?::[0-9]+)?")
register("acc:add", login.acc_add)
register("acc:view:", account_card.acc_view)
register("diag:journal:", diagnostics.journal, r"[0-9]+:[0-9]+")
register("diag:sim:", diagnostics.simulator)
register("policy:home:", policies.home)
register("policy:templates:", policies.catalog, r"[0-9]+:[0-9]+")
register("policy:versions:", policies.catalog, r"[0-9]+:[0-9]+")
register("diag:chats:", diagnostics.targets, r"[0-9]+:[0-9]+")
register("diag:channels:", diagnostics.targets, r"[0-9]+:[0-9]+")
register("diag:group:", diagnostics.group_mode, r"[0-9]+:[0-9]+")
register("acc:menu:ai:", account_menus.acc_ai_menu)
register("acc:agents:", account_controls.acc_agents)
register("acc:personas:", account_controls.acc_personas)
register("acc:menu:learn:", account_menus.acc_learn_menu)
register("acc:profile:", account_menus.acc_profile)
register("acc:runtime:menu:", runtime.account_runtime_menu_cb)
register("acc:learnprompt:", learning.acc_learning_prompt)
register("acc:learn:", learning.acc_learning_menu)
register("acc:proxysettings:", account_network.acc_proxy_settings)

register("agent:menu", agents.agents_cb)
register(budgets.REPORT, budgets.report, budgets.REPORT_PATH)
register("budget:view:", budgets.view, budgets.TARGET_PATH)
register("agent:view:", agents.agent_view)
register("agent:assignall", agents.assign_all_menu)
register("agent:runtime:menu:", runtime.agent_runtime_menu_cb)
register("persona:menu", personas.persona_menu)
register("persona:view:", personas.persona_view)
register("example:menu", examples.example_menu)
register("example:menu:", examples.example_menu)
register("example:account:", examples.account_examples, r"[0-9]+(?::[0-9]+)?")
register("example:view:", examples.example_view)

register("chat:account:", chats.chat_account, r"[0-9]+(?::[0-9]+)?")
register("chat:page:", chats.chat_candidate_page, r"[0-9]+:[0-9]+")
register("channel:page:", channel_search.channel_candidate_page, r"[0-9]+:[0-9]+")
register("channel:menu", channels.channels_legacy_redirect)
register("channel:account:", channels.channel_account, r"[0-9]+(?::[0-9]+)?")
register("channel:gsettings:", channels.channel_global_settings)
register("channel:csettings:", channels.channel_custom_settings)
register("channel:open:", channels.channel_open, r"[0-9]+:-?[0-9]+")
register("channel:history:", channels.channel_history)
register("channel:analysis:", channels.channel_analysis_view)
register("channel:commentpolicy:open:", channels.channel_comment_policy_open, r"[gc]:[0-9]+")
register("channel:commentpolicy:config:", channels.channel_comment_policy_config, r"[gc]:[0-9]+")
register("channel:chatreplies:info:", channels.channel_chat_replies_info, r"[gc]:[0-9]+")
