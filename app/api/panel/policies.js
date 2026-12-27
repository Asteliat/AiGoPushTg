import {
  $,
  $$,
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
  btn,
  sq,
  empty,
  show,
  ask,
  api,
  notify,
  modal,
  option,
  subpage,
  table,
} from './common.js'
import { pager } from './inbox.js'

const modes = { manual: 'Ручной', automatic: 'Автоматический' }
const insufficient = {
  wait: 'Ждать',
  skip: 'Пропустить',
  skip_empty: 'Пропустить пустые',
  off: 'Выключено',
  off_wait: 'Выключено · ждать',
  off_skip: 'Выключено · пропуск',
  off_empty: 'Выключено · пустые',
}
const names = {
  reply_mode: 'Ответы в чатах',
  channel_reply_mode: 'Комментарии',
  channel_chat_replies_enabled: 'Ответы в обсуждениях',
  channel_reply_probability: 'Вероятность, %',
  reply_cooldown_seconds_override: 'Пауза в чатах, с',
  channel_reply_cooldown_seconds: 'Пауза в канале, с',
  channel_wait_seconds: 'Ожидание, с',
  channel_min_comments: 'Мин. комментариев',
  channel_insufficient_action: 'Если мало комментариев',
  schedule: 'Расписание',
}
const days = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс']
const label = (v) =>
  v == null
    ? 'По умолчанию'
    : typeof v === 'object'
      ? `${v.days.map((i) => days[i]).join(', ')} · ${v.start}–${v.end} · ${v.timezone}`
      : typeof v === 'boolean'
        ? v
          ? 'Да'
          : 'Нет'
        : modes[v] || insufficient[v] || String(v)
export const accountPath = () => `accounts/${state.aid}`
export function accounts() {
  const rows = state.accounts.map((a) => [
    `<span class="row">${avatar(accountName(a.id), a.id)}<b>${h(accountName(a.id))}</b></span>`,
    !a.enabled || a.manual_pause
      ? pill('Пауза', 'dim')
      : a.connection_status === 'connected'
        ? pill('В сети')
        : pill('Нет связи', 'warn'),
    a.ai_enabled ? h(agentName(a.ai_agent_id)) : 'ИИ выключен',
    h(modes[a.reply_mode]),
    btn('policy:' + a.id, 'Настройки', 'settings-2'),
    sq('log:' + a.id, 'history', 'Почему не ответил?'),
  ])
  return (
    head('Аккаунты', 'Правила ответов, расписание и история решений') +
    box(
      'Все аккаунты · ' + rows.length,
      rows.length
        ? table(['Аккаунт', 'Статус', 'Агент', 'Режим', '', ''], rows)
        : empty('Добавьте аккаунт в Telegram', 'users-round'),
    )
  )
}
const titleLink = () => subpage('aid', state.aid)
export function journal(data) {
  return (
    head('Почему не ответил?', 'Последние решения по выбранному аккаунту', titleLink()) +
    box(
      accountName(state.aid),
      `<div class="paper pre">${h(data.message)}</div>` +
        pager('history', state.logPage || 0, data.more),
      btn('policy:' + state.aid, 'Правила', 'settings-2'),
    )
  )
}
const checked = (value) => (value ? 'checked' : '')
const options = (items, current) =>
  Object.entries(items)
    .map(([v, t]) => option(v, t, current))
    .join('')
