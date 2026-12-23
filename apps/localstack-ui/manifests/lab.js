// The stock Route 53 view lists hosted zones. Keep its navigation and add
// an editor only while the user is on this service's resource page.
const host = document.createElement('section')
host.setAttribute('aria-label', 'Route 53 lab')
const root = host.attachShadow({ mode: 'open' })
root.innerHTML = `
<style>
  :host { display:block; margin:0 0 24px; font:14px/1.5 system-ui,sans-serif; color:inherit;
    --line:#b6bec9; --blue:#006ce0; --bg:#fff; --text:#101828; --red:#ba2015 }
  :host(.dark) { --line:#596675; --blue:#75baff; --bg:#192534; --text:#f1f5f9; --red:#ff9d91 }
  * { box-sizing:border-box }
  article { border:1px solid var(--line); border-radius:16px; background:var(--bg); color:var(--text);
    padding:18px 22px; box-shadow:0 2px 4px #0001 }
  header, .actions { display:flex; align-items:center; gap:10px; flex-wrap:wrap }
  header { justify-content:space-between }
  h2 { margin:0; font-size:20px }
  p { margin:5px 0 12px }
  button,input,select,textarea { font:inherit; color:inherit; background:var(--bg); border:1px solid var(--line); padding:6px 10px; border-radius:7px }
  button { cursor:pointer; border:2px solid currentColor; border-radius:19px; padding:4px 14px; font-weight:600; color:var(--blue) }
  button:hover { background:#1684fc15 }
  button:disabled { opacity:.5; cursor:default }
  .primary { background:#0769cb; border-color:#0769cb; color:white }
  .primary:hover { background:#014d99 }
  .remove, [role=alert] { color:var(--red) }
  form { margin:16px 0; padding:14px; border:1px solid var(--line); border-radius:12px }
  .fields { display:grid; grid-template-columns: minmax(140px,2fr) 100px 110px; gap:12px }
  label { font-weight:600; display:block; margin-bottom:10px }
  input,select,textarea { margin-top:4px; width:100%; display:block; font-weight:400 }
  textarea { resize:vertical }
  small { font-size:13px; font-weight:400 }
  .scroll { overflow:auto }
  table { width:100%; text-align:left; border-collapse:collapse }
  th,td { padding:10px 8px; border-bottom:1px solid var(--line); vertical-align:middle }
  td { white-space:pre-line; overflow-wrap:anywhere }
  td:first-child { min-width:155px; font-weight:600 }
  td:last-child { width:200px; min-width:200px }
  output { display:block; margin:6px 0 }
  @media (max-width:620px) { .fields { grid-template-columns:1fr } article { padding:12px } }
</style>
<article>
  <header><h2>DNS records · <span id="zone">Route 53</span></h2>
    <div class="actions"><button id="reload">Refresh records</button><button class="primary" id="new" disabled>Create record</button></div>
  </header>
  <p>Only this home lab is writable. Records reset when LocalStack restarts. DNS updates take a few seconds plus the previous TTL.</p>
  <form hidden>
    <div class="fields">
      <label>Name <small id="suffix"></small><input name="name" required maxlength="235" placeholder="api" autocomplete="off"></label>
      <label>Type<select name="type"><option>A</option><option>AAAA</option><option>CNAME</option><option>TXT</option></select></label>
      <label>TTL (sec)<input name="ttl" type="number" min="10" max="3600" value="30" required></label>
    </div>
    <label>Values <small id="hint"></small><textarea name="values" rows="2" required maxlength="1800"></textarea></label>
    <div class="actions"><button type="submit" class="primary">Save record</button><button type="button" id="cancel">Cancel</button></div>
  </form>
  <output aria-live="polite"></output>
  <div class="scroll"><table aria-label="Lab DNS records"><thead><tr><th>Name</th><th>Type</th><th>TTL</th><th>Values</th><th>Actions</th></tr></thead><tbody></tbody></table></div>
</article>`

