import {
  $,
  $$,
  h,
  ic,
  state,
  head,
  box,
  btn,
  sq,
  empty,
  show,
  api,
  notify,
  modal,
  loading,
  setKey,
  link,
} from './common.js'
import { overview, analytics, drawChart } from './overview.js'
import { draftAction, drafts } from './inbox.js'
import { budget, editBudget, health, notices } from './operations.js'
import { accounts, journal, accountPath, policy, policyAction, policyChange } from './policies.js'
import { compare, compareAction, resetConsent, watch } from './compare.js'

const pages = {
  home: ['Обзор', 'layout-dashboard'],
  drafts: ['Черновики', 'inbox'],
  accounts: ['Аккаунты', 'users-round'],
  analytics: ['Аналитика', 'chart-no-axes-combined'],
  budget: ['Бюджет ИИ', 'wallet'],
  journal: ['Почему не ответил?', 'message-circle-more'],
  sim: ['Симулятор', 'flask-conical'],
  compare: ['Сравнение агентов', 'git-compare-arrows'],
  settings: ['Настройки', 'settings-2'],
  health: ['Система', 'heart-pulse'],
}
const groups = {
  Управление: ['home', 'drafts', 'accounts'],
  Контроль: ['analytics', 'budget', 'journal'],
  Инструменты: ['sim', 'compare', 'settings', 'health'],
}
let screen = 0
function navigation() {
  const cur = state.current,
    d = state.health,
    warn = !d || d.issues.length
  const side = Object.entries(groups)
    .map(
      ([name, items]) =>
        `<div class="group">${name}</div>${items.map((key) => `<a href="#${key}" class="side-link ${cur === key ? 'on' : ''}" ${key === cur ? 'aria-current="page"' : ''}>${ic(pages[key][1])}${pages[key][0]}${key === 'drafts' && state.count ? `<span class="badge">${state.count}</span>` : ''}</a>`).join('')}`,
    )
    .join('')
  const status = !d ? 'Нет данных' : warn ? 'Есть предупреждения' : 'Всё работает'
  $('#side').innerHTML =
    `<a class="brand" href="#home"><img src="/ui/mark.svg" alt="">AiGoPush<span>TG</span></a>
    <nav>${side}</nav><div class="foot">
     <a class="statusBlock" href="#health"><div class="dotline"><i class="dot" style="--dot:${warn ? '#ffb34e' : '#47e3b4'}"></i>${status}</div>
       <small>${d ? 'Аккаунты в сети · ' + d.accounts.online + ' из ' + d.accounts.total : 'Проверить систему'}</small></a>
     <div class="profile"><span class="avatar">АД</span><div class="grow"><b>Администратор</b><small>${state.demo ? 'Демоданные' : 'Полный доступ'}</small></div>${sq('logout', 'log-out', 'Выйти', 'naked small')}</div></div>`
  $('#bar').innerHTML =
    `<div class="row">${sq('menu', 'menu', 'Открыть меню', 'naked menu')}<div class="crumb"><span class="context">Рабочее пространство</span><span class="slash">${ic('chevron-right')}</span><b>${pages[cur][0]}</b></div></div>
    <div class="buttons"><button class="search" data-act="search" aria-label="Поиск по разделам">${ic('search')}<span>Поиск раздела</span><kbd>Ctrl K</kbd></button>${sq('notifications', 'bell', 'Уведомления', 'bell' + (warn ? ' alert' : ''))}</div>`
  document.title = pages[cur][0] + ' · AiGoPush'
}
function search() {
  show(
    'Быстрый переход',
    `<input id="needle" placeholder="Поиск раздела" aria-label="Название раздела"><div id="matches">${Object.entries(
      pages,
    )
      .map(
        ([k, [name, icon]]) =>
          `<a class="selection" href="#${k}"><span class="row">${ic(icon)}${name}</span>${ic('chevron-right')}</a>`,
      )
      .join('')}</div>`,
  )
  $('#needle').focus()
  $('#needle').oninput = (e) =>
    $$('#matches a').forEach(
      (a) => (a.hidden = !a.textContent.toLowerCase().includes(e.target.value.trim().toLowerCase())),
    )
  $('#needle').onkeydown = (e) => {
    if (e.key === 'Enter') $('#matches a:not([hidden])')?.click()
  }
}
async function content(cur, n) {
  const report =
    'analytics?days=' +
    state.days +
    (cur === 'analytics' && state.reportId ? '&account_id=' + state.reportId : '')
  if (cur === 'home' || cur === 'analytics') {
    const [stats, inbox, ledger] = await Promise.all([
      api(report),
      cur === 'home' ? api('drafts') : null,
      cur === 'home' ? api('budgets') : null,
    ])
    if (screen !== n) return
    state.data = stats
    if (inbox) state.count = inbox.total
    return cur === 'home' ? overview(stats, inbox, ledger) : analytics(stats)
  }
  if (cur === 'drafts') {
    const data = await api(
      'drafts?page=' +
        state.page +
        (state.draftKind ? '&kind=' + state.draftKind : '') +
        (state.draftAccount ? '&account_id=' + state.draftAccount : ''),
    )
    if (screen !== n) return
    state.inbox = data
    if (!state.draftAccount) state.count = Object.values(data.counts).reduce((a, b) => a + b, 0)
    return drafts(data)
  }
  if (cur === 'budget') {
    const data = await api('budgets?period=' + state.period)
    if (screen !== n) return
    state.ledger = data
    return budget(data)
  }
  if (cur === 'accounts') return accounts()
  if (cur === 'compare') return compare()
  if (cur === 'health') {
    if (!state.health) throw Error('Состояние сервисов недоступно.')
    return health(state.health)
  }
  if (!state.accounts.length)
    return (
      head(pages[cur][0], '') + box('Аккаунты', empty('Добавьте аккаунт в Telegram', 'users-round'))
    )
  if (cur === 'journal')
    return journal(await api(accountPath() + '/journal?page=' + (state.logPage || 0)))
  const data = await api(accountPath())
  if (screen !== n) return
  state.config = data
  const carried = state.candidate
  state.candidate = null
  if (cur === 'sim' && carried) {
    if (carried.revision !== data.revision)
      throw Error('Настройки изменились. Обновите раздел и повторите сравнение.')
    if (carried.patch) data.settings = carried.patch
    else
      state.restore = carried.template_id
        ? 'template_id:' + carried.template_id
        : 'version_id:' + carried.version_id
  }
  return policy(data, cur === 'sim')
}
async function refresh(catalog) {
  if ($('#workspace').hidden) return
  const n = ++screen,
    hash = location.hash.slice(1)
  const cur = (state.current = Object.hasOwn(pages, hash) ? hash : 'home')
  modal.close()
  document.body.classList.remove('menu-open')
  $('#view').innerHTML = loading
  navigation()
  try {
    const [inventory, healthData] = await Promise.all([
      catalog || api('catalog'),
      api('health').catch(() => null),
    ])
    if (n !== screen) return
    Object.assign(state, {
      accounts: inventory.accounts,
      agents: inventory.agents,
      scenarios: inventory.scenarios,
      demo: inventory.demo,
      health: healthData,
      count: inventory.draft_count,
    })
    if (!state.accounts.some((a) => a.id === state.aid)) state.aid = state.accounts[0]?.id || 0
    const html = await content(cur, n)
    if (n !== screen) return
    $('#view').innerHTML = html
    const reuse = state.reuseSuite
    state.reuseSuite = null
    if (
      cur === 'sim' &&
      reuse?.aid === state.aid &&
      state.config.suites.some((s) => s.id === Number(reuse.id))
    ) {
      $('#suite').value = reuse.id
      policyChange($('#suite'))
    }
    if (state.restore && $('#source')) {
      $('#source').value = state.restore
      policyChange($('#source'))
      state.restore = null
    }
    navigation()
    drawChart()
    if (cur === 'compare') watch()
  } catch (e) {
    if (screen === n)
      $('#view').innerHTML = box(
        'Не удалось загрузить раздел',
        `<div class="stack"><p>${h(e.message)}</p><div>${btn('refresh', 'Попробовать снова', 'refresh-cw')}</div></div>`,
      )
  }
}
async function handle(act, v, el) {
  if (act === 'logout') {
    setKey('')
    location.reload()
    return
  }
  if (act === 'menu') {
    document.body.classList.toggle('menu-open')
    return
  }
  if (act === 'close') return modal.close()
  if (act === 'search') return search()
  if (act === 'notifications')
    return show('Уведомления', notices(state.health) + link('health', 'Состояние системы'))
  if (act === 'refresh') return refresh()
  if (act === 'scope') {
    state.scope = v
    $('#view').innerHTML = budget(state.ledger)
    return
  }
  if (act === 'group') {
    state.statsGroup = v
    $('#view').innerHTML = analytics(state.data)
    drawChart()
    return
  }
  if (act === 'days' || act === 'period' || act === 'kind' || act === 'page' || act === 'history') {
    if (act === 'days') state.days = Number(v)
    if (act === 'period') state.period = v
    if (act === 'kind') {
      state.draftKind = v
      state.page = 0
    }
    if (act === 'page') state.page = Number(v)
    if (act === 'history') state.logPage = Number(v)
    return refresh()
  }
  if (['draft', 'pick', 'approve', 'edit', 'reject', 'regenerate', 'moderate'].includes(act))
    return draftAction(act, v, refresh)
  if (['limit', 'saveBudget'].includes(act)) return editBudget(act, v, refresh)
  if (['runCompare', 'newCompare'].includes(act)) return compareAction(act, refresh)
  return policyAction(act, v, el, refresh)
}
document.addEventListener('click', async (e) => {
  if (e.target.closest('a')) {
    document.body.classList.remove('menu-open')
    modal.close()
    return
  }
  const el = e.target.closest('[data-act]')
  if (!el || el.disabled) return
  const [act, v] = el.dataset.act.split(':')
  el.disabled = true
  try {
    await handle(act, v, el)
  } catch (e) {
    notify(e.message, true)
  } finally {
    el.disabled = false
  }
})
document.addEventListener('change', (e) => {
  const el = e.target
  if (['aid', 'draftAccount', 'reportAccount'].includes(el.id)) {
    state[el.id === 'reportAccount' ? 'reportId' : el.id] = Number(el.value)
    state.page = state.logPage = 0
    refresh()
  }
  if (['left', 'right', 'prompt'].includes(el.id)) resetConsent()
  policyChange(el)
})
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') document.body.classList.remove('menu-open')
  if (
    (e.ctrlKey || e.metaKey) &&
    e.key.toLowerCase() === 'k' &&
    !$('#workspace').hidden &&
    !modal.open
  ) {
    e.preventDefault()
    search()
  }
})
window.addEventListener('hashchange', () => {
  window.scrollTo(0, 0)
  refresh()
})
window.addEventListener('resize', drawChart)
window.addEventListener('pagehide', () => {
  setKey('')
  $('#secret').value = ''
  $('#workspace').hidden = true
})
window.addEventListener('pageshow', (e) => {
  if (e.persisted) location.reload()
})
$('#login').onsubmit = async (e) => {
  e.preventDefault()
  const submit = $('button', e.target)
  if (submit.disabled) return
  submit.disabled = true
  $('#autherror').textContent = ''
  setKey($('#secret').value.trim())
  $('#secret').value = ''
  try {
    const catalog = await api('catalog')
    $('#auth').hidden = true
    $('#workspace').hidden = false
    await refresh(catalog)
  } catch (e) {
    setKey('')
    $('#autherror').textContent = e.message
  } finally {
    submit.disabled = false
  }
}
