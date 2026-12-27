import {
  $,
  h,
  num,
  ic,
  link,
  head,
  box,
  empty,
  tabs,
  tabbar,
  pill,
  palette,
  tone,
  avatar,
  progress,
  state,
  table,
  accountName,
  agentName,
  draftTypes,
  money,
  accountOptions,
  stamp,
} from './common.js'

const fields = [
  ['total', 'Обработано', 'messages-square'],
  ['sent', 'Отправлено', 'send'],
  ['prepared', 'Черновики', 'inbox'],
  ['skipped', 'Пропущено', 'skip-forward'],
]
const reasonNames = {
  probability: 'Вероятность',
  cooldown: 'Интервал ответов',
  chat_off: 'Чат выключен',
  channel_probability: 'Вероятность в канале',
  channel_cooldown: 'Пауза в канале',
  manual_route: 'Ручной режим',
  ai_disabled: 'ИИ аккаунта выключен',
  paused: 'Пауза аккаунта',
  global_off: 'Общий ИИ выключен',
  static_miss: 'Нет ключевых слов',
  outside_schedule: 'Вне расписания',
  duplicate: 'Повторное событие',
  verification: 'Служебное сообщение',
  agent_off: 'Агент неактивен',
  changed: 'Изменились настройки',
}
function curve(points) {
  return points
    .map(([x, y], i) => {
      if (!i) return 'M' + x + ' ' + y
      const [px, py] = points[i - 1]
      const prev = points[i - 2] || points[i - 1],
        next = points[i + 1] || points[i]
      const slope = (a, b, c) =>
        Math.sign(b - a) === Math.sign(c - b)
          ? (Math.sign(c - b) * Math.min(Math.abs(b - a), Math.abs(c - b))) / 2
          : 0
      return `C${px + (x - px) / 3},${py + slope(prev[1], py, y)} ${x - (x - px) / 3},${y - slope(py, y, next[1])} ${x},${y}`
    })
    .join(' ')
}
function spark(values, color, id) {
  if (!Math.max(...values) || values.length < 2) return ''
  const min = Math.min(...values),
    range = Math.max(1, Math.max(...values) - min)
  const d = curve(
    values.map((v, i) => [(100 * i) / (values.length - 1), 32 - (27 * (v - min)) / range]),
  )
  return `<svg class="spark" viewBox="0 0 100 44" preserveAspectRatio="none" aria-hidden="true">
   <defs><linearGradient id="sp${id}" x2="0" y2="1"><stop stop-color="${color}" stop-opacity=".24"/><stop offset="1" stop-color="${color}" stop-opacity="0"/></linearGradient></defs>
   <path d="${d} L100,44 H0Z" fill="url(#sp${id})"/><path d="${d}" fill="none" vector-effect="non-scaling-stroke" stroke="${color}" stroke-width="2.1" stroke-linecap="round"/></svg>`
}
function metrics(data) {
  return `<div class="metrics">${fields
    .map(([key, title, icon], i) => {
      const value = data.totals[key],
        prev = data.previous[key]
      const delta = prev ? Math.round(((value - prev) * 1000) / prev) / 10 : null
      const trend =
        delta == null
          ? 'Без сравнения'
          : `<b class="${delta < 0 ? 'down' : ''}">${delta > 0 ? '↗ +' : delta < 0 ? '↘ ' : ''}${num(delta)}%</b> <span>за период</span>`
      const color = palette[i]
      return `<div class="box metric"><div class="row"><span class="iconbox" style="${tone(color)}">${ic(icon)}</span>${title}</div>
    <strong>${num(value)}</strong><div class="delta" title="За предыдущий период — ${num(prev)}">${trend}</div>${spark(
      data.timeline.map((v) => v[key]),
      color,
      i,
    )}</div>`
    })
    .join('')}</div>`
}
const tick = (time, hourly) =>
  new Date(time)
    .toLocaleString(
      'ru-RU',
      hourly
        ? { hour: '2-digit', minute: '2-digit', timeZone: 'UTC' }
        : { day: 'numeric', month: 'short', timeZone: 'UTC' },
    )
    .replace('.', '')