function fields(s) {
  const select = (k, items) =>
    `<label>${names[k]}<select name="${k}">${options(items, s[k])}</select></label>`
  const numeric = (key, max = 2147483647, min = 0) =>
    `<label>${names[key]}<input type="number" min="${min}" max="${max}" name="${key}" value="${h(s[key])}" ${key.endsWith('_override') ? 'placeholder="Общая"' : 'required'}></label>`
  return `<div class="stack"><div class="grid equal">
    ${select('reply_mode', modes)}${numeric('reply_cooldown_seconds_override')}
    ${select('channel_reply_mode', modes)}${numeric('channel_reply_probability', 100)}
    ${numeric('channel_reply_cooldown_seconds')}${numeric('channel_wait_seconds')}
    ${numeric('channel_min_comments', 10, 1)}${select('channel_insufficient_action', insufficient)}
    </div><label class="check"><input type="checkbox" name="channel_chat_replies_enabled" ${checked(s.channel_chat_replies_enabled)}>Ответы в обсуждениях</label></div>`
}
function schedule(s) {
  const schedule = s || {
    days: [0, 1, 2, 3, 4],
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC',
    start: '09:00',
    end: '18:00',
  }
  return `<div class="stack"><label class="check"><input type="checkbox" id="useSchedule" ${checked(s)}>Ограничить время ответов</label>
   <div id="schedule" class="stack" ${s ? '' : 'hidden'}>
    <label>Часовой пояс IANA<input id="zone" maxlength="80" value="${h(schedule.timezone)}" placeholder="Europe/Moscow"></label>
    <div class="days">${days.map((v, i) => `<label><input type="checkbox" name="weekday" value="${i}" ${checked(schedule.days.includes(i))}><span>${v}</span></label>`).join('')}</div>
    <div class="grid equal compact"><label>Начало<input type="time" id="start" value="${h(schedule.start)}"></label><label>Конец<input type="time" id="end" value="${h(schedule.end)}"></label></div>
    <small>День недели относится к началу смены. При одинаковом времени смена длится сутки.</small>
   </div></div>`
}
const kinds = { private: 'Личное сообщение', chat: 'Чат', channel: 'Пост канала' }
function scenario(data) {
  const targets = Object.keys(kinds)
    .map((key) =>
      key === 'private'
        ? option('private:0', kinds.private)
        : data[key + 's']
            .map((b) =>
              option(
                key + ':' + b.id,
                (key === 'chat' ? (b.private ? 'Личный чат' : 'Группа') : 'Канал') +
                  ' · ' +
                  (b.title || b.id) +
                  (b.enabled ? '' : ' (выкл.)'),
              ),
            )
            .join(''),
    )
    .join('')
  return `<div class="paper stack testcase">
    <div class="row"><input aria-label="Название примера" class="caseName" placeholder="Название примера" maxlength="60">${sq('removeCase', 'x', 'Убрать пример', 'small naked')}</div>
    <select aria-label="Адресат" class="target">${targets}</select>
    <textarea aria-label="Вымышленное сообщение" class="incoming" maxlength="4096" rows="3" placeholder="Например, можно перенести доставку на завтра?"></textarea>
    <label hidden class="check"><input type="checkbox" class="reply">Это ответ на моё сообщение</label>
    <label>Время по UTC · необязательно<input class="moment" type="datetime-local"></label>
  </div>`
}
function examples(data) {
  const suites = `<select id="suite" aria-label="Набор примеров"><option value="">Новые примеры</option>${data.suites.map((s) => option(s.id, s.name + ' · ' + s.count)).join('')}</select>`
  return `<div class="stack"><div class="row">${suites}<span id="deleteSuite" hidden>${sq('deleteSuite', 'trash-2', 'Удалить набор')}</span></div>
   <div id="cases" class="stack">${scenario(data)}</div>
   <div class="buttons" id="caseBtns">${btn('addCase', 'Пример', 'plus')}${btn('saveSuite', 'Сохранить набор', 'save')}</div>
   <div class="info">Примеры не отправляются в Telegram или ИИ. Проверяются правила и наличие ключа. Фактический бюджет и доступность модели определятся при запросе.</div>
   ${btn('simulate', 'Сравнить до и после', 'circle-play', 'primary')}</div>`
}
export function policy(data, sim) {
  const choices = `<div class="row"><select id="source" aria-label="Источник настроек">
   <option value="">Изменить вручную</option>
   <optgroup label="Общие шаблоны">${data.templates.map((t) => option('template_id:' + t.id, t.name)).join('')}</optgroup>
   <optgroup label="Предыдущие версии">${data.versions.map((v) => option('version_id:' + v.id, '№ ' + v.id + ' · ' + stamp(v.created_at))).join('')}</optgroup></select><span id="deleteTemplate" hidden>${sq('deleteTemplate', 'trash-2', 'Удалить шаблон')}</span></div>`
  const active = data.settings.schedule
    ? data.schedule_open
      ? pill('Окно открыто')
      : pill('Вне окна', 'warn')
    : pill('Без ограничений', 'dim')
  return (
    head(
      sim ? 'Симулятор' : 'Настройки аккаунта',
      sim
        ? 'Сравните решения на вымышленных сообщениях'
        : 'Правила ответов, общие шаблоны и возврат к прошлой версии',
      titleLink(),
    ) +
    `<div class="grid tools"><div class="stack"><section class="box stack">
    <div class="split"><h2>Правила ответов</h2>${btn('saveTemplate', 'Шаблон', 'save')}</div>${choices}
    <form id="fields">${fields(data.settings)}</form><div id="locked" class="info" hidden>Значения выбранного шаблона или версии будут показаны при сравнении. Настройки пока не меняются.</div></section>
    <div id="scheduleBox">${box('Расписание', schedule(data.settings.schedule), active)}</div>
    ${sim ? '' : btn('preview', 'Просмотреть изменения', 'eye', 'primary')}</div>
    <div class="stack">${sim ? box('Примеры', examples(data), pill('Без затрат', 'purple')) : box('Проверка', `<div class="stack"><b>${h(accountName(state.aid))}</b><p>Чтобы вернуть прежние настройки, выберите версию в списке правил. Перед сохранением проверьте разницу.</p>${btn('toSim', 'Открыть в симуляторе', 'flask-conical')}${btn('log:' + state.aid, 'Почему не ответил?', 'history')}</div>`)}</div>
   </div>`
  )
}
export function policyChange(el) {
  if (el.id === 'source') {
    $('#fields').hidden = $('#scheduleBox').hidden = !!el.value
    $('#locked').hidden = !el.value
    $('#deleteTemplate').hidden = !el.value.startsWith('template_id:')
  }
  if (el.id === 'useSchedule') $('#schedule').hidden = !el.checked
  if (el.id === 'suite') {
    $('#cases').hidden = $('#caseBtns').hidden = !!el.value
    $('#deleteSuite').hidden = !el.value
  }
  if (el.matches('.target')) {
    const root = el.closest('.testcase'),
      [type, id] = el.value.split(':')
    $('.incoming', root).hidden = type === 'channel'
    $('.check', root).hidden =
      type !== 'chat' || state.config.chats.find((b) => b.id === Number(id))?.private
  }
}
function candidate() {
  const [key, id] = $('#source').value.split(':')
  if (key) return { [key]: Number(id) }
  if (!$('#fields').reportValidity()) throw Error('Проверьте значения настроек.')
  const controls = $('#fields').elements
  const patch = {}
  for (const name of Object.keys(names)) {
    const c = controls[name]
    if (c)
      patch[name] =
        c.type === 'checkbox'
          ? c.checked
          : c.type === 'number'
            ? c.value === ''
              ? null
              : Number(c.value)
            : c.value
  }
  patch.schedule = $('#useSchedule').checked
    ? {
        days: $$('[name=weekday]:checked').map((el) => Number(el.value)),
        timezone: $('#zone').value.trim(),
        start: $('#start').value,
        end: $('#end').value,
      }
    : null
  return { patch }
}
function cases() {
  const list = $$('.testcase')
  if (!list.length) throw Error('Добавьте пример или выберите набор.')
  return list.map((c, i) => {
    const [kind, binding] = $('.target', c).value.split(':'),
      moment = $('.moment', c).value
    const incoming = kind === 'channel' ? '' : $('.incoming', c).value.trim()
    if (kind !== 'channel' && !incoming) {
      $('.incoming', c).focus()
      throw Error('Введите вымышленное сообщение для примера №' + (i + 1) + ' или выберите набор.')
    }
    return {
      name: $('.caseName', c).value.trim() || 'Пример ' + (i + 1),
      kind,
      binding_id: Number(binding),
      incoming,
      reply_to_me: !$('.check', c).hidden && $('.reply', c).checked,
      at: moment ? moment + 'Z' : null,
    }
  })
}