const $ = selector => root.querySelector(selector)
const form = $('form')
const fields = form.elements
const hints = {
  A: '192.168.99.1–254, one address per line',
  AAAA: 'Private IPv6 (fc00::/7), one address per line',
  CNAME: 'Another name in this zone, e.g. demo',
  TXT: 'Plain text without quotes, one value per line',
}
let editing = null
let zone = ''
let busy = false
function hint() { $('#hint').textContent = hints[fields.type.value] }
function edit(item) {
  editing = item
  fields.name.value = item?.name ?? ''
  fields.type.value = item?.type ?? 'A'
  fields.ttl.value = item?.ttl ?? 30
  fields.values.value = item?.values.join('\n') ?? ''
  fields.name.disabled = fields.type.disabled = Boolean(item)
  form.hidden = false
  hint()
  ;(item ? fields.values : fields.name).focus()
}
function draw(data) {
  zone = data.zone.slice(0,-1)
  $('#zone').textContent = zone
  $('#suffix').textContent = '.' + zone
  const tbody = $('tbody')
  tbody.replaceChildren()
  for (const item of data.records) {
    const tr = tbody.insertRow()
    for (const value of [item.name + '.' + zone, item.type, item.ttl, item.values.join('\n')]) {
      tr.insertCell().textContent = value
    }
    const cell = tr.insertCell()
    const actions = document.createElement('div')
    actions.className = 'actions'
    cell.append(actions)
    for (const action of ['Edit', 'Delete']) {
      const button = document.createElement('button')
      button.textContent = action
      if (action === 'Delete') button.className = 'remove'
      button.onclick = () => {
        if (action === 'Edit') edit(item)
        else if (confirm('Delete ' + item.type + ' ' + item.name + '.' + zone + '?')) {
          refresh({action:'DELETE', record:item, previous:item})
        }
      }
      actions.append(button)
    }
  }
}
async function refresh(change) {
  if (busy) return
  busy = true
  const status = $('output')
  status.setAttribute('role', 'status')
  status.textContent = change ? 'Saving…' : 'Loading records…'
  const buttons = root.querySelectorAll('button')
  buttons.forEach(b => b.disabled = true)
  try {
    const response = await fetch('/api/lab/records', change ? {
      method:'POST', headers:{'Content-Type':'application/json','X-Lab-Request':'change'},
      body:JSON.stringify(change),
    } : {})
    if (response.redirected || !response.headers.get('content-type')?.includes('application/json')) {
      throw Error('Refresh this page to sign in again.')
    }
    const data = await response.json()
    if (!response.ok) throw Error(data.detail)
    draw(data)
    form.hidden = true
    status.textContent = change ? 'Saved to Route 53.' : data.records.length ? '' : 'No editable records yet.'
  } catch (err) {
    status.setAttribute('role', 'alert')
    status.textContent = err.message
  } finally {
    busy = false
    buttons.forEach(b => b.disabled = false)
    $('#new').disabled = !zone
  }
}
fields.type.onchange = hint
$('#reload').onclick = () => refresh()
$('#new').onclick = () => edit(null)
$('#cancel').onclick = () => { form.hidden = true }
form.onsubmit = event => {
  event.preventDefault()
  const record = {name:fields.name.value.trim(),type:fields.type.value,
    ttl:Number(fields.ttl.value),values:fields.values.value.trim().split(/\r?\n/)}
  refresh({action:editing ? 'UPDATE' : 'CREATE', record, previous:editing})
}

function mount() {
  // Cloudscape uses main as the grid for navigation, gutters and content.
  const content = document.querySelector('main h1')?.closest('main > div')
  if (location.pathname !== '/resources/route53' || !content) {
    host.remove()
    return
  }
  host.classList.toggle('dark', document.documentElement.classList.contains('dark'))
  if (!content.contains(host)) {
    content.prepend(host)
    refresh()
  }
}
new MutationObserver(mount).observe(document.body, {subtree:true,childList:true})
new MutationObserver(mount).observe(document.documentElement, {attributes:true,attributeFilter:['class']})
mount()
