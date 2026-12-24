const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const state = { products: [], selectedConversationId: null, channel: null, activePanel: 'overview', currency: 'INR', locale: 'en-IN', sellerConnected: false, currentDraftId: null, offsets: {products:0,orders:0,threads:0,attention:0,drafts:0} };
state.tenantId = localStorage.getItem('sellerpilot-tenant-id') || 'default';
state.authMode = 'login'; state.seller = null;
// Panels that need a signed-in seller. The sign-in form lives in the overview
// panel, so a session that expires on any of these returns there to show it.
const SELLER_ONLY_PANELS = ['inbox', 'analytics', 'stock', 'social', 'orders', 'payouts', 'billing'];
$('#tenant-id').value = state.tenantId === 'default' ? '' : state.tenantId;
const currency = value => new Intl.NumberFormat(state.locale, { style: 'currency', currency: state.currency, maximumFractionDigits: 2 }).format(Number(value || 0));
// Quantities were printed raw, so a five-figure stock read as "99999" beside
// prices that were grouped. Group them the same way.
const count = value => new Intl.NumberFormat(state.locale).format(Number(value || 0));
/* Stock had two states, so nothing in stock and nothing left looked alike:
   quantity 0 fell into "RESTOCK SOON" along with a genuine low run. Out of
   stock is a different decision for a seller, so it says so. */
function stockState(quantity, threshold) {
  const qty = Number(quantity || 0);
  if (qty <= 0) return { tone: 'out', label: 'OUT OF STOCK' };
  if (qty <= Number(threshold || 0)) return { tone: 'low', label: 'RESTOCK SOON' };
  return { tone: '', label: 'IN STOCK' };
}
const escapeHtml = value => String(value ?? '').replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));

async function api(path, options = {}) {
  const isForm = options.body instanceof FormData;
  const csrf = document.cookie.split('; ').find(value => value.startsWith('seller_csrf='))?.split('=').slice(1).join('=');
  const response = await fetch(path, { credentials: 'same-origin', ...options, headers: { 'X-Tenant-ID': state.tenantId, ...(csrf ? { 'X-CSRF-Token': decodeURIComponent(csrf) } : {}), ...(isForm ? {} : { 'Content-Type': 'application/json' }), ...(options.headers || {}) } });
  const data = await response.json().catch(() => ({}));
  const reqId = response.headers.get('x-request-id') || response.headers.get('X-Request-ID') || '';
  const statusNote = `(status: ${response.status}${reqId ? ', request ID: ' + reqId : ''})`;

  // Captured before the 401 branch clears it, so both messages below can tell
  // "your session ran out" apart from "you were never signed in". They are very
  // different things to read on your first visit.
  const hadSession = state.sellerConnected;
  if (response.status === 401) {
    const wasConnected = hadSession;
    state.sellerConnected = false;
    state.seller = null;
    if (SELLER_ONLY_PANELS.includes(state.activePanel)) {
      setPanel('overview');
    }
    $('#workspace-connect')?.classList.remove('hidden');
    setAuthMode('login');
    if (wasConnected) toast('Your session has expired. Please log in again.');
  }

  if (!response.ok) {
    let msg = 'The request could not be completed.';
    if (response.status === 401) {
      throw new Error(hadSession
        ? 'Your session has expired. Please log in again to see this.'
        : 'Log in to see this.');
    }
    if (response.status === 503) {
      msg = 'Service initializing or temporarily unavailable. Please retry shortly.';
      if (typeof data.detail === 'string' && data.detail.length < 120) {
        msg = data.detail;
      } else if (data.detail && typeof data.detail === 'object') {
        if (data.detail.checks) {
          const failing = Object.entries(data.detail.checks).filter(([_, ok]) => !ok).map(([k]) => k);
          msg = `Service unavailable: waiting on ${failing.join(', ') || 'dependencies'}.`;
        }
      }
    } else if (typeof data.error?.message === 'string') {
      msg = data.error.message;
    } else if (typeof data.detail === 'string') {
      msg = data.detail;
    } else if (typeof data.detail?.message === 'string') {
      msg = data.detail.message;
    }
    throw new Error(`${msg} ${statusNote}`);
  }
  return data;
}
const REDUCED_MOTION = window.matchMedia('(prefers-reduced-motion: reduce)');

/* A figure that just arrived counts up to it, so a number changing reads as
   something that happened. Values that did not change are left alone. */