function diff(data) {
  const keys = Object.keys(data.changes)
  return keys.length
    ? table(
        ['Параметр', 'Сейчас', 'После'],
        keys.map((k) => [
          h(names[k] || k),
          ...data.changes[k].map((v) => h(k === 'schedule' && v === null ? 'Круглосуточно' : label(v))),
        ]),
      )
    : '<div class="info">В правилах нет изменений.</div>'
}
function comparison(data) {
  return `<div class="stack">${data.results.map((r) => `<h3>${h(r.name)}</h3><div class="grid equal"><div class="paper"><div class="caption">Сейчас</div><div class="pre">${h(r.before)}</div></div><div class="paper after"><div class="caption">После изменения</div><div class="pre">${h(r.after)}</div></div></div>`).join('')}</div>`
}
const named = (title, desc, action) =>
  show(
    title,
    `<p>${h(desc)}</p><label>Название<input id="name" maxlength="60" autocomplete="off"></label>${action === 'createSuite' ? '<label class="check"><input type="checkbox" id="fiction">Примеры вымышлены. Разрешаю сохранить их в базе.</label>' : ''}<div class="buttons">${btn('close', 'Отмена')}${btn(action, 'Сохранить', 'save', 'primary')}</div>`,
  )
export async function policyAction(act, value, el, refresh) {
  const url = accountPath()
  if (act === 'policy' || act === 'log') {
    state.aid = Number(value)
    state.logPage = 0
    location.hash = act === 'policy' ? 'settings' : 'journal'
    return
  }
  if (act === 'toSim') {
    state.candidate = { ...candidate(), revision: state.config.revision }
    location.hash = 'sim'
    return
  }
  if (act === 'removeCase') return el.closest('.testcase').remove()
  if (act === 'addCase') {
    if ($$('.testcase').length >= 20) throw Error('Максимум 20 примеров в одном наборе.')
    $('#cases').insertAdjacentHTML('beforeend', scenario(state.config))
    return $$('.caseName').at(-1).focus()
  }
  if (act === 'saveTemplate')
    return named(
      'Сохранить общий шаблон',
      'Сохранятся действующие настройки аккаунта «' +
        accountName(state.aid) +
        '». Изменения в форме не учитываются.',
      'createTemplate',
    )
  if (act === 'saveSuite') {
    cases()
    return named(
      'Сохранить набор',
      'Набор будет доступен для этого аккаунта. Удалите все персональные данные.',
      'createSuite',
    )
  }
  if (act === 'deleteSuite' || act === 'deleteTemplate') {
    const suite = act === 'deleteSuite',
      source = $(suite ? '#suite' : '#source')
    return ask(
      suite ? 'Удалить набор?' : 'Удалить общий шаблон?',
      source.selectedOptions[0].textContent,
      suite ? 'dropSuite' : 'dropTemplate',
      'Удалить',
      true,
    )
  }
  if (act === 'preview' || act === 'simulate') {
    const choice = candidate(),
      suite = Number($('#suite')?.value)
    const data = await api(url + '/preview', {
      ...choice,
      ...(act === 'preview' ? {} : suite ? { suite_id: suite } : { cases: cases() }),
    })
    if (!el.isConnected || url !== accountPath()) return
    if (data.revision !== state.config.revision)
      throw Error('Настройки изменились. Обновите страницу раздела и сравните ещё раз.')
    state.preview = data
    const changes = Object.keys(data.changes).length
    show(
      act === 'preview' ? 'Изменения правил' : 'Сравнение решений',
      `<div class="row">${avatar(accountName(state.aid), state.aid)}<b>${h(accountName(state.aid))}</b>${pill('Предпросмотр', 'purple')}</div>${diff(data)}${comparison(data)}<div class="buttons">${btn('close', 'Назад к форме')}${changes ? btn('apply', 'Подтвердить изменения', 'check', 'primary') : ''}</div>`,
      true,
    )
    return
  }
  if (act === 'apply') {
    const { after, revision } = state.preview
    const suite = $('#suite')?.value
    await api(url + '/apply', { patch: after, revision, confirm: true })
    if (url !== accountPath() || !el.isConnected || !modal.open) return
    if (suite) state.reuseSuite = { aid: state.aid, id: suite }
    modal.close()
    notify('Настройки применены')
    return refresh()
  }
  if (
    act === 'dropSuite' ||
    act === 'createSuite' ||
    act === 'dropTemplate' ||
    act === 'createTemplate'
  ) {
    const saving = act.startsWith('create')
    const name = $('#name')?.value.trim()
    if (saving && !name) throw Error('Укажите название.')
    const selected = $('#source').value
    if (act === 'createTemplate') await api(url + '/templates', { name })
    if (act === 'createSuite') {
      if (!$('#fiction').checked) throw Error('Подтвердите сохранение вымышленных примеров.')
      await api(url + '/suites', { name, cases: cases(), confirm: true })
    }
    if (act === 'dropSuite') await api(url + '/suites/' + Number($('#suite').value), null, 'DELETE')
    if (act === 'dropTemplate') await api('templates/' + Number(selected.split(':')[1]), null, 'DELETE')
    modal.close()
    notify(saving ? 'Сохранено' : 'Удалено')
    const data = await api(url)
    if (data.revision !== state.config.revision) return refresh()
    const temp = document.createElement('template')
    temp.innerHTML = policy(data, state.current === 'sim')
    state.config = data
    for (const id of ['source', 'suite']) {
      const original = $('#' + id)
      if (!original) continue
      const old = original.value
      original.innerHTML = $('#' + id, temp.content).innerHTML
      original.value = old
      if (original.selectedIndex < 0) original.selectedIndex = 0
      policyChange(original)
    }
  }
}
