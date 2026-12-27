import {
  $,
  h,
  ic,
  state,
  avatar,
  accountName,
  agentName,
  stamp,
  pill,
  head,
  box,
  tabbar,
  btn,
  sq,
  empty,
  show,
  api,
  notify,
  modal,
  table,
  money,
  num,
  palette,
  tone,
} from './common.js'
import { allowance } from './overview.js'

const target = (l) =>
  l.scope === 'global' ? 'Общий бюджет' : l.scope === 'agent' ? agentName(l.id) : accountName(l.id)
const labels = { day: 'Сегодня', month: 'Этот месяц', '7d': '7 дней', '30d': '30 дней' }
const inputFields = {
  daily_usd: 'Лимит на день',
  monthly_usd: 'Лимит на месяц',
  input_per_million: 'Миллион входных токенов',
  output_per_million: 'Миллион выходных токенов',
}
const tokenTotal = (row, n) =>
  row?.unknown_usage ? (row.unknown_usage === row.calls ? '—' : num(n) + '*') : num(n)
function amounts(data) {
  const n = data.totals
  const items = [
    ['cpu', 'Попыток', num(n.calls)],
    ['layers-3', 'Входные токены', tokenTotal(n, n.input_tokens)],
    ['zap', 'Выходные токены', tokenTotal(n, n.output_tokens)],
    ['coins', 'В резерве', money(n.held_usd)],
  ]
  return box(
    'Использование',
    items
      .map(
        ([icon, name, value], i) =>
          `<div class="line"><span class="iconbox" style="${tone(palette[i])}">${ic(icon)}</span><span class="grow">${name}</span><b>${value}</b></div>`,
      )
      .join(''),
    n.failed ? pill(num(n.failed) + ' ошибок', 'warn') : pill('Без ошибок'),
  )
}
const budgetTabs = { agent: 'Агенты', account: 'Аккаунты' }
export function budget(data) {
  const period = data.period,
    scope = state.scope || 'agent'
  const all = data.limits.find((x) => x.scope === 'global')
  const rows = data[scope + 's']
  const members = data.limits.map((l, i) => [l, i]).filter(([l]) => l.scope === scope)
  const missing = rows.filter((r) => !members.some(([l]) => l.id === r.id))
  const tableRows = members.map(([l, i]) => {
    const row = rows.find((r) => r.id === l.id)
    return [
      `<span class="row">${avatar(target(l), l.id)}<b>${h(target(l))}</b></span>`,
      num(row?.calls),
      tokenTotal(row, (row?.input_tokens || 0) + (row?.output_tokens || 0)),
      money(row ? row.cost_usd : 0) + (row?.unknown_cost ? '*' : ''),
      money(l.daily_usd),
      money(l.monthly_usd),
      ...(scope === 'agent' ? [money(l.input_per_million) + ' / ' + money(l.output_per_million)] : []),
      sq('limit:' + i, 'settings-2', 'Изменить лимиты', 'small'),
    ]
  })
  for (const row of missing)
    tableRows.push([
      row.id ? 'Удалённый объект №' + row.id : 'Без аккаунта',
      num(row.calls),
      tokenTotal(row, row.input_tokens + row.output_tokens),
      money(row.cost_usd) + (row.unknown_cost ? '*' : ''),
    ])
  const card = `<section class="box hero"><div class="orb"></div><div class="stack">
   <div><div class="caption">Расчётные расходы · ${labels[period].toLowerCase()}</div><div class="largeNumber">${money(data.totals.cost_usd)}${data.totals.unknown_cost ? '*' : ''}</div></div>
   <div><div class="caption">Общий лимит на сегодня</div>${allowance(all)}</div>
   <div><div class="caption">Текущий месяц</div>${allowance(all, 'month')}</div>
   <div>${btn('limit:' + data.limits.indexOf(all), 'Настроить лимиты', 'settings-2')}</div></div></section>`
  return (
    head(
      'Бюджет ИИ',
      'Стоимость запросов и лимиты расходов · USD · UTC',
      tabbar('period', labels, period),
    ) +
    `<div class="stack">
   <div class="grid layout">${card}${amounts(data)}</div>
   ${data.totals.unknown_cost ? `<div class="info warn">* Неизвестна стоимость ${num(data.totals.unknown_cost)} попыток. Показана сумма по известным тарифам. Без данных о токенах — ${num(data.totals.unknown_usage)}.</div>` : ''}
   ${box('Детализация', table([budgetTabs[scope], 'Запросы', 'Токены', 'Расходы', 'Лимит в день', 'В месяц', ...(scope === 'agent' ? ['За 1 млн · вход / выход'] : []), ''], tableRows), tabbar('scope', budgetTabs, scope))}
   <p class="small">Тарифы действуют на новые запросы. Итоговый счёт провайдера может отличаться. Расходы на сравнение агентов учитываются без привязки к аккаунту.</p></div>`
  )
}
export async function editBudget(action, value, refresh) {
  const l = state.ledger.limits[Number(value)]
  const fields = Object.entries(inputFields).slice(0, l.scope === 'agent' ? 4 : 2)
  if (action === 'limit') {
    show(
      target(l),
      `<p>Суммы в USD. Пустое поле снимает лимит или убирает тариф. Нулевой лимит останавливает запросы.</p><div class="grid equal">${fields.map(([name, label]) => `<label>${label}<input id="${name}" inputmode="decimal" maxlength="24" placeholder="Не задано" value="${h(l[name])}"></label>`).join('')}</div>
     <div class="info">При включённых лимитах для работы ИИ нужны оба тарифа агента. Уведомление сработает при расходе 80%.</div><div class="buttons">${btn('close', 'Отмена')}${btn('saveBudget:' + value, 'Сохранить', 'save', 'primary')}</div>`,
    )
  } else {
    const patch = { id: l.id, scope: l.scope }
    for (const [name] of fields)
      patch[name] =
        $('#' + name)
          .value.trim()
          .replace(',', '.') || null
    await api('budgets', patch)
    modal.close()
    notify('Бюджет обновлён')
    await refresh()
  }
}
function age(v) {
  if (v == null) return 'Нет данных'
  if (v < 60) return Math.max(v, 0) + ' сек.'
  if (v < 3600) return Math.floor(v / 60) + ' мин.'
  if (v < 172800) return Math.floor(v / 3600) + ' ч.'
  return Math.floor(v / 86400) + ' дн.'
}
export const notices = (d) =>
  d?.issues?.length
    ? d.issues.map((t) => `<div class="info warn row">${ic('circle-alert')}${h(t)}</div>`).join('')
    : d
      ? '<div class="info ok row">' + ic('circle-check') + 'Активных предупреждений нет</div>'
      : '<div class="info warn">Нет данных мониторинга</div>'
