export const $ = (s, scope = document) => scope.querySelector(s)
export const $$ = (s, scope = document) => [...scope.querySelectorAll(s)]
export const h = (value) =>
  String(value ?? '').replace(
    /[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c],
  )
export const num = (n) => Number(n || 0).toLocaleString('ru-RU')
export const money = (n) =>
  n == null
    ? '—'
    : n > 0 && n < 0.0000005
      ? 'менее $0,000001'
      : '$' +
        Number(n).toLocaleString('ru-RU', {
          minimumFractionDigits: 2,
          maximumFractionDigits: n > 0 && n < 0.01 ? 6 : 2,
        })
export const stamp = (d) =>
  new Date(d).toLocaleString('ru-RU', {
    day: 'numeric',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
    timeZone: 'UTC',
  }) + ' UTC'
export const ic = (name) =>
  `<svg class="ic" aria-hidden="true"><use href="/ui/icons.svg#${name}"/></svg>`
export const btn = (act, title, icon = '', kind = '') =>
  `<button type="button" class="btn ${kind}" data-act="${h(act)}">${icon ? ic(icon) : ''}${h(title)}</button>`
export const sq = (act, icon, label, cls = '') =>
  `<button type="button" class="square ${cls}" data-act="${h(act)}" title="${h(label)}" aria-label="${h(label)}">${ic(icon)}</button>`
export const link = (to, title) => `<a class="link" href="#${to}">${h(title)}${ic('arrow-right')}</a>`
export const pill = (text, cls = '') => `<span class="pill ${cls}"><i class="dot"></i>${h(text)}</span>`
export const empty = (text, icon = 'inbox') => `<div class="empty">${ic(icon)}<b>${h(text)}</b></div>`
export const loading = `<div class="waiting" role="status">${ic('loader-circle')}Загружаем данные…</div>`
export const box = (title, body, extra = '', cls = '') =>
  `<section class="box ${cls}"><div class="boxhead"><h2>${h(title)}</h2>${extra}</div>${body}</section>`
export const head = (title, desc, actions = '') =>
  `<div class="split pagehead"><div><h1>${h(title)}</h1><p>${h(desc)}</p></div><div class="buttons">${actions}${sq('refresh', 'refresh-cw', 'Обновить')}</div></div>`
export const tabbar = (action, items, current) =>
  `<div class="tabs">${Object.entries(items)
    .map(
      ([v, t]) =>
        `<button class="tab ${String(current) === v ? 'on' : ''}" data-act="${h(action + ':' + v)}">${h(t)}</button>`,
    )
    .join('')}</div>`
export const option = (value, label, current) =>
  `<option value="${h(value)}" ${String(value) === String(current) ? 'selected' : ''}>${h(label)}</option>`
export const palette = ['#7157f8', '#00ad91', '#f39331', '#3280f8', '#da5983', '#9183cf']
export const tone = (color) => `--tone:${color};--tint:${color}17`
export const avatar = (name, id) =>
  `<span class="avatar" style="${tone(palette[Math.abs(id || 0) % palette.length])}">${h(
    name
      .trim()
      .split(/\s+/)
      .slice(0, 2)
      .map((p) => p.slice(0, 1))
      .join('')
      .toUpperCase(),
  )}</span>`
export const state = {
  days: 7,
  period: 'day',
  aid: 0,
  accounts: [],
  agents: [],
  scenarios: {},
  current: 'home',
  statsGroup: 'accounts',
  draftKind: '',
  draftAccount: 0,
  page: 0,
  draftId: 0,
}
export const accountName = (id) =>
  state.accounts.find((a) => a.id === Number(id))?.display_name || 'Аккаунт #' + id
export const agentName = (id) =>
  state.agents.find((a) => a.id === Number(id))?.name || (id ? 'Агент #' + id : 'Без агента')
export const accountOptions = (id) =>
  state.accounts.map((a) => option(a.id, accountName(a.id), id)).join('')
export const draftTypes = { chat: 'Чат', trigger: 'Триггер', channel: 'Канал' }
export const subpage = (name, id) =>
  `<select id="${name}" aria-label="Аккаунт">${accountOptions(id)}</select>`
export const progress = (pct) =>
  `<div class="progress"><span style="width:${Math.max(0, Math.min(100, pct || 0))}%"></span></div>`
export const tabs = () => tabbar('days', { 1: 'Сегодня', 7: '7 дней', 30: '30 дней' }, state.days)
export const table = (heads, lines) =>
  lines.length
    ? `<div class="scroll"><table><thead><tr>${heads.map((t) => `<th>${h(t)}</th>`).join('')}</tr></thead><tbody>${lines.map((cells) => `<tr>${cells.map((c) => `<td>${c}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`
    : empty('Пока нет данных за этот период', 'chart-column')
export const modal = $('#modal')
export function show(title, body, wide = false) {
  modal.className = wide ? 'wide' : ''
  modal.innerHTML = `<div class="boxhead"><h2>${h(title)}</h2>${sq('close', 'x', 'Закрыть', 'small naked')}</div><div class="dialogbody">${body}</div><div id="modalerror" class="dangerText" role="alert"></div>`
  if (!modal.open) modal.showModal()
}
let timeout
export function notify(msg, problem = false) {
  if (problem && modal.open) {
    $('#modalerror').textContent = msg
    return
  }
  clearTimeout(timeout)
  const n = $('#notice')
  n.textContent = msg
  n.hidden = false
  n.classList.toggle('error', problem)
  timeout = setTimeout(() => {
    n.hidden = true
  }, 3800)
}
export function ask(title, body, action, label, warning = false) {
  show(
    title,
    `<div class="pre">${h(body)}</div><div class="buttons">${btn('close', 'Отмена')}${btn(action, label, '', warning ? 'risk' : 'primary')}</div>`,
  )
}
let key = ''
export const setKey = (value) => {
  key = value
}
export async function api(path, body, method = body ? 'POST' : 'GET') {
  const response = await fetch('/v1/panel/' + path, {
    method,
    headers: { 'X-API-Key': key, ...(body ? { 'Content-Type': 'application/json' } : {}) },
    body: body ? JSON.stringify(body) : undefined,
    cache: 'no-store',
    signal: AbortSignal.timeout(22000),
  })
  if (response.status === 401 && !$('#workspace').hidden) location.reload()
  const data = await response.json().catch(() => ({}))
  if (!response.ok)
    throw new Error(
      typeof data.detail === 'string' ? data.detail : 'Не удалось получить данные. Обновите страницу.',
    )
  return data
}
