import {
  $,
  h,
  ic,
  state,
  avatar,
  draftTypes,
  accountName,
  accountOptions,
  stamp,
  pill,
  head,
  box,
  tabbar,
  btn,
  sq,
  empty,
  show,
  ask,
  api,
  notify,
  modal,
} from './common.js'

const statuses = {
  pending: 'На проверке',
  queued: 'В очереди',
  regenerating: 'Новый вариант',
  sending: 'Доставка',
  uncertain: 'Проверить отправку',
}
const accountFilter = () =>
  `<select id="draftAccount" aria-label="Аккаунт"><option value="0">Все аккаунты</option>${accountOptions(state.draftAccount)}</select>`
const status = (d) =>
  pill(
    statuses[d.status],
    d.status === 'pending' ? 'warn' : d.status === 'uncertain' ? 'bad' : 'purple',
  )
export const pager = (act, page, more) =>
  page || more
    ? `<div class="pager">${page ? sq(act + ':' + (page - 1), 'chevron-left', 'Назад') : ''} Страница ${page + 1} ${more ? sq(act + ':' + (page + 1), 'chevron-right', 'Далее') : ''}</div>`
    : ''
function detail(d) {
  const actions =
    d.status === 'pending'
      ? btn('approve', 'Отправить', 'send', 'primary') +
        btn('edit', 'Изменить', 'pencil-line') +
        btn('regenerate', 'Другой вариант', 'sparkles')
      : ''
  return box(
    'Проверка ответа',
    `<div class="stack">
    <div class="row">${avatar(accountName(d.account_id), d.account_id)}<div class="grow"><b>${h(accountName(d.account_id))}</b><div class="caption">${draftTypes[d.kind]} · ID ${h(d.peer_id)} · № ${h(d.reply_to || d.message_id)}</div></div></div>
    <div class="paper stack">
      <div class="bubble"><div class="caption">${d.kind === 'channel' ? 'Публикация' : 'Входящее сообщение'}</div><div class="pre">${h(d.source || 'Без текста')}</div></div>
      <div class="bubble mine"><div class="caption">Черновик · версия ${d.version}</div><div class="pre">${h(d.text)}</div></div>
    </div>
    ${d.error ? `<div class="info warn">${h(d.error)}</div>` : ''}
    ${d.status === 'uncertain' ? '<p class="dangerText">Проверьте доставку в Telegram. Повторная отправка заблокирована.</p>' : ''}
    <div class="row muted">${ic('clock-3')}Действует до ${stamp(d.expires_at)}</div>
    <div class="buttons">${actions}${['pending', 'uncertain'].includes(d.status) ? btn('reject', d.status === 'pending' ? 'Отклонить' : 'Закрыть', 'x', 'risk') : btn('refresh', 'Проверить статус', 'refresh-cw')}</div>
  </div>`,
    status(d),
  )
}
export function drafts(data) {
  const active = data.items.find((d) => d.id === state.draftId) || data.items[0]
  state.selected = active
  state.page = data.page
  const filter = tabbar(
    'kind',
    { '': 'Все', chat: 'Чаты', trigger: 'Триггеры', channel: 'Каналы' },
    state.draftKind,
  )
  const rows = data.items
    .map(
      (d) => `<button class="choice ${d.id === active.id ? 'selected' : ''}" data-act="pick:${d.id}">
     <div class="row">${avatar(accountName(d.account_id), d.account_id)}<div class="grow"><b class="trim">${h(accountName(d.account_id))}</b><small>${draftTypes[d.kind]} · ${stamp(d.created_at)}</small></div>${ic('chevron-right')}</div>
     <p class="trim">${h(d.text || statuses[d.status])}</p></button>`,
    )
    .join('')
  return (
    head('Черновики', 'Проверьте сообщение и адресата перед отправкой', accountFilter() + filter) +
    (active
      ? `<div class="grid inbox">${box('В очереди · ' + data.total, `<div class="choices">${rows}</div>` + pager('page', data.page, data.total > (data.page + 1) * data.page_size))}<div id="draftDetail">${detail(active)}</div></div>`
      : box('Очередь', empty('Нет черновиков по выбранным фильтрам', 'check-check')))
  )
}
export async function draftAction(action, value, refresh) {
  if (action === 'draft') {
    Object.assign(state, { draftAccount: 0, page: 0, draftKind: '', draftId: Number(value) })
    location.hash = 'drafts'
    return
  }
  if (action === 'pick') {
    state.draftId = Number(value)
    $('#view').innerHTML = drafts(state.inbox)
    if (innerWidth <= 790) $('#draftDetail').scrollIntoView({ block: 'start' })
    return
  }
  const d = state.selected
  if (!d) return
  const destination = `${accountName(d.account_id)} → ${d.peer_id} · сообщение № ${d.reply_to || d.message_id}`
  if (action === 'edit') {
    show(
      'Изменить ответ',
      `<label>Текст черновика<textarea id="editText" maxlength="4096" rows="7">${h(d.text)}</textarea></label><div class="buttons">${btn('close', 'Отмена')}${btn('moderate:edit', 'Сохранить', 'save', 'primary')}</div>`,
      true,
    )
    return
  }
  if (action === 'approve')
    ask(
      'Подтвердите отправку',
      destination + '\n\n' + d.text,
      'moderate:approve',
      'Отправить в Telegram',
    )
  if (action === 'reject')
    ask('Убрать черновик из очереди?', destination, 'moderate:reject', 'Убрать', true)
  if (action === 'regenerate')
    ask(
      'Создать другой вариант?',
      destination + '\n\nИИ заменит текст черновика. Возможны расходы по тарифу агента.',
      'moderate:regenerate',
      'Создать вариант',
    )
  if (action === 'moderate') {
    const text = value === 'edit' ? $('#editText').value.trim() : undefined
    if (text === '') throw Error('Добавьте текст ответа.')
    await api('drafts/' + d.id, { version: d.version, action: value, text, confirm: true })
    state.draftId = d.id
    modal.close()
    notify(
      {
        approve: 'Передано воркеру для проверки и отправки',
        reject: 'Черновик убран',
        regenerate: 'Генерация поставлена в очередь',
        edit: 'Изменения сохранены',
      }[value],
    )
    await refresh()
  }
}