export function drawChart() {
  const target = $('#plot')
  if (!target || !state.data?.totals.total) return
  const { timeline: rows, days } = state.data
  const width = target.clientWidth,
    height = target.clientHeight
  const left = width < 420 ? 34 : 42,
    bottom = height - 29,
    right = width - 17
  const yMax = Math.max(4, ...rows.map((v) => v.total))
  const magnitude = Math.pow(10, Math.floor(Math.log10(yMax / 4)))
  const scale = Math.ceil(yMax / 4 / magnitude) * magnitude * 4
  const y = (v) => bottom - ((bottom - 10) * v) / scale
  const x = (i) =>
    rows.length === 1 ? (left + right) / 2 : left + ((right - left) * i) / (rows.length - 1)
  const gaps = Math.min(rows.length - 1, Math.max(1, Math.floor((right - left) / 80)))
  const ticks = Array.from({ length: gaps + 1 }, (_, i) =>
    Math.round((i * (rows.length - 1)) / (gaps || 1)),
  )
  const colors = ['#a696ff', '#bdfa7e']
  target.innerHTML =
    Array.from({ length: 5 }, (_, i) => {
      const v = (i * scale) / 4
      return `<path d="M${left},${y(v)} H${right}" stroke="#c5c6eb" stroke-opacity=".15" stroke-dasharray="4 5"/>
     <text x="0" y="${y(v) + 4}">${v >= 1000 ? Number((v / 1000).toFixed(1)) + 'к' : v}</text>`
    }).join('') +
    ticks
      .map(
        (i) =>
          `<text y="${height - 4}" x="${x(i)}" text-anchor="${i === 0 ? 'start' : i === rows.length - 1 ? 'end' : 'middle'}">${tick(rows[i].time, days === 1)}</text>`,
      )
      .join('') +
    ['total', 'sent']
      .map((key, j) => {
        const c = colors[j],
          d = curve(rows.map((v, i) => [x(i), y(v[key])]))
        return `<defs><linearGradient id="area${j}" x2="0" y2="1"><stop stop-color="${j ? '#96ed85' : '#8865fd'}" stop-opacity="${j ? 0.22 : 0.56}"/><stop offset="1" stop-color="${c}" stop-opacity=".01"/></linearGradient></defs>
      <path d="${d} L${x(rows.length - 1)},${bottom} L${x(0)},${bottom}Z" fill="url(#area${j})"/>
      <path d="${d}" fill="none" stroke="${c}" stroke-width="3" stroke-linecap="round"/>
      <circle cx="${x(rows.length - 1)}" cy="${y(rows.at(-1)[key])}" r="8" fill="${c}" opacity=".18"/><circle cx="${x(rows.length - 1)}" cy="${y(rows.at(-1)[key])}" r="4" fill="${c}" stroke="#252647" stroke-width="2"/>`
      })
      .join('') +
    '<g class="guide"></g>'
  const tip = $('#tip')
  target.onpointermove = (e) => {
    const pointer = e.clientX - target.getBoundingClientRect().left
    const i = Math.min(
      rows.length - 1,
      Math.max(0, Math.round(((pointer - left) * (rows.length - 1)) / (right - left))),
    )
    const row = rows[i]
    $('.guide', target).innerHTML =
      `<path d="M${x(i)},10 V${bottom}" stroke="#c8c0ff" opacity=".7" stroke-dasharray="4 3"/>` +
      [row.total, row.sent]
        .map(
          (v, n) =>
            `<circle cx="${x(i)}" cy="${y(v)}" r="5" fill="${colors[n]}" stroke="#202040" stroke-width="2"/>`,
        )
        .join('')
    tip.hidden = false
    tip.style.left =
      Math.max(
        0,
        Math.min(width - tip.offsetWidth, x(i) + (i >= rows.length / 2 ? -tip.offsetWidth - 12 : 12)),
      ) + 'px'
    tip.innerHTML = `<b>${tick(row.time, days === 1)} · UTC</b><br>Обработано ${num(row.total)}<br>Отправлено ${num(row.sent)}`
  }
  target.onpointerleave = () => {
    tip.hidden = true
  }
}
function graph(data) {
  const legend = `<div class="legend"><span class="dotline"><i class="dot" style="--dot:#a696ff"></i>Обработано</span><span class="dotline"><i class="dot" style="--dot:#bdfa7e"></i>Отправлено</span></div>`
  return box(
    'Активность',
    data.totals.total
      ? `<div class="chart"><svg class="plot" id="plot" aria-label="График решений по времени UTC"></svg><div class="tooltip" id="tip" hidden></div></div>`
      : empty('Здесь появится динамика решений', 'activity'),
    legend,
    'graph',
  )
}
function reasons(data) {
  const total = data.totals.skipped
  if (!total) return box('Причины пропусков', empty('Пропусков за этот период нет', 'circle-check'))
  const reasons = data.reasons.filter((r) => r.outcome === 'skipped')
  const items = reasons.slice(0, 4)
  if (reasons.length > 4)
    items[3] = { name: 'Другое', count: reasons.slice(3).reduce((a, r) => a + r.count, 0) }
  let pos = 0
  const colors = ['#7960fc', '#39cfaa', '#ffb54d', '#64a3ff']
  const ring = items
    .map((r, i) => {
      const size = (r.count / total) * 100
      const s = `<circle cx="80" cy="80" r="68" pathLength="100" fill="none" stroke="${colors[i]}" stroke-width="19" stroke-dasharray="${Math.max(0.4, size - (items.length > 1 ? 1.1 : 0))} 100" stroke-dashoffset="-${pos}"/>`
      pos += size
      return s
    })
    .join('')
  return box(
    'Причины пропусков',
    `<div class="ring"><svg viewBox="0 0 160 160" aria-hidden="true">${ring}</svg><div><strong>${num(total)}</strong><small>пропусков</small></div></div>
  <div class="reasons">${items.map((r, i) => `<div class="row" title="${h(r.name)}"><i class="dot" style="--dot:${colors[i]}"></i><span class="grow trim">${h(reasonNames[r.code] || r.name)}</span><strong>${num(r.count)}</strong><small>${Math.round((100 * r.count) / total)}%</small></div>`).join('')}</div>`,
  )
}
export function allowance(limit, period = 'day') {
  const usd = limit[period].cost_usd,
    held = Number(limit[period].held_usd || 0)
  const amount = period === 'day' ? limit.daily_usd : limit.monthly_usd
  const pc =
    amount === null
      ? null
      : Number(amount) === 0
        ? 100
        : Math.round(((Number(usd) + held) / amount) * 100)
  return `<div class="split"><b>${money(usd)}${limit[period].unknown_cost ? '*' : ''} <span class="caption">${pc == null ? '· без лимита' : 'из ' + money(amount)}</span></b><b>${pc == null ? '' : pc + '%'}</b></div>${pc == null ? '' : progress(pc)}${held ? `<div class="caption">Резерв ${money(held)}</div>` : ''}${limit[period].unknown_cost ? '<small>* Часть стоимости неизвестна</small>' : ''}`
}
function overviewDrafts(drafts) {
  const items = drafts.items.slice(0, 3)
  return box(
    'Очередь черновиков',
    items.length
      ? `<div class="list">${items.map((r) => `<button class="line" data-act="draft:${r.id}">${avatar(accountName(r.account_id), r.account_id)}<div class="grow"><b class="trim">${h(accountName(r.account_id))}</b><small class="trim">${h(r.text || 'Требуется проверка')}</small></div><span class="wideonly">${pill(draftTypes[r.kind], 'purple')}</span><small>${stamp(r.created_at).slice(-9, -4)}</small>${ic('chevron-right')}</button>`).join('')}</div>`
      : empty('Все черновики обработаны', 'check-check'),
    link('drafts', 'К очереди'),
  )
}
export function overview(data, drafts, budgets) {
  const limit = budgets.limits.find((x) => x.scope === 'global')
  return (
    head('Обзор', 'Активность аккаунтов и решения по сообщениям · UTC', tabs()) +
    `<div class="stack">${metrics(data)}<div class="grid layout">${graph(data)}${reasons(data)}</div>
  <div class="grid layout">${overviewDrafts(drafts)}${box('Бюджет ИИ', `<div class="stack"><div><div class="caption">Сегодня · расчётные расходы</div><div class="largeNumber">${money(limit.day.cost_usd)}</div></div><div>${allowance(limit)}</div><div class="split"><span class="muted">Токенов сегодня</span><b>${limit.day.unknown_usage && limit.day.unknown_usage === limit.day.calls ? '—' : num(limit.day.input_tokens + limit.day.output_tokens) + (limit.day.unknown_usage ? '*' : '')}</b></div></div>`, link('budget', 'Расходы'))}</div></div>`
  )
}
export function analytics(data) {
  const group = state.statsGroup
  const labels = { accounts: 'Аккаунты', agents: 'Агенты', chats: 'Чаты', routes: 'Сценарии' }
  const route = {
    dm: 'Личные сообщения',
    chat: 'Чат',
    mention: 'Обращение',
    proactive: 'Инициатива',
    trigger: 'Триггер',
    static: 'Автоответчик',
    discussion: 'Обсуждения',
    channel: 'Канал',
  }
  const names = {
    accounts: accountName,
    agents: agentName,
    chats: (v) => 'Чат ' + v,
    routes: (v) => route[v] || v,
  }
  const entries = data[group].map((r) => [
    h(names[group](r.id)),
    ...[r.total, r.sent, r.published, r.prepared, r.skipped, r.failed, r.waiting].map(num),
  ])
  const selector = `<select id="reportAccount" aria-label="Фильтр по аккаунту">${optionAll()}${accountOptions(state.reportId)}</select>`
  return (
    head('Аналитика', 'Почасовые счётчики решений · UTC', selector + tabs()) +
    `<div class="stack">${metrics(data)}<div class="grid layout">${graph(data)}${reasons(data)}</div>${box('Разбивка', table([labels[group], 'Решения', 'Отправлено', 'Из них в каналах', 'Черновики', 'Пропуски', 'Ошибки', 'Ожидание'], entries), tabbar('group', labels, group))}${box(
      'Все причины',
      table(
        ['Результат', 'Решений'],
        data.reasons.map((r) => [h(r.name), num(r.count)]),
      ),
    )}<p class="small">Считаются решения, включая повторную обработку и подтверждения. Сравнение с предыдущим периодом по тот же час в UTC.</p></div>`
  )
}
function optionAll() {
  return '<option value="0">Все аккаунты</option>'
}