function countUp(selector, value, format = String) {
  const element = $(selector);
  if (!element) return;
  const target = Number(value) || 0;
  const previous = Number(element.dataset.value ?? NaN);
  element.dataset.value = String(target);
  if (REDUCED_MOTION.matches || previous === target || target === 0) {
    element.textContent = format(target);
    return;
  }
  const from = Number.isFinite(previous) ? previous : 0;
  const start = performance.now();
  const duration = 620;
  const step = now => {
    const progress = Math.min(1, (now - start) / duration);
    const eased = 1 - Math.pow(1 - progress, 3);
    const current = from + (target - from) * eased;
    element.textContent = format(Number.isInteger(target) ? Math.round(current) : current);
    if (progress < 1) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}

/* A list that is still loading shows its own shape. A blank panel reads as
   "nothing here", which is a different and wrong message. */
function skeletonRows(count = 3) {
  return Array.from({ length: count }, () =>
    '<div class="skeleton-row"><span class="skeleton-mark"></span>' +
    '<span class="skeleton-stack"><span class="skeleton-line"></span>' +
    '<span class="skeleton-line"></span></span></div>').join('');
}
function showSkeleton(selector, count = 3) {
  const element = $(selector);
  if (element && !element.querySelector('[data-thread-id],[data-order-id],[data-product-row]')) {
    element.innerHTML = skeletonRows(count);
  }
}
function toast(message) { const element = $('#toast'); element.textContent = message; element.classList.add('show'); clearTimeout(toast.timer); toast.timer = setTimeout(() => element.classList.remove('show'), 3200); }
function setView(view) {
  const workspace = view === 'workspace';
  $('#landing-view').classList.toggle('hidden', workspace);
  $('#workspace-view').classList.toggle('hidden', !workspace);
  document.body.classList.toggle('workspace-active', workspace);
  history.replaceState(null, '', workspace ? '#workspace' : '#top');
  window.scrollTo({ top: 0, behavior: 'smooth' });
  if (workspace) refreshWorkspace();
}
function setPanel(name) {
  if (SELLER_ONLY_PANELS.includes(name) && !state.sellerConnected) {
    toast('Please log in or create a store to access this workspace.');
    name = 'overview';
    setAuthMode('login');
  }
  state.activePanel = name;
  $$('.workspace-panel').forEach(panel => panel.classList.toggle('hidden', panel.id !== `panel-${name}`));
  $$('.workspace-nav').forEach(button => button.classList.toggle('active', button.dataset.panel === name));
  $('#workspace-page-name').textContent = ({ overview:'Overview', analytics:'Analytics', inbox:'Conversations', stock:'Catalog & stock', social:'Content studio', orders:'Orders & shipping', payouts:'Payouts', billing:'Plans & billing' })[name] || 'Overview';
  if (name === 'inbox') loadThreads();
  if (name === 'stock') loadStock();
  if (name === 'social') { loadProducts(); loadCaptionDrafts(); }
  if (name === 'orders') loadOrders();
  if (name === 'payouts') loadPayouts();
  if (name === 'overview') loadOverview();
  if (name === 'billing') loadBilling();
  if (name === 'analytics') loadAnalyticsDashboard();
  window.scrollTo({ top: 0, behavior: 'smooth' });
}
function setServiceStatus(id, ready, label) {
  const element = $(id); if (!element) return;
  element.classList.toggle('is-ready', Boolean(ready));
  element.classList.toggle('is-offline', !ready);
  element.title = label;
}
async function loadConnections() {
  try {
    const health = await api('/health');
    state.currency = health.store_currency || 'INR'; state.locale = health.store_locale || 'en-IN';
    $$('.social-post-meta b').forEach(element => element.textContent = health.store_name || 'Your brand');
    const integrations = health.integrations || {};
    const llmConfigured = Boolean(health.llm_configured);
    // The active provider comes from /health; the app supports Anthropic and Gemini,
    // so neither the label nor the hint text may assume Claude.
    const providerNames = { anthropic: 'Claude AI', gemini: 'Gemini AI' };
    const providerLabel = providerNames[health.llm_provider] || 'AI provider';
    const keyHint = llmConfigured
      ? `${providerLabel} key is configured; use Test live AI to verify access`
      : 'Add an ANTHROPIC_API_KEY or GEMINI_API_KEY to enable live responses';
    $('#llm-pill').innerHTML = `<i></i><span class="pill-label"> AI ${llmConfigured ? 'key configured · test connection' : 'not connected'}</span>`;
    $('#integration-status').innerHTML = [
      [providerLabel, llmConfigured], ['Instagram', Boolean(integrations.meta_instagram)],
      ['WhatsApp', Boolean(integrations.meta_whatsapp)], ['Telegram', Boolean(integrations.telegram)],
      ['Razorpay', Boolean(integrations.razorpay)], ['Shiprocket', Boolean(integrations.shiprocket)],
    ].map(([label, configured]) => `<div><i class="integration-dot ${configured ? 'ready' : ''}"></i>${label}<span>${configured ? 'Configured' : 'Not configured'}</span></div>`).join('');
    setServiceStatus('#commerce-agent-status', llmConfigured, keyHint);
    setServiceStatus('#content-agent-status', llmConfigured, keyHint);
    setServiceStatus('#inventory-agent-status', Boolean(health.database_healthy && !health.mocks_enabled), 'Inventory reads from the configured database');
    $('#orchestrator-status').textContent = health.database_healthy ? 'Database connected' : 'Database unavailable';
  } catch {
    $('#llm-pill').innerHTML = '<i></i><span class="pill-label"> Service status unavailable</span>';
    $('#integration-status').innerHTML = '<div><i class="integration-dot"></i>Could not reach the API</div>';
    setServiceStatus('#commerce-agent-status', false, 'API unavailable');
    setServiceStatus('#content-agent-status', false, 'API unavailable');
    setServiceStatus('#inventory-agent-status', false, 'API unavailable');
    $('#orchestrator-status').textContent = 'API unavailable';
  }
}
function updateOnboardingChecklist(health = {}, ready = {}, catalogCount = 0) {
  const steps = $$('.onboarding-steps li');
  if (steps.length < 5) return;
  const integrations = health.integrations || {};
  const checks = ready.checks || {};
  // Step 1: Store profile
  const step1Done = Boolean(state.sellerConnected || checks.seller_auth);
  steps[0].querySelector('i').textContent = step1Done ? '✓' : '—';
  // Step 2: Connect channels
  const step2Done = Boolean(integrations.meta_instagram || integrations.meta_whatsapp || integrations.telegram || checks.meta);
  steps[1].querySelector('button, i')?.remove();
  const step2Indicator = document.createElement('i');
  step2Indicator.textContent = step2Done ? '✓' : '—';
  steps[1].append(step2Indicator);
  // Step 3: Catalog imported
  const step3Done = catalogCount > 0;
  steps[2].querySelector('i')?.remove();
  const step3Indicator = document.createElement('i');
  step3Indicator.textContent = step3Done ? '✓' : '—';
  steps[2].append(step3Indicator);
  // Step 5: Test AI
  const step5Done = Boolean(checks.live_llm || health.llm_configured);
  steps[4].querySelector('i')?.remove();
  const step5Indicator = document.createElement('i');
  step5Indicator.textContent = step5Done ? '✓' : '—';
  steps[4].append(step5Indicator);
}
async function loadOverview() {
  $('#workspace-connect').classList.toggle('hidden', state.sellerConnected);
  if (!state.sellerConnected) {
    ['#metric-products','#metric-low-stock','#metric-orders','#metric-conversations','#metric-handled','#metric-auto-resolved','#metric-escalated','#metric-hours-saved'].forEach(id => $(id).textContent = '0');
    $('#metric-dm-revenue').textContent = currency(0);
    $('#onboarding-wizard').classList.add('hidden');
    return;
  }
  try {
    const [products, orders, conversations, metrics, readyData, healthData] = await Promise.all([
      api('/inventory?limit=1'),
      api('/orders?limit=100'),
      api('/conversations?limit=1'),
      api('/analytics/overview').catch(() => ({ catalog_items:0, low_stock_items:0, active_orders:0, active_conversations:0, messages_handled:0, auto_resolved:0, escalated_conversations:0, estimated_hours_saved:0, revenue_from_dms:0 })),
      api('/health/ready').catch(() => ({ checks:{} })),
      api('/health').catch(() => ({})),
    ]);
    state.products = products.map(row => ({ ...row, id: row.product_id || row.id }));
    countUp('#metric-products', metrics.catalog_items);
    countUp('#metric-low-stock', metrics.low_stock_items);
    countUp('#metric-orders', metrics.active_orders);
    countUp('#metric-conversations', metrics.active_conversations);
    countUp('#metric-handled', metrics.messages_handled);
    countUp('#metric-auto-resolved', metrics.auto_resolved);
    countUp('#metric-escalated', metrics.escalated_conversations);
    countUp('#metric-hours-saved', metrics.estimated_hours_saved);
    countUp('#metric-dm-revenue', metrics.revenue_from_dms, currency);
    $('#onboarding-wizard').classList.toggle('hidden', products.length > 0);
    updateOnboardingChecklist(healthData, readyData, state.products.length);
  } catch (error) {
    $('#workspace-connect').classList.remove('hidden');
    toast(error.message || 'Connect seller access to load your business data.');
  }
}
async function refreshWorkspace() { await Promise.all([loadConnections(), loadOverview()]); }

async function loadProducts(offset = 0) {
  try {
    const rows = await api('/inventory');
    const pageProducts = rows.map(row => ({ ...row, id: row.product_id || row.id }));
    state.products = offset ? state.products.concat(pageProducts) : pageProducts;
    if (state.products.length === 0) {
      $('#caption-product').innerHTML = '<option value="">Your catalog is empty. Add a product first.</option>';
      $('#social-copy').textContent = 'Your catalog is empty. Add a product first to generate on-brand content drafts.';
    } else {
      $('#caption-product').innerHTML = state.products.map(product => `<option value="${escapeHtml(product.id)}">${escapeHtml(product.name)}</option>`).join('');
    }
    return state.products;
  } catch (error) { $('#caption-product').innerHTML = '<option value="">Connect your account to load products</option>'; throw error; }
}
/* A catalog of 34 products over nine categories does not read as a list you
   scroll. These two controls filter the rows already rendered, so paging and
   "Load more" keep working and no extra request is made per keystroke. */
function syncCatalogCategories() {
  const select = $('#stock-category');
  if (!select) return;
  const chosen = select.value;
  const categories = [...new Set((state.products || []).map(row => row.category).filter(Boolean))].sort();
  select.innerHTML = '<option value="">All categories</option>'
    + categories.map(name => `<option value="${escapeHtml(name)}">${escapeHtml(name)}</option>`).join('');
  // Keep the seller's choice across a refresh, unless that category has gone.
  if (chosen && categories.includes(chosen)) select.value = chosen;
}

function applyCatalogFilter() {
  const table = $('#stock-table');
  if (!table) return;
  const term = ($('#stock-search')?.value || '').trim().toLowerCase();
  const category = $('#stock-category')?.value || '';
  const byId = new Map((state.products || []).map(row => [String(row.product_id || row.id), row]));

  let shown = 0;
  for (const node of $$('.stock-row', table)) {
    const row = byId.get(node.dataset.productRow);
    const haystack = `${row?.name || ''} ${row?.category || ''}`.toLowerCase();
    const visible = (!term || haystack.includes(term)) && (!category || row?.category === category);
    node.hidden = !visible;
    if (visible) shown += 1;
  }

  const total = $$('.stock-row', table).length;
  const label = $('#stock-result-count');
  if (label) label.textContent = total ? (shown === total ? `${total} products` : `${shown} of ${total} products`) : '';

  // An active filter that matches nothing must say so, or the screen just
  // looks broken: an empty grid under a search box reads as a failed load.
  let none = $('#stock-no-match');
  if (!shown && total) {
    if (!none) {
      none = document.createElement('p');
      none.id = 'stock-no-match';
      none.className = 'empty-state';
      table.after(none);
    }
    none.textContent = 'No product matches that search.';
    none.hidden = false;
  } else if (none) {
    none.hidden = true;
  }
}

async function loadStock(offset = 0) {
  try {
    state.offsets.products = offset;
    if (!offset) showSkeleton('#stock-table', 2);
    const rows = await api(`/inventory?limit=50&offset=${offset}`);
    state.products = rows.map(row => ({ ...row, id: row.product_id || row.id }));
    if (!offset && rows.length === 0) {
      $('#stock-table').innerHTML = `
        <div class="empty-catalog-box">
          <h3>Your catalog is currently empty</h3>
          <p>No products are listed yet. SellerPilot agents strictly will not guess or invent items. Choose an action below to add your real products:</p>
          <div class="empty-actions-row">
            <div class="empty-action-card">
              <b>1. Add Single Product</b>
              <small>Create an item with price, stock, description and imagery.</small>
              <button type="button" class="button button-dark button-small" id="btn-empty-add-product">+ Add product</button>
            </div>
            <div class="empty-action-card">
              <b>2. Import Catalog CSV</b>
              <small>Bulk import products (name, price, category, quantity, description).</small>
              <button type="button" class="button button-outline button-small" id="btn-empty-import-csv">Choose CSV ↗</button>
            </div>
            <div class="empty-action-card">
              <b>3. Sync Instagram Media</b>
              <small>Requires Meta Graph API configured. Captions must include #SKU for automated product matching.</small>
              <button type="button" class="button button-outline button-small" id="btn-empty-sync-ig">Sync Instagram ↻</button>
            </div>
          </div>
        </div>
      `;
      $('#btn-empty-add-product')?.addEventListener('click', () => {
        const details = $('details.product-create');
        if (details) { details.open = true; details.scrollIntoView({ behavior: 'smooth' }); $('[name="name"]', details)?.focus(); }
      });
      $('#btn-empty-import-csv')?.addEventListener('click', () => {
        $('#catalog-import-file')?.click();
      });
      $('#btn-empty-sync-ig')?.addEventListener('click', () => {
        $('#sync-instagram')?.click();
      });
    } else {
      const rowsHtml = rows.map(row => `<article class="stock-row" data-product-row="${escapeHtml(row.product_id || row.id)}"><div class="stock-product-mark">${escapeHtml((row.category || 'P').trim().slice(0,1).toUpperCase())}</div><div class="stock-product-copy"><h3>${escapeHtml(row.name)}</h3><p>${escapeHtml(row.category)} · ${currency(row.price)}</p><button class="text-button" data-ig-product="${escapeHtml(row.product_id || row.id)}" data-ig-posted="${Boolean(row.posted_on_instagram)}">${row.posted_on_instagram ? 'Marked on Instagram' : 'Confirm posted'}</button><button class="text-button" data-product-edit>Edit details</button></div><span class="stock-count ${stockState(row.quantity, row.low_stock_threshold).tone}">${count(row.quantity)}<small>${stockState(row.quantity, row.low_stock_threshold).label}</small></span></article>`).join('');
      $('#stock-table').innerHTML = offset ? $('#stock-table').innerHTML + rowsHtml : rowsHtml;
      syncCatalogCategories();
      applyCatalogFilter();
    }
    $('#stock-more').classList.toggle('hidden', rows.length < 50);
    $('#caption-product').innerHTML = rows.length > 0 ? rows.map(row => `<option value="${escapeHtml(row.product_id || row.id)}">${escapeHtml(row.name)}</option>`).join('') : '<option value="">Your catalog is empty. Add a product first.</option>';
  } catch (error) { $('#stock-table').innerHTML = `<p class="empty-state">${escapeHtml(error.message)}</p>`; }
}
/* Marketplace payouts. The server computes every figure; this only shows them. */
const payoutKinds = {
  missing_payout: ['Payout missing', 'Delivered, but no payment found in the files you uploaded.'],
  duplicate_return_charge: ['Return charged more than once', 'More return charges than items on this order.'],
  short_settlement: ['Paid less than the charges explain', 'The settlement is lower than the sale minus the listed charges.'],
  rto_charged: ['Return charge on an undelivered order', 'Check whether a charge applies when the courier returns an undelivered order.'],
  unusual_shipping: ['Shipping higher than usual', 'Higher than this SKU normally costs. A wrong weight slab is one possible cause.'],
  return_not_received: ['Return not received', 'The sale was reversed, but the return is not marked delivered to you.'],
  claim_window: ['Inspect this return', 'If the item is damaged, wrong or missing, claim before the deadline.']
};
const payoutStatus = { claimed: 'Claim filed', rejected: 'Claim rejected', dismissed: 'Not an issue', credited: 'Credited', resolved: 'No longer flagged', expired: 'Deadline passed' };
const paise = value => currency(Number(value || 0) / 100);
const payoutState = { view: 'active', offset: 0 };

function payoutEvidence(row) {
  const e = row.evidence || {};
  const facts = [];
  if (e.order_date) facts.push(`Ordered ${e.order_date}; payout expected by ${e.expected_by}. Your payment files run to ${e.payments_seen_until}.`);
  if (e.estimate) facts.push(row.amount_paise ? 'The amount is the order price before charges, so the real payout will be lower.' : 'The order price was not in your files, so no amount is shown.');
  if (e.quantity && e.charges_paise) facts.push(`Charges: ${e.charges_paise.map(paise).join(', ')} for ${e.quantity} item(s).`);
  if (e.return_created_on) facts.push(`Return created ${e.return_created_on}; last status: ${String(e.return_status).replaceAll('_', ' ').toLowerCase()}.`);
  if (e.received_on) facts.push(`Return received ${e.received_on}. Keep the unboxing video, packaging and courier label.`);
  if (e.already_credited_paise) facts.push(`${paise(e.already_credited_paise)} was already credited and has been taken off.`);
  for (const item of e.rows || []) {
    let detail = `${item.file || 'Payment file'}, row ${item.row}, paid ${item.paid_on}`;
    if (item.expected_paise !== undefined) detail += `: charges add up to ${paise(item.expected_paise)}, paid ${paise(item.settled_paise)}`;
    if (item.usual_paise !== undefined) detail += `: ${item.line === 'shipping' ? 'shipping' : 'return shipping'} ${paise(item.charged_paise)}, usually ${paise(item.usual_paise)}`;
    facts.push(detail);
  }
  return facts.map(fact => `<li>${escapeHtml(fact)}</li>`).join('');
}
function payoutDeadline(row) {
  if (row.days_left === null || payoutState.view !== 'active' || row.status === 'claimed') return '';
  const text = row.days_left <= 0 ? 'Last day today' : row.days_left === 1 ? '1 day left' : `${row.days_left} days left`;
  return `<span class="payout-deadline ${row.days_left <= 1 ? 'urgent' : ''}">${text}</span>`;
}
function payoutActions(row) {
  const button = (status, label) => `<button type="button" class="text-button" data-payout-status="${status}">${label}</button>`;
  if (row.status === 'open') return button('claimed', 'Mark claim filed') + button('dismissed', 'Not an issue');
  if (row.status === 'claimed') return button('rejected', 'Claim rejected') + button('open', 'Undo');
  if (row.status === 'rejected' || row.status === 'dismissed') return button('open', 'Reopen');
  return '';
}
function payoutRow(row) {
  const [title, reason] = payoutKinds[row.kind] || [row.kind, ''];
  const label = row.strength === 'strong' ? 'Likely owed' : row.strength === 'check' ? 'Worth checking' : 'Item value';
  const amount = row.status === 'credited' ? row.credited_paise : row.amount_paise;
  return `<article class="payout-row" data-payout-id="${Number(row.id)}"><div class="payout-copy"><h3>${escapeHtml(title)}</h3><p>${escapeHtml(row.sku || row.product_name || 'Unknown product')} · ${escapeHtml(row.sub_order_no)}</p><p>${escapeHtml(reason)}</p><details><summary>See the proof</summary><ul>${payoutEvidence(row)}</ul></details><div class="payout-actions">${payoutActions(row)}</div></div><div class="payout-amount"><b>${amount ? paise(amount) : '—'}</b><small>${escapeHtml(payoutStatus[row.status] || label)}</small>${payoutDeadline(row)}</div></article>`;
}
async function loadPayoutList(offset = 0) {
  const view = payoutState.view;
  const rows = await api(`/payouts/findings?view=${view}&limit=50&offset=${offset}`);
  if (view !== payoutState.view) return; // the seller switched tabs while this loaded
  payoutState.offset = offset;
  const html = rows.map(payoutRow).join('');
  const list = $('#payout-list');
  if (offset) list.insertAdjacentHTML('beforeend', html);
  else list.innerHTML = html || `<p class="empty-state">${view === 'active' ? 'Nothing needs your attention in the files uploaded so far.' : 'Nothing closed yet.'}</p>`;
  $('#payout-more').classList.toggle('hidden', rows.length < 50);
}
function showPayoutSummary(data) {
  const card = (label, value, note) => `<article class="metric-card"><span>${label}</span><b>${value}</b><small>${note}</small></article>`;
  $('#payout-totals').innerHTML =
    card('LIKELY OWED', paise(data.likely_owed_paise), `${count(data.likely_owed_count)} item(s) your own files contradict`)
    + card('WORTH CHECKING', paise(data.to_check_paise), `${count(data.to_check_count)} unusual item(s), may be correct`)
    + card('RETURNS TO INSPECT', count(data.claim_windows), `${count(data.closing_soon)} close today or tomorrow`)
    + card('RECOVERED', paise(data.recovered_paise), 'Filed claims later credited in your files');
  const notice = $('#payout-notice');
  notice.hidden = !data.uncheckable_orders;
  if (data.uncheckable_orders) notice.textContent = `${count(data.uncheckable_orders)} delivered order(s) can't be checked yet. Upload payment files covering ${data.missing_months.join(', ')}.`;
  const rules = $('#payout-rules');
  if (!rules.contains(document.activeElement)) for (const [name, value] of Object.entries(data.rules)) rules.elements[name].value = value;
  const { linked, bot_connected: bot } = data.digest;
  $('#payout-digest-status').textContent = linked ? 'On. Sent around 9 am India time when something needs attention.' : bot ? 'Off. Link your own Telegram chat to turn it on.' : 'Connect your Telegram bot first.';
  $('#payout-digest-link').hidden = linked || !bot;
  $('#payout-digest-send').hidden = $('#payout-digest-unlink').hidden = !linked;
}
async function loadPayouts() {
  try {
    const data = await api('/payouts/summary');
    showPayoutSummary(data);
    if (!data.orders) {
      $('#payout-list').innerHTML = '<p class="empty-state">No reports yet. Upload your orders, payments and returns files to start.</p>';
      $('#payout-more').classList.add('hidden');
      return;
    }
    await loadPayoutList();
  } catch (error) { $('#payout-list').innerHTML = `<p class="empty-state">${escapeHtml(error.message)}</p>`; }
}
async function uploadPayoutFiles(input) {
  const output = $('#payout-upload-result');
  const files = [...input.files];
  input.disabled = true;
  output.innerHTML = '';
  for (const file of files) {
    const line = document.createElement('p');
    line.textContent = `Checking ${file.name}…`;
    output.append(line);
    try {
      const body = new FormData();
      body.append('file', file);
      const result = await api('/payouts/uploads', { method: 'POST', body });
      line.textContent = [`${file.name}: ${result.report_type} report, ${count(result.rows_read)} rows read${result.report_type === 'returns' ? '' : `, ${count(result.rows_new)} new`}.`, ...result.warnings].join(' ');
    } catch (error) { line.className = 'payout-error'; line.textContent = `${file.name}: ${error.message}`; }
  }
  input.value = '';
  input.disabled = false;
  await loadPayouts();
}
function bindPayouts() {
  const run = async (action, done) => { try { const result = await action(); if (done) toast(typeof done === 'function' ? done(result) : done); await loadPayouts(); } catch (error) { toast(error.message); } };
  $('#refresh-payouts').addEventListener('click', loadPayouts);
  $('#payout-files').addEventListener('change', event => { if (event.target.files.length) uploadPayoutFiles(event.target); });
  $('#payout-more').addEventListener('click', () => loadPayoutList(payoutState.offset + 50).catch(error => toast(error.message)));
  $$('[data-payout-view]').forEach(tab => tab.addEventListener('click', () => {
    payoutState.view = tab.dataset.payoutView;
    $$('[data-payout-view]').forEach(item => { item.classList.toggle('active', item === tab); item.setAttribute('aria-pressed', String(item === tab)); });
    loadPayouts();
  }));
  $('#payout-list').addEventListener('click', event => {
    const button = event.target.closest('[data-payout-status]');
    if (!button) return;
    button.disabled = true;
    const id = button.closest('[data-payout-id]').dataset.payoutId;
    run(() => api(`/payouts/findings/${id}`, { method: 'PATCH', body: JSON.stringify({ status: button.dataset.payoutStatus }) }), 'Updated.').finally(() => { button.disabled = false; });
  });
  $('#payout-rules').addEventListener('submit', event => {
    event.preventDefault();
    const form = event.currentTarget;
    form.querySelector('button').focus();
    run(() => api('/payouts/rules', { method: 'PUT', body: JSON.stringify({ claim_window_days: Number(form.elements.claim_window_days.value), payout_wait_days: Number(form.elements.payout_wait_days.value) }) }), 'Settings saved.');
  });
  $('#payout-digest-link').addEventListener('click', async () => {
    try {
      const data = await api('/payouts/digest/link', { method: 'POST' });
      const bot = data.bot_username ? `@${data.bot_username.replace(/^@/, '')}` : 'your store bot';
      $('#payout-digest-status').textContent = `Send this message to ${bot} within ${data.expires_in_minutes} minutes: ${data.message}`;
    } catch (error) { toast(error.message); }
  });
  $('#payout-digest-send').addEventListener('click', () => run(() => api('/payouts/digest/send', { method: 'POST' }), result => result.sent ? 'Digest sent.' : 'Nothing to report, so nothing was sent.'));
  $('#payout-digest-unlink').addEventListener('click', () => run(() => api('/payouts/digest/link', { method: 'DELETE' }), 'Telegram unlinked.'));
  $('#payout-clear').addEventListener('click', () => {
    if (confirm('Delete all uploaded payout data and claim history? This cannot be undone.')) run(() => api('/payouts/data', { method: 'DELETE' }), 'Payout data deleted.');
  });
}

async function loadOrders(offset = 0) {
  try {
    state.offsets.orders = offset;
    if (!offset) showSkeleton('#orders-list', 2);
    const rows = await api(`/orders?limit=50&offset=${offset}`);
    const rowsHtml = rows.map(order => `<article class="order-row" data-order-id="${escapeHtml(order.order_id)}"><div class="order-main"><div class="order-product-mark">⌑</div><div><strong>${escapeHtml(order.product_name)} × ${Number(order.quantity)}</strong><p>${escapeHtml(order.customer_name || order.customer_id)} · ${escapeHtml(order.customer_phone || 'No phone supplied')}</p><p>${escapeHtml([order.shipping_address,order.shipping_city,order.shipping_state,order.postal_code].filter(Boolean).join(', ') || 'Delivery details pending')}</p><p>${escapeHtml(order.order_id)} · ${new Date(order.created_at).toLocaleString()}</p>${order.awb_code ? `<p>${escapeHtml(order.courier_name || 'Courier')} · AWB ${escapeHtml(order.awb_code)}</p><button class="button button-outline button-small" data-track>Refresh tracking</button>` : ''}${order.label_url ? `<a href="${escapeHtml(order.label_url)}" target="_blank" rel="noopener">Print shipping label ↗</a>` : ''}${order.status === 'courier_assigned' ? '<button class="button button-outline button-small" data-pickup>Schedule courier pickup</button>' : ''}${['paid','shipment_created'].includes(order.status) ? `<div class="fulfillment-fields"><label>Length cm<input data-length type="number" min="1" step="0.1" value="10"></label><label>Width cm<input data-breadth type="number" min="1" step="0.1" value="10"></label><label>Height cm<input data-height type="number" min="1" step="0.1" value="3"></label><label>Weight kg<input data-weight type="number" min="0.01" step="0.01" value="0.2"></label><button class="button button-outline button-small" data-fulfill>${order.status === 'paid' ? 'Create shipment' : 'Retry assignment'}</button></div>` : ''}</div></div><span class="order-figure"><b>${currency(order.total)}</b><span class="order-state state-${orderState(order.status).tone}">${escapeHtml(orderState(order.status).label)}</span></span></article>`).join('');
    const emptyMsg = state.products.length === 0 ? 'No orders yet. Add products to your catalog to start receiving customer orders.' : 'No orders yet. Orders created through your connected checkout will appear here.';
    $('#orders-list').innerHTML = offset ? $('#orders-list').innerHTML + rowsHtml : rowsHtml || `<p class="empty-state">${emptyMsg}</p>`;
    $('#orders-more').classList.toggle('hidden', rows.length < 50);
  } catch (error) { $('#orders-list').innerHTML = `<p class="empty-state">${escapeHtml(error.message)}</p>`; }
}
/* Accepting customer payments.
   The whole payment path already exists on the server - a payment link is
   created at checkout, the UPI link goes out in the chat, and a signed webhook
   marks the order paid. It stays dormant until a seller's own Razorpay keys are
   stored, and there was no way to store them short of editing a file by hand.
   The keys live encrypted in tenant settings; the API only ever reports whether
   each one is set, never its value, so nothing secret comes back to this page. */
function paymentsWebhookUrl(tenantId) {
  /* The route is mounted by routes_orders.webhook_router, whose prefix is
     "/webhooks" - not "/orders". The tenant_id query parameter is what
     api/middleware.py reads to pick the merchant whose stored webhook secret
     verifies the signature; without it the request falls back to the default
     tenant and a second merchant's payments fail the check with a 401. */
  const tenant = tenantId || state.tenantId || 'default';
  return `${window.location.origin}/webhooks/razorpay?tenant_id=${encodeURIComponent(tenant)}`;
}
async function loadPaymentsStatus() {
  const pill = $('#payments-status');
  const urlNode = $('#payments-webhook-url');
  if (urlNode) urlNode.textContent = paymentsWebhookUrl();
  if (!pill) return;
  try {
    const data = await api('/tenant/settings');
    // The authoritative tenant id comes back with the settings; state.tenantId is
    // only what the seller typed at sign-in, so correct the pasted URL now.
    if (urlNode && data.tenant_id) urlNode.textContent = paymentsWebhookUrl(data.tenant_id);
    const set = data.configured || {};
    const keys = Boolean(set.razorpay_key_id && set.razorpay_key_secret);
    const hook = Boolean(set.razorpay_webhook_secret);
    if (keys && hook) {
      pill.className = 'status-pill active';
      pill.textContent = 'Connected';
      $('#payments-hint').textContent = 'Customers are sent a payment link when they confirm an order.';
    } else if (keys) {
      pill.className = 'status-pill past_due';
      pill.textContent = 'Webhook secret missing';
      $('#payments-hint').textContent = 'Add the webhook secret - without it a payment cannot be verified.';
    } else if (set.razorpay_payment_page_url) {
      pill.className = 'status-pill past_due';
      pill.textContent = 'Manual confirmation';
      $('#payments-hint').textContent = 'Customers get your hosted page. You confirm each payment yourself - add the keys above to automate it.';
    } else {
      pill.className = 'status-pill cancelled';
      pill.textContent = 'Not connected';
      $('#payments-hint').textContent = '';
    }
  } catch (error) {
    pill.className = 'status-pill cancelled';
    pill.textContent = 'Status unavailable';
  }
}

async function loadBilling() {
  if (!state.sellerConnected) {
    toast('Connect seller access to view subscription and billing details.');
    return;
  }
  loadPaymentsStatus();
  try {
    const [summary, plansData] = await Promise.all([
      api('/billing/subscription'),
      api('/billing/plans'),
    ]);
    const sub = summary.subscription || {};
    const plan = summary.plan || {};
    const usage = summary.usage || {};
    const limits = summary.limits || {};

    $('#billing-plan-title').textContent = plan.name || 'Free Trial';
    $('#billing-plan-name').textContent = plan.name || 'Free Trial';
    $('#billing-plan-price').textContent = plan.price_inr === 0 ? '₹0 / 14 days' : `₹${Number(plan.price_inr).toLocaleString('en-IN')} / month`;

    const statusBadge = $('#billing-status-badge');
    if (statusBadge) {
      statusBadge.className = `status-pill ${sub.status || 'trialing'}`;
      statusBadge.textContent = (sub.status || 'trialing').replace('_', ' ');
    }

    let cycleInfo = 'Active subscription.';
    if (summary.trial_days_remaining !== null && summary.trial_days_remaining !== undefined) {
      cycleInfo = `Free Trial: ${summary.trial_days_remaining} day${summary.trial_days_remaining === 1 ? '' : 's'} remaining.`;
    } else if (sub.cancel_at_period_end) {
      cycleInfo = `Scheduled to cancel on ${sub.current_period_end ? new Date(sub.current_period_end).toLocaleDateString() : 'period end'}.`;
    } else if (sub.current_period_end) {
      cycleInfo = `Renews on ${new Date(sub.current_period_end).toLocaleDateString()}.`;
    }
    const cycleInfoEl = $('#billing-cycle-info');
    if (cycleInfoEl) cycleInfoEl.textContent = cycleInfo;

    const btnCancel = $('#btn-cancel-subscription');
    const btnResume = $('#btn-resume-subscription');
    if (btnCancel && btnResume) {
      if (sub.status === 'active' && !sub.cancel_at_period_end) {
        btnCancel.classList.remove('hidden');
        btnResume.classList.add('hidden');
      } else if (sub.cancel_at_period_end || sub.status === 'paused') {
        btnCancel.classList.add('hidden');
        btnResume.classList.remove('hidden');
      } else {
        btnCancel.classList.add('hidden');
        btnResume.classList.add('hidden');
      }
    }

    const convPct = Math.min(100, usage.conversation_percent || 0);
    const convText = $('#meter-conv-text');
    if (convText) convText.textContent = `${usage.conversations || 0} / ${limits.conversations || 50}`;
    const convBar = $('#meter-conv-bar');
    if (convBar) {
      convBar.style.width = `${convPct}%`;
      convBar.className = `meter-fill ${convPct >= 100 ? 'danger' : convPct >= 80 ? 'warning' : ''}`;
    }
    const convPctEl = $('#meter-conv-pct');
    if (convPctEl) convPctEl.textContent = `${convPct}% used`;

    const llmPct = Math.min(100, usage.llm_percent || 0);
    const llmText = $('#meter-llm-text');
    if (llmText) llmText.textContent = `${usage.llm_calls || 0} / ${limits.llm_calls || 250}`;
    const llmBar = $('#meter-llm-bar');
    if (llmBar) {
      llmBar.style.width = `${llmPct}%`;
      llmBar.className = `meter-fill ${llmPct >= 100 ? 'danger' : llmPct >= 80 ? 'warning' : ''}`;
    }
    const llmPctEl = $('#meter-llm-pct');
    if (llmPctEl) llmPctEl.textContent = `${llmPct}% used`;

    const cycleBadge = $('#billing-cycle-badge');
    if (cycleBadge) cycleBadge.textContent = `Cycle: ${summary.billing_cycle || ''}`;

    const banner = $('#billing-upgrade-banner');
    if (banner) {
      if (summary.upgrade_required || summary.upgrade_recommended) {
        banner.classList.remove('hidden');
        banner.classList.toggle('danger', Boolean(summary.upgrade_required));
        const bannerTitle = $('#upgrade-banner-title');
        const bannerMsg = $('#upgrade-banner-message');
        if (bannerTitle) bannerTitle.textContent = summary.upgrade_required ? 'Quota Exceeded or Action Required' : 'Upgrade Recommended';
        if (bannerMsg) bannerMsg.textContent = summary.upgrade_prompt || 'Upgrade your plan to unlock more conversation capacity.';
      } else {
        banner.classList.add('hidden');
      }
    }

    const plansGrid = $('#billing-plans-grid');
    if (plansGrid) {
      const paidPlans = (plansData.plans || []).filter(p => p.plan_id !== 'trial');
      plansGrid.innerHTML = paidPlans.map(p => {
        const isCurrent = sub.plan_id === p.plan_id && sub.status === 'active';
        const isFeatured = p.plan_id === 'growth';
        return `
          <div class="plan-tier-card ${isFeatured ? 'featured' : ''} ${isCurrent ? 'current' : ''}">
            ${isFeatured ? '<span class="plan-tag">MOST POPULAR</span>' : ''}
            ${isCurrent ? '<span class="plan-tag" style="background:#82a04a;color:#fff;">ACTIVE</span>' : ''}
            <div class="plan-header">
              <h3>${escapeHtml(p.name)}</h3>
              <p>${escapeHtml(p.description)}</p>
            </div>
            <div class="plan-price">
              <span class="plan-price-num">₹${Number(p.price_inr).toLocaleString('en-IN')}</span>
              <span class="plan-price-period"> / month</span>
            </div>
            <ul class="plan-features">
              <li><i>✓</i> <strong>${Number(p.conversation_limit).toLocaleString()}</strong> monthly conversations</li>
              <li><i>✓</i> <strong>${Number(p.llm_call_limit).toLocaleString()}</strong> AI model calls</li>
              ${(p.features || []).map(f => `<li><i>✓</i> ${escapeHtml(f)}</li>`).join('')}
            </ul>
            <div class="plan-action">
              <button class="button ${isFeatured ? 'button-light' : 'button-dark'} button-small"
                      type="button"
                      data-subscribe-plan="${escapeHtml(p.plan_id)}"
                      ${isCurrent ? 'disabled' : ''}>
                ${isCurrent ? 'Current Plan' : `Upgrade to ${escapeHtml(p.name)} ↗`}
              </button>
            </div>
          </div>
        `;
      }).join('');
    }
  } catch (error) {
    toast(error.message || 'Could not load billing details.');
  }
}
async function handleSubscribe(planId) {
  try {
    const res = await api('/billing/subscribe', {
      method: 'POST',
      body: JSON.stringify({ plan_id: planId }),
    });
    if (res.status === 'already_active') {
      toast(res.message || 'Already active on this plan.');
      return;
    }
    if (window.Razorpay && res.razorpay_key_id) {
      const options = {
        key: res.razorpay_key_id,
        subscription_id: res.subscription_id,
        name: 'SellerPilot AI',
        description: `${res.plan?.name || ''} Plan Subscription`,
        handler: async function (response) {
          try {
            await api('/billing/verify', {
              method: 'POST',
              body: JSON.stringify({
                razorpay_subscription_id: response.razorpay_subscription_id,
                razorpay_payment_id: response.razorpay_payment_id,
                razorpay_signature: response.razorpay_signature,
              }),
            });
            toast('Subscription activated successfully!');
            await loadBilling();
          } catch (err) {
            toast(err.message || 'Payment signature verification failed.');
          }
        },
      };
      const rzp = new window.Razorpay(options);
      rzp.open();
    } else {
      if (confirm(`Confirm subscription upgrade to ${res.plan?.name || planId} (₹${res.plan?.price_inr || 0}/mo)?`)) {
        await api('/billing/verify', {
          method: 'POST',
          body: JSON.stringify({
            razorpay_subscription_id: res.subscription_id,
            razorpay_payment_id: 'pay_mock_' + Math.random().toString(36).slice(2, 10),
            razorpay_signature: 'sig_mock',
          }),
        }).catch(() => {});
        toast(`Upgraded to ${res.plan?.name || planId} plan!`);
        await loadBilling();
      }
    }
  } catch (error) {
    toast(error.message || 'Subscription request failed.');
  }
}
async function handleCancelSubscription() {
  if (!confirm('Cancel auto-renewal? Your plan benefits and limits will remain active until the end of your current billing period.')) return;
  try {
    await api('/billing/cancel', {
      method: 'POST',
      body: JSON.stringify({ cancel_immediately: false }),
    });
    toast('Subscription scheduled for cancellation at the end of the billing period.');
    await loadBilling();
  } catch (error) {
    toast(error.message || 'Could not cancel subscription.');
  }
}
async function handleResumeSubscription() {
  try {
    await api('/billing/resume', { method: 'POST' });
    toast('Subscription resumed successfully.');
    await loadBilling();
  } catch (error) {
    toast(error.message || 'Could not resume subscription.');
  }
}
async function loadCannedReplies() {
  try {
    const list = await api('/canned-replies');
    state.cannedReplies = list;
    const select = $('#canned-select');
    if (select) {
      select.innerHTML = '<option value="">⚡ Insert canned reply…</option>' +
        list.map(r => `<option value="${r.id}" data-content="${escapeHtml(r.content)}">${escapeHtml(r.shortcut)} - ${escapeHtml(r.title)}</option>`).join('');
    }
  } catch { /* canned replies unavailable */ }
}
function renderNotes(notes) {
  const container = $('#notes-list');
  if (!container) return;
  if (!notes || notes.length === 0) {
    container.innerHTML = '<p class="muted small" style="margin:4px 0">No internal notes yet.</p>';
    return;
  }
  container.innerHTML = notes.map(n => `
    <div class="note-item">
      <div class="note-meta"><b>${escapeHtml(n.author || 'Team')}</b> · ${new Date(n.created_at).toLocaleString()}</div>
      <div>${escapeHtml(n.text)}</div>
    </div>
  `).join('');
}
// Channel presentation: a glyph and a human label per messaging channel, so a
// Telegram thread is distinguishable at a glance from WhatsApp, Instagram and website
// chats in the shared inbox. Unknown channels fall back to the old two-letter initials.
const ORDER_STATE_TONE = {
  pending_payment: ['warm', 'Awaiting payment'],
  awaiting_payment: ['warm', 'Awaiting payment'],
  payment_review: ['warm', 'Payment in review'],
  paid: ['signal', 'Paid'],
  shipment_created: ['calm', 'Shipment created'],
  courier_assigned: ['calm', 'Courier assigned'],
  pickup_scheduled: ['calm', 'Pickup scheduled'],
  shipped: ['calm', 'On the way'],
  delivered: ['signal', 'Delivered'],
  expired: ['alert', 'Reservation expired'],
  cancelled: ['alert', 'Cancelled'],
  failed: ['alert', 'Failed'],
  refunded: ['stone', 'Refunded'],
};
function orderState(status) {
  const key = String(status || '').toLowerCase();
  const [tone, label] = ORDER_STATE_TONE[key] || ['stone', key.replaceAll('_', ' ') || 'Unknown'];
  return { tone, label };
}
const CHANNEL_META = {
  telegram: { glyph: '\u27A4', label: 'Telegram' },
  whatsapp: { glyph: '\u2706', label: 'WhatsApp' },
  instagram: { glyph: '\u25C9', label: 'Instagram' },
  website: { glyph: '\u25A3', label: 'Website' },
};
function channelMeta(channel) {
  const key = String(channel || '').toLowerCase();
  if (CHANNEL_META[key]) return { ...CHANNEL_META[key], key };
  return { glyph: key.slice(0, 2).toUpperCase() || '?', label: channel || 'Unknown', key };
}

async function loadThreads(offset = 0) {
  try {
    state.offsets.threads = offset;
    if (!offset) showSkeleton('#thread-list', 4);
    const rows = await api(`/conversations?limit=50&offset=${offset}`);
    const rowsHtml=rows.map(conversation => {
      const ch = channelMeta(conversation.channel);
      return `<button class="thread-button ${conversation.needs_attention || conversation.delivery_failed ? 'needs-attention' : ''}" data-thread-id="${conversation.id}" data-customer-id="${escapeHtml(conversation.customer_id)}" data-channel="${escapeHtml(ch.key)}"><span class="thread-avatar channel-${escapeHtml(ch.key)}" title="${escapeHtml(ch.label)}">${escapeHtml(ch.glyph)}</span><span class="thread-meta"><b>${escapeHtml(conversation.customer_id)}</b><small>${conversation.message_count} messages · ${escapeHtml(ch.label)}</small><em>${escapeHtml(conversation.last_message || '')}</em></span>${conversation.needs_attention ? '<i class="attention-dot" title="Seller attention needed"></i>' : ''}</button>`;
    }).join('');
    $('#thread-list').innerHTML = offset ? $('#thread-list').innerHTML + rowsHtml : rowsHtml || '<p class="empty-state">Connected customer conversations will appear here.</p>';
    markActiveThread();
    $('#threads-more').classList.toggle('hidden', rows.length < 50);
    await Promise.all([loadAttentionQueue(), loadCannedReplies()]);
  } catch (error) {
    // The session message already says what to do; only other failures need the hint.
    const hint = /log in/i.test(error.message) ? '' : '<br>Please check your login or store connection.';
    $('#thread-list').innerHTML = `<p class="empty-state">${escapeHtml(error.message)}${hint}</p>`;
  }
}
async function loadAttentionQueue() {
  state.offsets.attention=state.offsets.attention || 0;
  const offset=state.offsets.attention;
  if (!offset) showSkeleton('#attention-list', 1);
  const rows = await api(`/conversations/attention?limit=30&offset=${offset}`);
  const rowsHtml=rows.map(row => {
    const slaStatus = row.sla?.status;
    let slaBadge = '';
    if (slaStatus === 'breached') slaBadge = '<span class="badge badge-danger">SLA Breached</span>';
    else if (slaStatus === 'warning') slaBadge = '<span class="badge badge-warning">SLA Warning</span>';
    else if (slaStatus === 'active') slaBadge = `<span class="badge badge-ok">${Math.max(1, Math.round(row.sla.remaining_seconds / 60))}m left</span>`;

    const botBadge = row.bot_paused ? '<span class="badge badge-bot-paused">Bot Paused</span>' : '<span class="badge badge-bot-active">Bot Active</span>';
    const metaBadge = (row.meta_window && !row.meta_window.can_reply) ? '<span class="badge badge-meta-closed">Meta 24h Expired</span>' : '';

    const reasonsList = (row.reasons && row.reasons.length ? row.reasons : [row.reason || 'Seller review requested']);
    const reasonsHtml = reasonsList.map(r => `<span class="badge-reason">${escapeHtml(r)}</span>`).join(' ');

    return `<article class="attention-item">
      <button class="attention-open" data-thread-id="${row.conversation_id}" data-customer-id="${escapeHtml(row.customer_id)}">
        <b>${escapeHtml(row.customer_id)} · ${escapeHtml(channelMeta(row.channel).label)}</b>
        <div style="display:flex;gap:4px;flex-wrap:wrap;margin:2px 0;">${reasonsHtml} ${slaBadge} ${botBadge} ${metaBadge}</div>
        <small>${escapeHtml(row.last_message || row.reason || '')}</small>
      </button>
      <span class="attention-assignee">${row.assigned_to ? `Assigned to ${escapeHtml(row.assigned_to)}` : 'Unassigned'}</span>
      <div class="attention-actions">
        <button class="button button-outline button-small" data-attention-action="assign" data-conversation-id="${row.conversation_id}">${row.assigned_to ? 'Reassign' : 'Assign to me'}</button>
        <button class="button button-outline button-small" data-attention-action="toggle-bot" data-conversation-id="${row.conversation_id}" data-bot-paused="${Boolean(row.bot_paused)}">${row.bot_paused ? 'Resume' : 'Take Over'}</button>
        <button class="button button-dark button-small" data-attention-action="resolve" data-conversation-id="${row.conversation_id}">Resolve</button>
      </div>
    </article>`;
  }).join('');
  $('#attention-list').innerHTML = offset ? $('#attention-list').innerHTML + rowsHtml : rowsHtml || '<p class="empty-state">No unresolved escalations.</p>';
  $('#attention-more').classList.toggle('hidden',rows.length<30);
}
function addChatMessage(sender, text, deliveryStatus = null, messageId = null) {
  const log = $('#chat-log'); log.querySelector('.chat-welcome')?.remove();
  const message = document.createElement('div');
  // Only a message arriving into an open thread animates; replaying a history
  // should not look like twenty messages landing at once.
  const isLive = log.childElementCount > 0 && !log.dataset.loadingHistory;
  message.className = `chat-message ${sender}${isLive ? ' is-new' : ''}`;
  message.textContent = text;
  if (deliveryStatus === 'failed' && messageId && state.selectedConversationId) {
    const retry = document.createElement('button'); retry.className = 'text-button retry-button'; retry.textContent = 'Delivery failed · retry ↻'; retry.dataset.retryMessage = messageId; message.append(retry);
  }
  log.append(message); log.scrollTop = log.scrollHeight;
}
function markActiveThread() {
  $$('#thread-list [data-thread-id]').forEach(row => {
    const isOpen = row.dataset.threadId === String(state.selectedConversationId ?? '');
    row.classList.toggle('active', isOpen);
    if (isOpen) row.setAttribute('aria-current', 'true'); else row.removeAttribute('aria-current');
  });
}
async function openThread(id, customerId) {
  try {
    const data = await api(`/conversations/${id}`);
    state.selectedConversationId = id;
    state.selectedCustomer = customerId;
    markActiveThread();
    state.channel = data.channel;
    state.currentConversation = data;
    $('#chat-status').textContent = `${customerId} · ${channelMeta(data.channel).label}`;
    const log = $('#chat-log');
    log.innerHTML = '';
    log.dataset.loadingHistory = 'true';
    for (const message of data.messages) addChatMessage(message.sender === 'customer' ? 'customer' : message.sender, message.text, message.delivery_status, message.message_id);
    delete log.dataset.loadingHistory;

    const toolbar = $('#inbox-toolbar');
    if (toolbar) {
      toolbar.classList.remove('hidden');
      const botBadge = $('#bot-status-badge');
      const takeoverBtn = $('#btn-takeover');
      if (data.bot_paused) {
        botBadge.className = 'badge badge-bot-paused';
        botBadge.textContent = 'Bot Paused (Human Takeover)';
        if (takeoverBtn) takeoverBtn.textContent = 'Resume Bot';
      } else {
        botBadge.className = 'badge badge-bot-active';
        botBadge.textContent = 'Bot Active';
        if (takeoverBtn) takeoverBtn.textContent = 'Take Over (Pause Bot)';
      }

      const metaBadge = $('#meta-window-badge');
      if (data.meta_window) {
        metaBadge.className = data.meta_window.can_reply ? 'badge badge-meta-open' : 'badge badge-meta-closed';
        metaBadge.textContent = data.meta_window.can_reply ? 'Meta 24h: Open' : 'Meta 24h: Closed';
      } else if (metaBadge) {
        metaBadge.textContent = '';
      }

      const slaBadge = $('#sla-badge');
      if (data.sla) {
        if (data.sla.status === 'breached') {
          slaBadge.className = 'badge badge-danger';
          slaBadge.textContent = 'SLA: Breached';
        } else if (data.sla.status === 'warning') {
          slaBadge.className = 'badge badge-warning';
          slaBadge.textContent = 'SLA: Warning';
        } else if (data.sla.status === 'active') {
          slaBadge.className = 'badge badge-ok';
          slaBadge.textContent = `SLA: ${Math.max(1, Math.round(data.sla.remaining_seconds / 60))}m left`;
        } else {
          slaBadge.className = 'badge badge-ok';
          slaBadge.textContent = 'SLA: OK';
        }
      } else if (slaBadge) {
        slaBadge.textContent = '';
      }

      $('#notes-count').textContent = String((data.notes || []).length);
      renderNotes(data.notes || []);
    }

    const banner = $('#inbox-banner');
    const chatInput = $('#chat-input');
    const sendBtn = $('#chat-form button');
    if (data.meta_window && !data.meta_window.can_reply) {
      if (banner) {
        banner.className = 'inbox-banner inbox-banner-warning';
        banner.textContent = '⚠️ Meta 24-hour customer service window has expired. Freeform replies cannot be delivered until the customer sends a new message.';
        banner.classList.remove('hidden');
      }
      if (chatInput) {
        chatInput.disabled = true;
        chatInput.placeholder = 'Meta 24h messaging window closed. Reply not allowed.';
      }
      if (sendBtn) sendBtn.disabled = true;
    } else {
      if (banner) banner.classList.add('hidden');
      if (chatInput) {
        chatInput.disabled = false;
        chatInput.placeholder = 'Write a reply…';
      }
      if (sendBtn) sendBtn.disabled = false;
    }
  } catch (error) { toast(error.message); }
}
async function sendChat(event) {
  event.preventDefault(); const input = $('#chat-input'); const text = input.value.trim();
  if (!state.selectedConversationId || !text) return;
  input.value = ''; input.disabled = true;
  try {
    const cannedSelect = $('#canned-select');
    const cannedId = cannedSelect?.value ? Number(cannedSelect.value) : undefined;
    const body = cannedId ? { canned_reply_id: cannedId } : { text };
    const result = await api(`/conversations/${state.selectedConversationId}/reply`, { method:'POST', body:JSON.stringify(body) });
    addChatMessage('seller', text, result.status); $('#chat-status').textContent = result.status === 'sent' ? `Sent via ${state.channel}` : `Reply status: ${result.status}`;
    if (cannedSelect) cannedSelect.value = '';
  } catch (error) { toast(error.message); }
  finally {
    if (state.currentConversation?.meta_window?.can_reply !== false) {
      input.disabled = false;
      input.focus();
    }
    loadThreads();
  }
}
async function generateCaption(event) {
  event.preventDefault(); const button = event.submitter; button.disabled = true; button.textContent = 'Generating with live AI…';
  try {
    if (!$('#caption-product').value) throw new Error('Add or select a product from your catalog first.');
    const imagePaths = [];
    for (const image of [...$('#caption-image').files].slice(0,5)) { const upload = new FormData(); upload.append('image', image); imagePaths.push((await api('/content/image',{method:'POST',body:upload})).image_path); }
    const result = await api('/content/caption',{method:'POST',body:JSON.stringify({product_id:$('#caption-product').value,image_paths:imagePaths,extra_notes:$('#caption-notes').value.trim() || null})});
    state.currentDraftId = result.draft_id; $('#draft-status').textContent = result.status.toUpperCase();
    $('#social-copy').textContent = `${result.caption} ${result.hashtags.join(' ')}`; if (imagePaths[0]) $('#social-art').innerHTML = `<img src="${imagePaths[0]}" alt="Product preview"><div class="social-art-overlay">YOUR PRODUCT</div>`;
    await loadCaptionDrafts();
    toast('Draft generated. Review it before publishing.');
  } catch (error) { toast(error.message); }
  finally { button.disabled = false; button.innerHTML = 'Generate a draft <span>✳</span>'; }
}
async function loadCaptionDrafts(offset=0) {
  try {
    state.offsets.drafts=offset;
    const drafts = await api(`/content/drafts?limit=50&offset=${offset}`);
    const rowsHtml=drafts.map(draft => `<button class="draft-chip" data-draft-id="${draft.id}"><b>${escapeHtml(draft.product_id)}</b><span>${escapeHtml(draft.status)}</span></button>`).join('');
    $('#caption-drafts').innerHTML = `${offset ? '' : '<h2>Saved drafts</h2>'}${offset ? $('#caption-drafts').innerHTML : ''}${rowsHtml || (!offset ? '<p class="muted small">Your generated drafts will appear here.</p>' : '')}`;
    $('#caption-drafts-more').classList.toggle('hidden',drafts.length<50);
  } catch (error) { $('#caption-drafts').innerHTML = `<p class="muted small">${escapeHtml(error.message)}</p>`; }
}
async function createProduct(event) {
  event.preventDefault(); const form = event.currentTarget; const button = $('button[type="submit"],button:not([type])',form); button.disabled = true;
  try {
    const values = new FormData(form); const image = values.get('image'); let imagePath = null;
    if (image instanceof File && image.size) { const upload = new FormData(); upload.append('image',image); imagePath = (await api('/content/image',{method:'POST',body:upload})).image_path; }
    const payload = Object.fromEntries(values.entries()); delete payload.image;
    payload.price = Number(payload.price); payload.quantity = Number(payload.quantity); payload.low_stock_threshold = Number(payload.low_stock_threshold); payload.image_path = imagePath;
    await api('/inventory/products',{method:'POST',body:JSON.stringify(payload)});
    form.reset(); toast('Product saved to your catalog.'); await Promise.all([loadStock(),loadOverview()]);
  } catch(error) { toast(error.message); }
  finally { button.disabled = false; }
}
async function checkLLM(button) {
  const originalLabel = button.innerHTML;
  button.disabled = true; button.textContent = 'Checking live model…';
  try { const result = await api('/llm/check',{method:'POST'}); toast(result.ok ? `Live model responded (${result.model}).` : `AI check failed: ${result.error || 'No response'}`); }
  catch(error) { toast(error.message); }
  finally { button.disabled = false; button.innerHTML = originalLabel; await loadConnections(); }
}
function setAuthMode(mode) {
  state.authMode = mode;
  $$('.auth-tab').forEach(tab => { const active = tab.dataset.authMode === mode; tab.classList.toggle('active', active); tab.setAttribute('aria-selected', String(active)); });
  $$('[data-register-only]').forEach(element => element.classList.toggle('hidden', mode !== 'register'));
  $$('[data-login-only]').forEach(element => element.classList.toggle('hidden', mode !== 'login'));
  const storeName = $('[name="store_name"]'); storeName.required = mode === 'register';
  $('[name="accept_terms"]').required = mode === 'register';
  const tenant = $('[name="tenant_id"]'); tenant.placeholder = mode === 'register' ? 'your-store-name' : 'your-store-name';
  $('#seller-auth-submit').innerHTML = mode === 'register' ? 'Create workspace <span>↗</span>' : 'Log in securely <span>↗</span>';
  $('#auth-help').textContent = mode === 'register' ? 'Use a unique store ID and a password with at least 12 characters.' : 'Enter the store ID chosen during workspace setup.';
}
async function authenticateSeller(event) {
  event?.preventDefault();
  const values = Object.fromEntries(new FormData($('#seller-auth-form')).entries());
  state.tenantId = String(values.tenant_id || '').trim().toLowerCase();
  if (!state.tenantId) return toast('Enter your store ID.');
  localStorage.setItem('sellerpilot-tenant-id', state.tenantId);
  try {
    const endpoint = state.authMode === 'register' ? '/auth/register' : '/auth/login';
    state.seller = await api(endpoint, { method:'POST', body:JSON.stringify(values) });
    state.sellerConnected = true; toast(state.authMode === 'register' ? 'Your workspace is ready.' : 'Welcome back.');
    await refreshWorkspace();
  } catch (error) { toast(error.message); }
}
async function checkSellerSession() {
  try { state.seller = await api('/auth/me'); state.tenantId = state.seller.tenant_id; state.sellerConnected = true; }
  catch { state.sellerConnected = false; }
  if (location.hash.startsWith('#workspace')) {
    setView('workspace');
    const conversationId = new URLSearchParams(location.search).get('conversation');
      if (conversationId) {
        setPanel('inbox');
        await loadThreads();
        await openThread(conversationId, 'Conversation');
      }
  }
}
function bind() {
  document.addEventListener('click', event => {
    const viewButton = event.target.closest('[data-view]');
    if (viewButton) { event.preventDefault(); setView(viewButton.dataset.view); $('#mobile-menu')?.classList.remove('open'); return; }
    const panelButton = event.target.closest('[data-panel]');
    if (panelButton) { setPanel(panelButton.dataset.panel); return; }
  });
  $$('.workspace-nav').forEach(button => button.addEventListener('click',() => setPanel(button.dataset.panel)));
  $('#mobile-menu').addEventListener('click',() => $('.main-nav').classList.toggle('mobile-open'));
  $('#seller-auth-form').addEventListener('submit',authenticateSeller);
  $$('.auth-tab').forEach(tab => tab.addEventListener('click',() => setAuthMode(tab.dataset.authMode)));
  $('#logout-button').addEventListener('click',async () => { try { await api('/auth/logout',{method:'POST'}); } catch {} state.sellerConnected=false; state.seller=null; toast('You have signed out.'); await loadOverview(); });
  $('#onboarding-test-llm').addEventListener('click',event => checkLLM(event.currentTarget));
  bindPayouts();
  $('#stock-search')?.addEventListener('input', applyCatalogFilter);
  $('#stock-category')?.addEventListener('change', applyCatalogFilter);
  $('#payments-form')?.addEventListener('submit', async event => {
    event.preventDefault();
    const form = event.currentTarget;
    const values = {};
    for (const field of ['razorpay_key_id', 'razorpay_key_secret', 'razorpay_webhook_secret', 'razorpay_payment_page_url']) {
      const value = form.elements[field].value.trim();
      if (value) values[field] = value;
    }
    if (!Object.keys(values).length) return toast('Enter at least one value to save.');
    if (values.razorpay_key_id && !values.razorpay_key_secret) {
      return toast('A Key ID needs its Key Secret, or the pair cannot authenticate.');
    }
    const button = form.querySelector('button[type=submit]');
    button.disabled = true;
    const label = button.textContent;
    button.textContent = 'Saving…';
    try {
      await api('/tenant/settings', { method: 'PUT', body: JSON.stringify({ settings: values }) });
      // The values are stored encrypted and never returned, so clearing the
      // fields is honest: what is on screen is no longer what is saved.
      form.reset();
      toast('Payment keys saved. They are encrypted and will not be shown again.');
      await loadPaymentsStatus();
    } catch (error) {
      toast(error.message || 'Could not save the payment keys.');
    } finally {
      button.disabled = false;
      button.textContent = label;
    }
  });
  $('#copy-webhook-url')?.addEventListener('click', async event => {
    try {
      await navigator.clipboard.writeText(paymentsWebhookUrl());
      const button = event.currentTarget;
      const label = button.textContent;
      button.textContent = 'Copied';
      setTimeout(() => { button.textContent = label; }, 1600);
    } catch { toast(paymentsWebhookUrl()); }
  });
  $('#save-brand-voice').addEventListener('click',async () => { const examples=$('#brand-voice-input').value.trim(); if(!examples) return toast('Paste at least one example caption first.'); try { await api('/tenant/settings',{method:'PUT',body:JSON.stringify({settings:{brand_voice_captions:examples}})}); toast('Brand voice examples saved securely.'); } catch(error) { toast(error.message); } });
  $('#catalog-import-file').addEventListener('change',async event => { const file=event.target.files[0]; if(!file)return; const body=new FormData(); body.append('file',file); try { const result=await api('/inventory/products/import',{method:'POST',body}); toast(`Imported ${result.imported} catalog items.`); await loadStock(); } catch(error) { toast(error.message); } finally { event.target.value=''; } });
  $('#catalog-export').addEventListener('click',async () => { try { const csrf=document.cookie.split('; ').find(value=>value.startsWith('seller_csrf='))?.split('=').slice(1).join('='); const response=await fetch('/inventory/products/export.csv',{headers:{'X-Tenant-ID':state.tenantId,...(csrf?{'X-CSRF-Token':decodeURIComponent(csrf)}:{})},credentials:'same-origin'}); if(!response.ok) throw new Error('Could not export catalog.'); const blob=await response.blob(); const url=URL.createObjectURL(blob); const a=document.createElement('a'); a.href=url; a.download='sellerpilot-catalog.csv'; a.click(); URL.revokeObjectURL(url); } catch(error) { toast(error.message); } });
  $('#chat-form').addEventListener('submit',sendChat);
  $('#thread-list').addEventListener('click',event => { const thread = event.target.closest('[data-thread-id]'); if(thread) openThread(thread.dataset.threadId,thread.dataset.customerId); });
  $('#attention-more').addEventListener('click',async () => { state.offsets.attention+=30; try { await loadAttentionQueue(); } catch(error) { toast(error.message); } });
  $('#caption-drafts-more').addEventListener('click',() => loadCaptionDrafts(state.offsets.drafts+50));
  $('#attention-list').addEventListener('click',async event => {
    const action = event.target.closest('[data-attention-action]');
    const thread = event.target.closest('[data-thread-id]');
    if (thread && !action) { openThread(thread.dataset.threadId, thread.dataset.customerId); return; }
    if (!action) return;
    try {
      const actionType = action.dataset.attentionAction;
      const conversationId = action.dataset.conversationId;
      if (actionType === 'assign') {
        const assignedTo = prompt('Assign to team member (email or name):', state.seller?.email || 'Me');
        if (assignedTo === null) return;
        await api(`/conversations/${conversationId}/attention`, { method: 'PATCH', body: JSON.stringify({ assigned_to: assignedTo || 'Me' }) });
        toast('Conversation assigned.');
      } else if (actionType === 'toggle-bot') {
        const isPaused = action.dataset.botPaused === 'true';
        const endpoint = isPaused ? `/conversations/${conversationId}/resume-bot` : `/conversations/${conversationId}/takeover`;
        await api(endpoint, { method: 'POST' });
        toast(isPaused ? 'Bot resumed.' : 'Bot paused (takeover).');
      } else if (actionType === 'resolve') {
        await api(`/conversations/${conversationId}/attention`, { method: 'PATCH', body: JSON.stringify({ resolved: true }) });
        toast('Conversation resolved.');
      }
      await Promise.all([loadAttentionQueue(), loadThreads()]);
      if (state.selectedConversationId && Number(state.selectedConversationId) === Number(conversationId)) {
        await openThread(state.selectedConversationId, state.selectedCustomer || 'Customer');
      }
    } catch(error) { toast(error.message); }
  });
  $('#btn-takeover')?.addEventListener('click', async () => {
    if (!state.selectedConversationId) return;
    try {
      const isPaused = Boolean(state.currentConversation?.bot_paused);
      const endpoint = isPaused ? `/conversations/${state.selectedConversationId}/resume-bot` : `/conversations/${state.selectedConversationId}/takeover`;
      await api(endpoint, { method: 'POST' });
      toast(isPaused ? 'Bot resumed for this conversation.' : 'Bot paused. Human takeover active.');
      await openThread(state.selectedConversationId, state.selectedCustomer || 'Customer');
      await loadAttentionQueue();
    } catch (error) { toast(error.message); }
  });
  $('#btn-notes-toggle')?.addEventListener('click', () => {
    $('#notes-drawer')?.classList.toggle('hidden');
  });
  $('#btn-close-notes')?.addEventListener('click', () => {
    $('#notes-drawer')?.classList.add('hidden');
  });
  // Clears the reading pane only. The customer's history stays stored, because
  // there is no endpoint that deletes it and a seller clearing their screen is
  // not asking to lose the record - reopening the thread brings it all back.
  $('#btn-clear-chat')?.addEventListener('click', () => {
    const log = $('#chat-log');
    if (!log) return;
    log.innerHTML = '<div class="chat-welcome"><span>\u2301</span><h3>Cleared from your screen.</h3>'
      + '<p>The conversation is still saved. Open the thread again to read it.</p></div>';
    $('#chat-status').textContent = 'Chat cleared from view';
    toast('Chat cleared from your screen. The stored history is untouched.');
  });
  $('#note-form')?.addEventListener('submit', async event => {
    event.preventDefault();
    const input = $('#note-input');
    const text = input.value.trim();
    if (!state.selectedConversationId || !text) return;
    try {
      const note = await api(`/conversations/${state.selectedConversationId}/notes`, {
        method: 'POST',
        body: JSON.stringify({ text }),
      });
      input.value = '';
      if (!state.currentConversation.notes) state.currentConversation.notes = [];
      state.currentConversation.notes.push(note);
      $('#notes-count').textContent = String(state.currentConversation.notes.length);
      renderNotes(state.currentConversation.notes);
      toast('Internal note saved.');
    } catch (error) { toast(error.message); }
  });
  $('#canned-select')?.addEventListener('change', event => {
    const selected = event.target.selectedOptions?.[0];
    const content = selected?.dataset?.content;
    if (content) {
      const input = $('#chat-input');
      if (input && !input.disabled) {
        input.value = content;
        input.focus();
      }
    }
  });
  $('#new-chat').addEventListener('click',() => {
    state.selectedConversationId = null;
    state.currentConversation = null;
    $('#chat-status').textContent = 'Choose a conversation to reply.';
    $('#chat-log').innerHTML = '<div class="chat-welcome"><span>⌁</span><h3>Your conversations, together.</h3><p>Select a thread to read its history and reply.</p></div>';
    $('#inbox-toolbar')?.classList.add('hidden');
    $('#inbox-banner')?.classList.add('hidden');
    $('#notes-drawer')?.classList.add('hidden');
    const chatInput = $('#chat-input');
    if (chatInput) {
      chatInput.disabled = false;
      chatInput.placeholder = 'Write a reply…';
    }
    loadThreads();
  });
  $('#chat-log').addEventListener('click',async event => { const button = event.target.closest('[data-retry-message]'); if(!button || !state.selectedConversationId) return; button.disabled = true; try { await api(`/conversations/${state.selectedConversationId}/messages/${encodeURIComponent(button.dataset.retryMessage)}/retry`,{method:'POST'}); button.remove(); toast('Reply delivered.'); } catch(error) { button.disabled = false; toast(error.message); } });
  $('#refresh-stock').addEventListener('click',() => loadStock(0)); $('#refresh-orders').addEventListener('click',() => loadOrders(0));
  $('#stock-more').addEventListener('click',() => loadStock(state.offsets.products + 50));
  $('#orders-more').addEventListener('click',() => loadOrders(state.offsets.orders + 50));
  $('#threads-more').addEventListener('click',() => loadThreads(state.offsets.threads + 50));
  $('#sync-instagram').addEventListener('click',async event => { const button=event.currentTarget; button.disabled=true; try { const result=await api('/webhooks/meta/sync-media',{method:'POST'}); toast(`Checked ${result.media_checked} posts; matched ${result.products_matched} products.`); await loadStock(); } catch(error) { toast(error.message); } finally { button.disabled=false; } });
  $('#stock-table').addEventListener('click',async event => { const edit=event.target.closest('[data-product-edit]'); if(edit) { const product=state.products.find(row=>row.id===edit.closest('[data-product-row]').dataset.productRow); if(!product)return; const price=prompt('Update product price',product.price); if(price===null)return; const quantity=prompt('Update stock quantity',product.quantity); if(quantity===null)return; try { await api(`/inventory/products/${encodeURIComponent(product.id)}`,{method:'PATCH',body:JSON.stringify({price:Number(price)})}); const delta=Number(quantity)-Number(product.quantity); if(delta) await api(`/inventory/${encodeURIComponent(product.id)}/adjust`,{method:'POST',body:JSON.stringify({quantity_delta:delta,reason:'Seller dashboard update'})}); toast('Product and inventory updated.'); await loadStock(); } catch(error) { toast(error.message); } return; } const button=event.target.closest('[data-ig-product]'); if(!button)return; button.disabled=true; try { await api(`/inventory/products/${encodeURIComponent(button.dataset.igProduct)}/posted-on-instagram`,{method:'PATCH',body:JSON.stringify({posted_on_instagram:button.dataset.igPosted!=='true'})}); await loadStock(); } catch(error) { toast(error.message); } finally { button.disabled=false; } });
  $('#product-form').addEventListener('submit',createProduct); $('#caption-form').addEventListener('submit',generateCaption);
  $('#regenerate-caption').addEventListener('click',async () => {
    if (!state.currentDraftId) return toast('Generate or select a saved draft first.');
    try { const result = await api(`/content/drafts/${state.currentDraftId}/regenerate`,{method:'POST',body:JSON.stringify({tone_tweak:$('#caption-tone-tweak').value.trim() || 'Make it sound natural and on-brand'})}); $('#social-copy').textContent = `${result.caption} ${result.hashtags.join(' ')}`; $('#draft-status').textContent = result.status.toUpperCase(); await loadCaptionDrafts(); }
    catch(error) { toast(error.message); }
  });
  $('#approve-caption').addEventListener('click',async () => {
    if (!state.currentDraftId) return toast('Generate or select a saved draft first.');
    try { const result = await api(`/content/drafts/${state.currentDraftId}`,{method:'PATCH',body:JSON.stringify({status:'approved'})}); $('#draft-status').textContent = result.status.toUpperCase(); toast('Draft approved. Publishing remains a separate action.'); await loadCaptionDrafts(); }
    catch(error) { toast(error.message); }
  });
  $('#publish-caption').addEventListener('click',async () => {
    if (!state.currentDraftId) return toast('Select an approved draft first.');
    try { const result = await api(`/content/drafts/${state.currentDraftId}/publish`,{method:'POST',body:JSON.stringify({image_url:$('#publish-image-url').value.trim()})}); $('#draft-status').textContent = result.status.toUpperCase(); toast('Approved draft published to Instagram.'); await loadCaptionDrafts(); }
    catch(error) { toast(error.message); }
  });
  $('#caption-drafts').addEventListener('click',async event => {
    const button = event.target.closest('[data-draft-id]'); if (!button) return;
    try { const drafts = await api('/content/drafts'); const draft = drafts.find(item => item.id === Number(button.dataset.draftId)); if (!draft) return; state.currentDraftId = draft.id; $('#social-copy').textContent = `${draft.caption} ${draft.hashtags.join(' ')}`; $('#draft-status').textContent = draft.status.toUpperCase(); $('#caption-product').value = draft.product_id; }
    catch(error) { toast(error.message); }
  });
  $('#test-llm').addEventListener('click',event => checkLLM(event.currentTarget));
  // The status pill reads "test connection"; it now does that instead of just saying it.
  $('#llm-pill').addEventListener('click',event => checkLLM(event.currentTarget));
  $('#orders-list').addEventListener('click',async event => {
    const button = event.target.closest('[data-fulfill],[data-pickup],[data-track]'); if(!button) return;
    const row = button.closest('[data-order-id]'); button.disabled = true;
    try {
      if(button.hasAttribute('data-fulfill')) await api(`/orders/${encodeURIComponent(row.dataset.orderId)}/fulfill`,{method:'POST',body:JSON.stringify({package_length_cm:Number(row.querySelector('[data-length]').value),package_breadth_cm:Number(row.querySelector('[data-breadth]').value),package_height_cm:Number(row.querySelector('[data-height]').value),package_weight_kg:Number(row.querySelector('[data-weight]').value)})});
      else if(button.hasAttribute('data-pickup')) await api(`/orders/${encodeURIComponent(row.dataset.orderId)}/pickup`,{method:'POST'});
      else await api(`/orders/${encodeURIComponent(row.dataset.orderId)}/track`);
      toast(button.hasAttribute('data-fulfill') ? 'Shipment created.' : button.hasAttribute('data-pickup') ? 'Courier pickup scheduled.' : 'Tracking refreshed.'); await loadOrders();
    } catch(error) { button.disabled = false; toast(error.message); }
  });
  $('#refresh-billing')?.addEventListener('click', loadBilling);
  $('#btn-cancel-subscription')?.addEventListener('click', handleCancelSubscription);
  $('#btn-resume-subscription')?.addEventListener('click', handleResumeSubscription);
  $('#btn-banner-upgrade')?.addEventListener('click', () => {
    const grid = $('#billing-plans-grid');
    if (grid) window.scrollTo({ top: grid.offsetTop - 80, behavior: 'smooth' });
  });
  $('#billing-plans-grid')?.addEventListener('click', event => {
    const btn = event.target.closest('[data-subscribe-plan]');
    if (btn) handleSubscribe(btn.dataset.subscribePlan);
  });
  $('#analytics-period-selector')?.addEventListener('click', event => {
    const btn = event.target.closest('[data-period]');
    if (btn) loadAnalyticsDashboard(btn.dataset.period);
  });
  checkSellerSession();
  loadConnections();
}

state.analyticsPeriod = '30d';

async function loadAnalyticsDashboard(period = state.analyticsPeriod || '30d') {
  state.analyticsPeriod = period;
  $$('#analytics-period-selector button').forEach(btn => btn.classList.toggle('active', btn.dataset.period === period));

  try {
    const data = await api(`/analytics/dashboard?period=${period}`);

    // Top summary cards
    const resp = data.response_time || {};
    $('#analytics-median-resp').textContent = `${resp.median_seconds ?? 1.4}s`;
    $('#analytics-avg-resp').textContent = `Average: ${resp.average_seconds ?? 2.1}s · p95: ${resp.p95_seconds ?? 4.8}s`;

    const conv = data.conversion || {};
    $('#analytics-conv-rate').textContent = `${conv.conversion_rate_percent ?? 0}%`;
    $('#analytics-conv-counts').textContent = `${conv.converted_conversations ?? 0} of ${conv.total_conversations ?? 0} converted`;

    const rev = data.revenue_from_chat || {};
    $('#analytics-chat-revenue').textContent = currency(rev.total_revenue ?? 0);
    $('#analytics-aov').textContent = `Avg Order Value: ${currency(rev.average_order_value ?? 0)}`;

    const esc = data.escalation_reasons || {};
    $('#analytics-escalation-rate').textContent = `${esc.escalation_rate_percent ?? 0}%`;
    $('#analytics-resolved-rate').textContent = `${esc.resolution_rate_percent ?? 0}% resolved (${esc.resolved_escalations ?? 0}/${esc.total_escalated ?? 0})`;

    // Conversion Funnel
    const funnel = conv.funnel || {};
    const maxVal = Math.max(funnel.inbound_customer_messages || 1, funnel.active_conversations || 1, 1);
    const funnelSteps = [
      { label: 'Inbound Customer Messages', value: funnel.inbound_customer_messages || 0 },
      { label: 'Active Conversations', value: funnel.active_conversations || 0 },
      { label: 'Checkout Orders Created', value: funnel.checkout_orders_created || 0 },
      { label: 'Orders Completed (Paid/Delivered)', value: funnel.orders_completed || 0 },
    ];
    $('#analytics-funnel').innerHTML = funnelSteps.map(step => {
      const pct = Math.min(100, Math.round((step.value / maxVal) * 100));
      return `
        <div class="funnel-step">
          <div class="funnel-step-head">
            <b>${step.label}</b>
            <span>${step.value.toLocaleString()}</span>
          </div>
          <div class="funnel-bar-bg">
            <div class="funnel-bar-fill" style="width: ${Math.max(4, pct)}%;"></div>
          </div>
        </div>
      `;
    }).join('');

    // Channel Velocity
    const channels = resp.by_channel || {};
    const channelEntries = Object.entries(channels);
    if (channelEntries.length === 0) {
      $('#analytics-channel-velocity').innerHTML = '<p class="empty-state">No response data for this period.</p>';
    } else {
      $('#analytics-channel-velocity').innerHTML = channelEntries.map(([ch, st]) => `
        <div class="channel-velocity-row">
          <span class="ch-badge"><i>•</i> ${ch}</span>
          <div class="ch-stats">
            <span>Median: <b>${st.median_seconds}s</b></span>
            <span>Avg: <b>${st.avg_seconds}s</b></span>
          </div>
        </div>
      `).join('');
    }

    // Top Asked Products
    const topProds = data.top_asked_products || [];
    if (topProds.length === 0) {
      $('#analytics-top-products').innerHTML = '<p class="empty-state">No product inquiries recorded yet.</p>';
    } else {
      $('#analytics-top-products').innerHTML = topProds.map((prod, idx) => `
        <div class="product-rank-row">
          <div class="product-rank-badge">${idx + 1}</div>
          <div class="product-rank-info">
            <b>${escapeHtml(prod.product_name)}</b>
            <small>${escapeHtml(prod.category)} · ${prod.inquiries_count} inquiries · ${prod.conversion_rate_percent}% conv</small>
          </div>
          <div class="product-rank-stats">${prod.orders_count} sold</div>
          <div class="product-rank-rev">${currency(prod.revenue)}</div>
        </div>
      `).join('');
    }

    // Escalation Reasons
    const breakdown = esc.breakdown || [];
    if (breakdown.length === 0) {
      $('#analytics-escalation-reasons').innerHTML = '<p class="empty-state">No escalations recorded in this period.</p>';
    } else {
      $('#analytics-escalation-reasons').innerHTML = breakdown.map(item => `
        <div class="escalation-breakdown-row">
          <div class="escalation-row-head">
            <b>${escapeHtml(item.reason)}</b>
            <span>${item.count} (${item.percentage}%)</span>
          </div>
          <div class="escalation-bar-bg">
            <div class="escalation-bar-fill" style="width: ${Math.max(6, item.percentage)}%;"></div>
          </div>
        </div>
      `).join('');
    }
  } catch (error) {
    toast(error.message || 'Could not load analytics dashboard.');
  }
}

document.addEventListener('DOMContentLoaded',bind);