export function health(d) {
  const services = [
    ['api', 'API', 'radio-tower'],
    ['bot', 'Telegram-бот', 'bot-message-square'],
    ['worker', 'Воркеры' + (d.workers != null ? ' · ' + d.workers : ''), 'cpu'],
    ['postgres', 'PostgreSQL', 'database'],
    ['redis', 'Redis', 'layers-3'],
  ]
  const a = d.accounts
  const status = (v) =>
    v == null ? pill('Неизвестно', 'dim') : v ? pill('В сети') : pill('Нет сигнала', 'bad')
  const rows = [
    ['В очереди уведомлений', num(d.queue.count)],
    ['Самое старое в очереди', d.queue.count ? age(d.queue.age) : '—'],
    ['Копия базы данных', age(d.backups.database)],
    ['Копия сессий', age(d.backups.sessions)],
  ]
  return (
    head('Система', 'Состояние сервисов на момент обновления · UTC') +
    `<div class="stack">${notices(d)}
  <div class="grid equal">${box('Компоненты', services.map(([k, name, icon], i) => `<div class="line"><span class="iconbox" style="${tone(palette[i])}">${ic(icon)}</span><b class="grow">${name}</b>${status(d[k])}</div>`).join(''))}
  <div class="stack">${box('Аккаунты · ' + a.total, `<div class="buttons">${pill('В сети · ' + a.online)}${pill('На паузе · ' + a.paused, 'dim')}${pill('Нет связи · ' + a.problem, a.problem ? 'bad' : 'dim')}</div>`)}
  ${box('Доставка и копии', rows.map(([t, v]) => `<div class="line"><span class="grow">${t}</span><b>${v}</b></div>`).join(''))}</div></div>
  ${box(
    'Сбои уведомлений за сутки',
    d.errors.length
      ? table(
          ['Категория', 'Состояние', 'Время'],
          d.errors.map((e) => [
            h(e.category),
            e.status === 'failed' ? 'Ошибка' : 'Срок истёк',
            stamp(e.time),
          ]),
        )
      : empty('Ошибок нет', 'circle-check'),
  )}</div>`
  )
}
