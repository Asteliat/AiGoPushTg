import {
  $,
  h,
  ic,
  state,
  avatar,
  agentName,
  pill,
  head,
  box,
  btn,
  empty,
  option,
  loading,
  api,
} from './common.js'

const titles = { delivery: 'Доставка заказа', booking: 'Бронирование', refund: 'Возврат товара' }
let job = '',
  nonce = '',
  timer
const available = () => state.agents.filter((a) => a.enabled)
const selectAgent = (id, initial) =>
  `<label>Агент ${id === 'left' ? 'А' : 'Б'}<select id="${id}">${available()
    .map((a) => option(a.id, agentName(a.id) + ' · ' + a.model, initial))
    .join('')}</select></label>`
export function compare() {
  const agents = available()
  const intro = head('Сравнение агентов', 'Два ответа на один вымышленный вопрос')
  if (agents.length < 2)
    return intro + box('Агенты', empty('Включите двух агентов в Telegram', 'bot-message-square'))
  if (job) return intro + `<div id="result">${loading}</div>`
  return (
    intro +
    `<div class="stack">${box(
      'Выберите агентов',
      `<div class="stack"><div class="grid equal">${selectAgent('left', agents[0].id)}${selectAgent('right', agents[1].id)}</div>
   <label>Сценарий<select id="prompt">${Object.keys(state.scenarios)
     .map((k) => option(k, titles[k] || k))
     .join('')}</select></label>
   <div class="paper row">${ic('message-square-text')}<b id="question">${h(Object.values(state.scenarios)[0])}</b></div>
   <label class="check"><input id="consent" type="checkbox">Подтверждаю два запроса к ИИ и возможные расходы, включая повторные попытки при сбое провайдера.</label>
   <div class="buttons">${btn('runCompare', 'Сравнить ответы', 'sparkles', 'primary')}</div></div>`,
      pill('Платный запрос', 'warn'),
    )}
   <p class="small">Ответы не публикуются в Telegram. Результат хранится в Redis пять минут. Расход учитывается в общем бюджете и в лимитах агентов.</p></div>`
  )
}
export function resetConsent() {
  nonce = ''
  $('#consent').checked = false
  $('#question').textContent = state.scenarios[$('#prompt').value]
}
export async function compareAction(action, refresh) {
  if (action === 'newCompare') {
    job = nonce = ''
    return refresh()
  }
  const paid_consent = $('#consent').checked,
    left_id = Number($('#left').value),
    right_id = Number($('#right').value)
  if (left_id === right_id) throw Error('Выберите разных агентов.')
  if (!paid_consent) throw Error('Подтвердите возможные расходы.')
  if (!crypto.randomUUID) throw Error('Откройте панель по HTTPS или на localhost.')
  nonce ||= crypto.randomUUID()
  const data = await api('compare', {
    left_id,
    right_id,
    scenario: $('#prompt').value,
    paid_consent,
    request_id: nonce,
  })
  job = data.job_id
  if (state.current === 'compare') await refresh()
}
export async function watch() {
  clearTimeout(timer)
  const node = $('#result')
  if (state.current !== 'compare' || !job || !node) return
  try {
    const data = await api('compare/' + job)
    if (!node.isConnected) return
    if (['queued', 'running'].includes(data.status)) {
      node.innerHTML = loading.replace(
        'Загружаем данные…',
        data.status === 'queued' ? 'Ожидаем свободного воркера…' : 'Агенты готовят ответы…',
      )
      timer = setTimeout(watch, 1800)
      return
    }
    const result = data.results
      .map((r, i) => {
        const name = agentName(r.agent_id),
          model = state.agents.find((a) => a.id === r.agent_id)?.model
        return `<section class="box stack"><div class="row">${avatar(name, r.agent_id)}<div class="grow"><h2>${h(name)}</h2><small>${h(model)}</small></div>${pill((r.elapsed_ms / 1000).toLocaleString('ru-RU') + ' с', i ? 'purple' : '')}</div><div class="paper pre ${i ? 'after' : ''}">${h(r.error || r.text)}</div></section>`
      })
      .join('')
    node.innerHTML = `<div class="stack"><div class="box hero"><div class="orb"></div><div><div class="caption">${h(titles[data.scenario])}</div><h2 class="question">${h(state.scenarios[data.scenario])}</h2></div></div>
     ${data.error ? `<div class="info bad">${h(data.error)}</div>` : `<div class="grid equal">${result}</div>`}
     <div class="split wrap"><small>Ответы доступны 5 минут · без отправки в Telegram</small>${btn('newCompare', 'Новое сравнение', 'git-compare-arrows', 'primary')}</div></div>`
  } catch (e) {
    node.innerHTML = `<div class="stack"><div class="info warn">${h(e.message)}</div><div class="buttons">${btn('refresh', 'Проверить ещё раз', 'refresh-cw')}${btn('newCompare', 'К выбору агентов')}</div></div>`
  }
}
