(() => {
  const loginView = document.getElementById('login-view');
  const adminView = document.getElementById('admin-view');
  const loginForm = document.getElementById('login-form');
  const loginMessage = document.getElementById('login-message');
  const botsList = document.getElementById('bots-list');
  const grantViews = new Map();
  let grants = [];
  const notice = document.getElementById('notice');
  const integrationsUrl = '/api/v1/admin/notification-integrations';
  const agentsUrl = '/api/v1/admin/agents';
  const llmsUrl = '/api/v1/admin/llms';
  const outboundAuthLabels = {
    none: 'Без авторизации', bearer: 'Bearer', api_key: 'API-ключ (X-API-Key)',
    token: 'Authorization: Token', basic: 'Basic',
  };
  const protocolLabels = { rest: 'REST', a2a: 'A2A' };
  const tokenPurposeLabels = {
    notification: 'Уведомления и сообщения',
    assignment_events: 'События поручений (Копатыч)',
    a2a_results: 'Для прежних обратных вызовов A2A',
  };
  const createButton = document.getElementById('create-button');
  const helpDialog = document.getElementById('help-dialog');
  const helpContent = document.getElementById('help-content');
  const dialogs = {
    botx: document.getElementById('create-botx'),
    bots: document.getElementById('create-internal-bot'),
    integrations: document.getElementById('create-integration'),
    ai: document.getElementById('agent-dialog'),
  };
  const llmDialog = document.getElementById('llm-dialog');
  const integrationsList = document.getElementById('integrations-list');
  const agentsList = document.getElementById('agents-list');
  const llmsList = document.getElementById('llms-list');
  const issuedToken = document.getElementById('issued-token');
  const refreshBotxSearch = installListSearch(botsList, 'Поиск по имени, Bot ID или адресу', 'Состояние');
  const refreshBotSearch = installListSearch(document.getElementById('internal-bots-list'), 'Поиск по имени, шаблону или связи', 'Подключение');
  const refreshIntegrationSearch = installListSearch(integrationsList, 'Поиск по имени, идентификатору или типу', 'Протокол');
  const refreshLlmSearch = installListSearch(llmsList, 'Поиск по имени, модели или типу', 'Тип подключения');
  const refreshAgentSearch = installListSearch(agentsList, 'Поиск по имени, боту или модели', 'Готовность');
  const sections = {
    botx: {
      element: document.getElementById('botx-section'),
      title: 'BotX',
      description: 'Подключения к eXpress и обработчики входящих сообщений.',
    },
    bots: {
      element: document.getElementById('bots-section'),
      title: 'Внутренние боты',
      description: 'Типы, обработка чатов и доступ пользователей.',
    },
    integrations: {
      element: document.getElementById('integrations-section'),
      title: 'Внешние системы',
      description: 'API для ботов, исполнители A2A и маршруты уведомлений.',
    },
    ai: {
      element: document.getElementById('ai-section'),
      title: 'AI',
      description: 'Модели, агенты и история изменений промптов.',
    },
  };
  let bots = [];
  let internalBots = [];
  let templates = [];
  let integrations = [];
  let agents = [];
  let llms = [];
  let activeSection = 'botx';
  let topologyRequest = 0;
  const openLogs = new Set();
  const journalState = new Map();
  const lastChecks = new Map();
  const mainContent = document.querySelector('.main-content');
  const sectionScroll = new Map();
  const drafts = new Map();
  const confirmDialog = document.getElementById('confirm-dialog');

  function confirmAction(title, description, action) {
    document.getElementById('confirm-heading').textContent = title;
    document.getElementById('confirm-description').textContent = description;
    document.getElementById('confirm-action').textContent = action;
    confirmDialog.returnValue = 'cancel';
    confirmDialog.showModal();
    return new Promise(resolve => {
      confirmDialog.addEventListener('close', () => resolve(confirmDialog.returnValue === 'confirm'), { once: true });
    });
  }
  const jobStatuses = {
    pending: 'В очереди', processing: 'Отправляется', polling: 'Отправляется',
    completed: 'Принято BotX', failed: 'Ошибка доставки', uncertain: 'Не подтверждено',
  };
  const eventKinds = {
    accepted: 'Поручение принято', waiting_timer: 'Промежуточный ответ', running: 'Промежуточный ответ',
    progress: 'Промежуточный ответ', question: 'Уточнение', waiting_input: 'Уточнение',
    waiting_confirmation: 'Запрос подтверждения', final: 'Итог поручения',
    completed: 'Итог поручения', failed: 'Ошибка поручения', cancelled: 'Поручение отменено',
  };

  async function api(path, options = {}) {
    const { headers, ...rest } = options;
    const requestHeaders = { ...headers };
    if (rest.body !== undefined) requestHeaders['Content-Type'] = 'application/json';
    const started = performance.now();
    let response;
    try {
      response = await fetch(path, { credentials: 'include', ...rest, headers: requestHeaders });
    } catch (_) {
      rememberRequest(path, rest.method, started);
      throw new Error('Нет связи с сервером. Проверьте подключение.');
    }
    rememberRequest(path, rest.method, started, response);
    if (response.status === 401 && path !== '/api/v1/admin/login') {
      showLogin(adminView.hidden ? '' : 'Сессия завершена. Войдите снова.');
      throw new Error('Сессия завершена. Войдите снова.');
    }
    if (!response.ok) {
      let detail = '';
      let body = null;
      try {
        body = await response.json();
        const payload = body.detail ?? body.message ?? '';
        detail = Array.isArray(payload)
          ? payload.map(item => item.msg).join(' · ')
          : typeof payload === 'string' ? payload : (payload?.message || '');
      } catch (_) {
        try { detail = await response.text(); } catch (_) { /* empty response */ }
      }
      const error = new Error(detail || `Ошибка запроса (${response.status})`);
      error.status = response.status;
      error.detail = body?.detail && typeof body.detail === 'object' ? body.detail : null;
      throw error;
    }
    if (response.status === 204) return null;
    const type = response.headers.get('content-type') || '';
    return type.includes('application/json') ? response.json() : response.text();
  }

  function showLogin(message = '') {
    [...document.querySelectorAll('dialog[open]')].reverse().forEach(dialog => dialog.close());
    drafts.clear();
    browserRequests.length = 0;
    outgoingReference = outgoingService = '';
    testChats.clear();
    journalState.clear();
    lastChecks.clear();
    openLogs.clear();
    botsList.replaceChildren();
    document.getElementById('internal-bots-list').replaceChildren();
    integrationsList.replaceChildren();
    agentsList.replaceChildren();
    llmsList.replaceChildren();
    adminView.hidden = true;
    loginView.hidden = false;
    loginMessage.textContent = message;
    if (message) loginMessage.classList.add('error');
    else loginMessage.classList.remove('error');
  }

  function showAdmin() {
    loginView.hidden = true;
    adminView.hidden = false;
  }

  function showNotice(message, isError = false) {
    notice.textContent = message;
    notice.classList.toggle('error', isError);
    notice.hidden = !message;
  }

  function setActiveSection(name) {
    const aliases = { grants: 'bots', templates: 'bots' };
    const [page, recordId] = name.split('/', 2);
    const section = Object.hasOwn(aliases, page) ? aliases[page] : page;
    const selected = Object.hasOwn(sections, section) ? section : 'botx';
    if (selected !== activeSection) {
      sectionScroll.set(activeSection, mainContent.scrollTop);
      [...document.querySelectorAll('dialog[open]')].reverse().forEach(dialog => dialog.close());
    }
    activeSection = selected;
    document.getElementById('ai-quick-links').hidden = selected !== 'ai';
    createButton.setAttribute('aria-controls', dialogs[selected].id);
    createButton.textContent = { botx: 'Подключить BotX', bots: 'Создать бота', integrations: 'Добавить систему', ai: 'Создать агента' }[selected];
    document.querySelectorAll('.side-link').forEach(button => {
      const active = button.dataset.section === selected;
      button.classList.toggle('active', active);
      if (active) button.setAttribute('aria-current', 'page');
      else button.removeAttribute('aria-current');
    });
    Object.entries(sections).forEach(([key, section]) => { section.element.hidden = key !== selected; });
    document.getElementById('page-title').textContent = sections[selected].title;
    document.getElementById('page-description').textContent = sections[selected].description;
    showNotice('');
    mainContent.scrollTop = sectionScroll.get(selected) || 0;
    focusLinkedRecord(selected, recordId);
  }

  function focusLinkedRecord(section, id) {
    if (!id) return;
    const record = document.getElementById(`record-${section}-${id}`);
    if (!record) return;
    const disclosure = record.closest('details');
    if (disclosure) disclosure.open = true;
    const card = record.closest('.record-card');
    if (card?.hidden) {
      const toolbar = card.parentElement.previousElementSibling;
      const input = toolbar?.querySelector('input[type="search"]');
      const filter = toolbar?.querySelector('select');
      if (input && filter) {
        input.value = filter.value = '';
        input.dispatchEvent(new Event('input'));
      }
    }
    if (record.hidden) {
      const filter = disclosure?.querySelector('input[type="search"]');
      if (filter) {
        filter.value = '';
        filter.dispatchEvent(new Event('input'));
      }
    }
    record.focus({ preventScroll: true });
    record.scrollIntoView({ block: 'start' });
  }

  function recordLink(section, id, label) {
    const link = integrationText('a', label, 'record-link');
    link.href = `#${section}/${id}`;
    link.addEventListener('click', () => {
      if (link.hash === location.hash) focusLinkedRecord(section, id);
    });
    return link;
  }

  function linkList(nodes, empty) {
    if (!nodes.length) return empty;
    const list = integrationText('ul', '', 'link-list');
    for (const node of nodes) {
      const item = integrationText('li', '');
      item.append(node);
      list.append(item);
    }
    return list;
  }

  function filterBox(label, apply) {
    const field = integrationText('label', label, 'filter-box');
    const input = document.createElement('input');
    input.type = 'search';
    input.maxLength = 200;
    field.append(input);
    if (apply) input.addEventListener('input', () => apply(input.value.trim().toLocaleLowerCase()));
    return field;
  }

  function installListSearch(list, label, facetLabel) {
    const toolbar = integrationText('div', '', 'list-search');
    const empty = integrationText('p', 'По заданным условиям ничего не найдено.', 'field-help');
    const field = filterBox(label, apply);
    const facet = journalSelect(facetLabel, [['', 'Все']], '', 'category');
    const input = field.querySelector('input');
    const select = facet.querySelector('select');
    const records = () => [...list.querySelectorAll(':scope > .record-card')];

    function apply() {
      const term = input.value.trim().toLocaleLowerCase();
      const cards = records();
      for (const card of cards) {
        card.hidden = !card.dataset.search.includes(term) || Boolean(select.value && card.dataset.category !== select.value);
      }
      empty.hidden = !cards.length || cards.some(card => !card.hidden);
    }

    select.addEventListener('change', apply);
    toolbar.append(field, facet, empty);
    list.before(toolbar);
    return () => {
      const cards = records();
      const previous = select.value;
      const categories = [...new Set(cards.map(card => card.dataset.category).filter(Boolean))];
      toolbar.hidden = !cards.length;
      facet.hidden = categories.length < 2;
      select.replaceChildren(new Option('Все', ''), ...categories.map(name => new Option(name, name)));
      select.value = !facet.hidden && categories.includes(previous) ? previous : '';
      apply();
    };
  }

  function setRecordIdentity(card, section, id, category, ...search) {
    card.id = `record-${section}-${id}`;
    card.tabIndex = -1;
    card.dataset.category = category;
    card.dataset.search = [category, ...search].filter(Boolean).join(' ').toLocaleLowerCase();
  }

  async function copyValue(value, trigger, source = trigger.previousElementSibling) {
    try {
      await navigator.clipboard.writeText(value);
      const original = trigger.textContent;
      trigger.textContent = 'Скопировано';
      window.setTimeout(() => { trigger.textContent = original; }, 1400);
      return;
    } catch (_) { /* allow manual copying in insecure contexts */ }
    const selection = window.getSelection();
    if (!selection || !source) return;
    const range = document.createRange();
    range.selectNodeContents(source);
    selection.removeAllRanges();
    selection.addRange(range);
    const status = trigger.parentElement.querySelector('[role=status]');
    if (status) status.textContent = 'Значение выделено. Нажмите Ctrl+C или ⌘C.';
  }

  function copyable(value) {
    if (value === null || value === undefined || value === '') return '—';
    const container = integrationText('span', '', 'copy-value');
    const text = integrationText('code', String(value));
    const copy = integrationButton('Копировать', 'inline-button');
    const status = integrationText('span', '', 'copy-status');
    status.setAttribute('role', 'status');
    copy.addEventListener('click', () => copyValue(String(value), copy));
    container.append(text, copy, status);
    return container;
  }

  function makeEmpty(title, description) {
    const empty = document.createElement('div');
    empty.className = 'empty-state';
    const heading = document.createElement('strong');
    heading.textContent = title;
    const detail = document.createElement('span');
    detail.textContent = description;
    empty.append(heading, detail);
    return empty;
  }

  function connectionCheck(name, url, { label, pending, success, configured = true, disabledReason, fingerprint }) {
    const button = integrationButton(label);
    button.setAttribute('aria-label', `${label} · ${name}`);
    button.disabled = !configured;
    const resultNotice = integrationText('p', '', 'notice botx-check-result');
    resultNotice.setAttribute('role', 'status');
    const show = (text, state = '') => {
      resultNotice.className = 'notice botx-check-result ' + state;
      resultNotice.textContent = text;
    };
    const previous = lastChecks.get(url);
    if (!configured) show(disabledReason, 'neutral');
    else if (previous && previous.fingerprint === fingerprint) show(previous.text, previous.state);
    else show(label + ' · в этой сессии ещё не запускалась.', 'neutral');
    button.addEventListener('click', async () => {
      button.disabled = true;
      show(pending, 'neutral');
      let state = '';
      let message;
      try {
        const result = await api(url, { method: 'POST' });
        message = success(result);
        if (result.status === 'degraded') state = 'warning';
        else if (result.status === 'unavailable') state = 'error';
      } catch (error) {
        state = 'error';
        message = error.message;
      } finally {
        button.disabled = false;
      }
      const text = `${formatDate(new Date())} · ${message}`;
      if (!adminView.hidden) lastChecks.set(url, { fingerprint, text, state });
      show(text, state);
    });
    return { button, notice: resultNotice };
  }

  function renderBots() {
    botsList.replaceChildren();
    document.getElementById('bots-badge').textContent = String(bots.length);
    if (!bots.length) botsList.append(makeEmpty('Подключений пока нет', 'Добавьте учётные данные BotX.'));
    for (const bot of bots) {
      const row = document.createElement('article');
      row.className = 'template-card record-card';
      const systems = integrations.filter(system => system.routes.some(route => route.bot_id === bot.bot_id));
      setRecordIdentity(row, 'botx', bot.bot_id, bot.notification_ready ? 'Настроено' : 'Требует настройки', bot.name, bot.bot_id, bot.cts_url);
      const handler = bot.internal_bot_id ? [{ name: bot.internal_bot_name, section: 'bots', id: bot.internal_bot_id, type: 'bot', edge: 'exchange' }] : [];
      const state = integrationText('span', bot.notification_ready ? 'Настроено' : 'Требует настройки',
        `status-tag${bot.notification_ready ? '' : ' disabled'}`);
      const { button: check, notice: checkResult } = connectionCheck(
        bot.name, `/api/v1/admin/botx/${bot.bot_id}/check`, {
          label: 'Проверить CTS',
          pending: 'Запрашиваем список чатов у CTS…',
          success: result => `CTS доступен. Доступных чатов: ${result.chat_count}.`,
          configured: bot.notification_ready,
          disabledReason: 'Для проверки CTS сохраните адрес и ключ BotX.',
          fingerprint: JSON.stringify([bot.cts_url, bot.credential_revision, bot.notification_ready]),
        },
      );
      const key = integrationButton(bot.has_key ? 'Заменить ключ' : 'Установить ключ');
      key.id = `set-botx-key-${bot.bot_id}`;
      key.setAttribute('aria-haspopup', 'dialog');
      key.setAttribute('aria-controls', 'botx-key-dialog');
      key.addEventListener('click', () => openBotxKeyDialog(bot));
      const notify = integrationButton('Отправить сообщение');
      notify.id = `notify-botx-${bot.bot_id}`;
      notify.setAttribute('aria-haspopup', 'dialog');
      notify.setAttribute('aria-controls', 'botx-notify-dialog');
      notify.setAttribute('aria-label', `Отправить сообщение через «${bot.name}»`);
      notify.disabled = !bot.notification_ready;
      if (!bot.notification_ready) notify.title = 'Сначала сохраните учётные данные BotX.';
      notify.addEventListener('click', () => openBotxNotifyDialog(bot));
      const removeBotx = integrationButton('Удалить', 'remove-button');
      removeBotx.addEventListener('click', () => deleteRecord(removeBotx, `Удалить подключение BotX «${bot.name}»? Чаты, маршруты и ключи этих маршрутов будут удалены. Внутренний бот будет отвязан от подключения.`, `/api/v1/admin/botx/${bot.bot_id}`));
      row.append(
        recordHeading('botx', bot, check, notify, key, removeBotx),
        recordBody([
          ['Настройка', state],
          ['Bot ID', copyable(bot.bot_id)],
          ['Адрес CTS', copyable(bot.cts_url)],
          ['Ключ', bot.has_key ? 'Сохранён' : 'Отсутствует'],
          ['Внутренний бот', handler.length ? recordLink('bots', bot.internal_bot_id, bot.internal_bot_name) : recordLink('bots', '', 'Настроить бота')],
          ['Источники уведомлений', linkList(systems.map(item => recordLink('integrations', item.id, item.name)), 'Нет маршрутов')],
          ['Режим', handler.length ? 'Входящие и отправка' : 'Только отправка'],
        ], relationshipGraph({ name: bot.name, type: 'botx' }, {
          left: systems.map(system => ({ name: system.name, section: 'integrations', id: system.id, type: 'system', edge: 'send' })),
          right: handler,
        })),
        checkResult,
        deliveryLog(`/api/v1/admin/botx/${bot.bot_id}/logs`),
      );
      botsList.append(row);
    }
    refreshBotxSearch();
  }

  function fillTemplates(select, selected = 'echo') {
    select.replaceChildren(new Option('Выберите бэкенд команд', ''));
    for (const template of templates) select.add(new Option(template.name, template.id));
    if (selected && !templates.some(template => template.id === selected) && selected !== 'echo') {
      select.add(new Option(`${selected} · недоступен`, selected));
    }
    select.value = Array.from(select.options).some(option => option.value === selected) ? selected : '';
  }

  function internalSettings(form) {
    const fields = new FormData(form);
    const botxId = fields.get('botx_id');
    return {
      name: (fields.get('name') || '').trim(),
      botx_id: botxId === 'unlinked' ? null : botxId,
      external_system_id: Number(fields.get('external_system_id')) || null,
      template_id: fields.get('template_id'),
      groups_enabled: fields.has('groups_enabled'),
      agent_id: Number(fields.get('agent_id')) || null,
    };
  }

  function fillAgentSelect(select, currentAgentId) {
    select.replaceChildren(new Option('Без агента', ''));
    for (const agent of agents) {
      const bound = internalBots.find(bot => bot.id === agent.internal_bot_id);
      if (bound && agent.id !== currentAgentId) continue;
      const label = agent.llm_name ? `${agent.name} · ${agent.llm_name}` : agent.name;
      select.add(new Option(label, agent.id));
    }
    select.value = currentAgentId ? String(currentAgentId) : '';
    if (!agents.length) select.replaceChildren(new Option('Сначала создайте агента во вкладке AI', ''));
  }

  function botSystemLink(bot, system, template, agent) {
    const commands = system.slug ? template?.commands.filter(command =>
      command.external_system === system.slug && command.protocol === system.protocol
    ) || [] : [];
    const delegates = agent && (agent.a2a_target_ids === null
      ? system.protocol !== 'rest' && (agent.external_system_id ?? bot.external_system_id) === system.id
      : system.a2a_agents.some(target => agent.a2a_target_ids?.includes(target.id)));
    const usesLinkedSystem = bot.external_system_id === system.id;
    if (!commands.length && !delegates && !usesLinkedSystem) return null;
    const edge = delegates || system.protocol === 'a2a' ? 'a2a' : 'rest';
    return { edge, commands: edge === 'rest' ? commands.map(command => command.name) : [] };
  }

  function renderInternalBots() {
    const list = document.getElementById('internal-bots-list');
    const expanded = new Set([...grantViews].filter(([, view]) => view.details.open).map(([id]) => id));
    grantViews.clear();
    list.replaceChildren();
    if (!internalBots.length) list.append(makeEmpty('Нет внутренних ботов', 'Создайте бота и выберите для него подключение BotX.'));
    for (const handler of internalBots) {
      const connection = bots.find(bot => bot.bot_id === handler.botx_id);
      const card = document.createElement('article');
      card.className = 'template-card record-card';
      const template = templates.find(item => item.id === handler.template_id);
      const brain = agents.find(agent => agent.id === handler.agent_id) || null;
      const systems = integrations.flatMap(item => {
        const link = botSystemLink(handler, item, template, brain);
        return link ? [{ name: item.name, section: 'integrations', id: item.id, type: 'system', ...link }] : [];
      });
      setRecordIdentity(card, 'bots', handler.id, connection ? 'Подключён к BotX' : 'Без подключения', handler.name, template?.name, connection?.name, brain?.name,
        handler.groups_enabled ? 'Групповые чаты включены' : 'Групповые чаты выключены');
      const grant = integrationButton('Разрешить личный чат');
      grant.setAttribute('aria-haspopup', 'dialog');
      grant.addEventListener('click', () => openGrantDialog(handler, connection));
      const chat = integrationButton('Тестовый чат');
      chat.setAttribute('aria-haspopup', 'dialog');
      chat.addEventListener('click', () => openBotTestChat(handler, template));
      const removeBot = integrationButton('Удалить', 'remove-button');
      removeBot.addEventListener('click', () => deleteRecord(removeBot, `Удалить внутреннего бота «${handler.name}» и выданные на него права доступа?${brain ? ` Его агент «${brain.name}» будет удалён вместе с ним.` : ''}`, `/api/v1/admin/internal-bots/${handler.id}`));
      card.append(
        recordHeading('bots', handler, chat, removeBot),
        recordBody([
          ['Шаблон команд', template?.name || handler.template_id],
          ['Подключение BotX', connection ? recordLink('botx', connection.bot_id, connection.name) : 'Без подключения'],
          ['Агент для текста', brain ? recordLink('ai', 'agent-' + brain.id, brain.name) : 'Только команды'],
          ['Модель агента', brain?.llm_name || '—'],
          ['Групповые чаты', handler.groups_enabled ? 'Включены' : 'Выключены'],
          ['Внешние системы', linkList(systems.map(item => recordLink(item.section, item.id, item.name)), 'Не настроены')],
        ], relationshipGraph({ name: handler.name, type: 'bot' }, {
          left: connection ? [{ name: connection.name, section: 'botx', id: connection.bot_id, type: 'botx', edge: 'exchange' }] : [],
          right: systems,
          above: brain ? [{ name: brain.name, section: 'ai', id: 'agent-' + brain.id, type: 'agent' }] : [],
        })),
      );
      if (template?.commands.length) {
        const commandList = document.createElement('ul');
        commandList.className = 'command-list';
        for (const command of template.commands) {
          const row = document.createElement('li');
          row.append(integrationText('strong', command.name));
          if (command.description) row.append(integrationText('span', command.description));
          if (command.external_system) {
            row.append(integrationText('span',
              `${command.external_system} (${protocolLabels[command.protocol]}) · ${commandConnectionStatus(command)}`));
          }
          commandList.append(row);
        }
        card.append(recordDetails('Команды', commandList));
      }
      const entries = integrationText('div', '', 'data-list');
      const search = filterBox('Найти по Email, AD или HUID', () => renderGrants());
      const controls = integrationText('div', '', 'record-controls');
      const grantHelp = integrationText('p', 'Приглашение применяется к личному чату с этим ботом.', 'field-help');
      controls.append(grantHelp, grant);
      const details = recordDetails('Доступ к личному чату', controls, search, entries);
      details.open = expanded.has(handler.id);
      const summary = details.firstElementChild;
      grantViews.set(handler.id, { details, summary, entries, search, name: handler.name });
      card.append(details);
      list.append(card);
    }
    refreshBotSearch();
    renderGrants();
  }

  const testDialog = document.getElementById('bot-test-chat');
  const testForm = document.getElementById('bot-test-form');
  const testText = testForm.elements.text;
  const testSend = testForm.querySelector('[type="submit"]');
  const testCommands = document.getElementById('bot-test-command');
  const testMessages = document.getElementById('bot-test-messages');
  const testStatus = document.getElementById('bot-test-status');
  const testTools = document.getElementById('test-chat-tools');
  const testChats = new Map();
  let activeTestChat = null;

  function setTestReply(chat, message = null) {
    chat.reply = message;
    document.getElementById('bot-test-reply').hidden = !message;
    document.getElementById('bot-test-reply-text').textContent = message?.text || '';
  }

  function testChatIsOpen(chat) {
    return testDialog.open && activeTestChat === chat;
  }

  async function openBotTestChat(bot, template, reset = false) {
    if (!bot) return;
    clearTimeout(activeTestChat?.timer);
    const chat = { url: reset ? null : testChats.get(bot.id), name: bot.name, timer: null, messageIds: null };
    activeTestChat = chat;
    testForm.reset();
    setTestReply(chat);
    testMessages.replaceChildren(integrationText('p', 'Отправьте сообщение или выберите команду для проверки.', 'test-chat-empty'));
    testStatus.textContent = 'Открываем чат…';
    testSend.disabled = true;
    testCommands.replaceChildren(new Option('Выберите команду', ''));
    testTools.replaceChildren();
    const agent = agents.find(item => item.id === bot.agent_id);
    const description = document.getElementById('test-chat-description');
    description.textContent = `Личный тест · ${template?.name || bot.template_id}${agent ? ` · агент ${agent.name}` : ' · только команды'}`;
    for (const command of template?.commands || []) {
      const option = new Option(command.name + (command.description ? ' — ' + command.description : ''), command.name);
      if (command.name === '/summary') {
        option.textContent += ' (требует группового чата)';
        option.disabled = true;
      }
      testCommands.add(option);
    }
    if (template?.commands.some(command => command.name === '/ping')) {
      const ping = integrationButton('Подставить /ping', 'inline-button');
      ping.addEventListener('click', () => insertTestCommand('/ping'));
      testTools.append(ping);
    }
    const startOver = integrationButton('Начать новый тест', 'inline-button');
    startOver.addEventListener('click', async () => {
      if (await confirmAction('Начать новый тест', 'Будет открыт новый тестовый диалог с этим ботом.', 'Начать новый тест')) {
        if (testDialog.open) openBotTestChat(bot, template, true);
      }
    });
    testTools.append(startOver);
    testCommands.disabled = testCommands.options.length === 1;
    document.getElementById('bot-test-chat-heading').textContent = 'Тестовый чат · ' + bot.name;
    if (!testDialog.open) testDialog.showModal();
    try {
      if (!chat.url) {
        const url = '/api/v1/admin/internal-bots/' + bot.id + '/test-chats';
        const { chat_id } = await api(url, { method: 'POST' });
        if (!testChatIsOpen(chat)) return;
        chat.url = url + '/' + chat_id;
        testChats.set(bot.id, chat.url);
      }
      chat.agent = agent;
      testSend.disabled = false;
      testText.focus();
      await pollTestChat(chat);
    } catch (error) {
      if (testChatIsOpen(chat)) testStatus.textContent = error.message;
    }
  }

  function insertTestCommand(command) {
    if (testText.value && testText.value !== command) {
      testText.setRangeText(command, testText.selectionStart, testText.selectionEnd, 'end');
    } else testText.value = command;
    testText.focus();
  }

  async function pollTestChat(chat) {
    try {
      const result = await api(chat.url);
      if (!testChatIsOpen(chat)) return;
      const ids = result.messages.map(message => message.id).join(',');
      if (chat.messageIds !== ids) {
        chat.messageIds = ids;
        const entries = result.messages.map(message => {
          const fromUser = message.direction === 'incoming';
          const entry = integrationText('article', '', 'test-chat-message ' + message.direction);
          entry.append(integrationText('strong', fromUser ? 'Вы' : chat.name));
          if (message.created_at) {
            const time = integrationText('time', journalTime(message.created_at));
            time.dateTime = message.created_at;
            entry.append(time);
          }
          entry.append(integrationText('p', message.text));
          if (!fromUser) {
            const reply = integrationButton('Ответить');
            reply.addEventListener('click', () => {
              setTestReply(chat, message);
              testText.focus();
            });
            entry.append(reply);
          }
          return entry;
        });
        const nearBottom = testMessages.scrollHeight - testMessages.scrollTop - testMessages.clientHeight < 40;
        testMessages.replaceChildren(...(entries.length ? entries : [
          integrationText('p', 'Диалог пока пуст. Отправьте сообщение или команду.', 'test-chat-empty'),
        ]));
        if (nearBottom) testMessages.scrollTop = testMessages.scrollHeight;
      }
      const status = chat.sendError || (result.pending ? 'Бот обрабатывает сообщение…' : result.error || '');
      if (testStatus.textContent !== status) testStatus.textContent = status;
      if (chat.agent && result.agent_event_id && chat.eventId !== result.agent_event_id) {
        chat.eventId = result.agent_event_id;
        testTools.querySelector('[data-test-journal]')?.remove();
        const link = journalLink('Событие в журнале агента', `${agentsUrl}/${chat.agent.id}/journal`, chat.eventId);
        link.dataset.testJournal = '';
        testTools.append(link);
      }
    } catch (error) {
      if (testChatIsOpen(chat)) testStatus.textContent = error.message;
    } finally {
      if (testChatIsOpen(chat)) chat.timer = setTimeout(() => pollTestChat(chat), 1000);
    }
  }

  document.getElementById('bot-test-close').addEventListener('click', () => testDialog.close());
  testDialog.addEventListener('close', () => {
    if (testDialog.open) return;
    clearTimeout(activeTestChat?.timer);
    activeTestChat = null;
  });
  document.getElementById('bot-test-clear-reply').addEventListener('click', () => setTestReply(activeTestChat));
  testCommands.addEventListener('change', () => {
    if (!testCommands.value) return;
    insertTestCommand(testCommands.value);
    testCommands.value = '';
  });
  testForm.addEventListener('submit', async event => {
    event.preventDefault();
    const chat = activeTestChat;
    const text = testText.value;
    if (!chat?.url || testSend.disabled || !text.trim()) return;
    const reply = chat.reply;
    chat.sendError = '';
    testSend.disabled = true;
    try {
      await api(chat.url + '/messages', {
        method: 'POST', body: JSON.stringify({ text, reply_to: reply?.id }),
      });
      if (testChatIsOpen(chat)) {
        if (testText.value === text) testText.value = '';
        if (chat.reply === reply) setTestReply(chat);
      }
    } catch (error) {
      if (testChatIsOpen(chat)) testStatus.textContent = chat.sendError = error.message;
    } finally {
      if (testChatIsOpen(chat)) {
        testSend.disabled = false;
        testText.focus();
      }
    }
  });

  function commandConnectionStatus(command) {
    const system = integrations.find(item => item.slug === command.external_system);
    if (!system) return 'Система не добавлена';
    if (system.protocol !== command.protocol) return 'Выбран другой тип запросов';
    if (!system.outbound_url) return 'Укажите адрес API';
    if (system.outbound_auth_type !== 'none' && !system.outbound_token_set) return 'Укажите токен';
    return 'Подключение настроено';
  }

  function renderTemplateSystems(select) {
    const hint = document.getElementById('bot-template-systems');
    const template = templates.find(item => item.id === select.value);
    const systems = new Set(template?.commands.filter(command => command.external_system)
      .map(command => `${command.external_system} (${protocolLabels[command.protocol]})`));
    const commands = template?.commands.map(command => command.name) || [];
    hint.hidden = !commands.length;
    hint.textContent = commands.length
      ? `Команды: ${commands.join(', ')}.${systems.size ? ' Внешние системы: ' + [...systems].join(', ') + '.' : ''}`
      : '';
  }

  function updateIdentityFields() {
    const type = document.getElementById('grant-identity-type').value;
    const input = document.getElementById('grant-identity');
    const label = document.getElementById('grant-identity-label');
    const domainWrap = document.getElementById('ad-domain-field');
    const domain = document.getElementById('grant-ad-domain');
    const settings = {
      email: { label: 'Email', placeholder: 'user@example.com', autocomplete: 'email', inputType: 'email' },
      ad: { label: 'AD логин', placeholder: 'username', autocomplete: 'username', inputType: 'text' },
      huid: { label: 'HUID', placeholder: 'UUID пользователя', autocomplete: 'off', inputType: 'text' },
    }[type];
    label.textContent = settings.label;
    input.placeholder = settings.placeholder;
    input.autocomplete = settings.autocomplete;
    input.type = settings.inputType;
    domainWrap.hidden = type !== 'ad';
    domain.required = type === 'ad';
    refreshFieldHints(input.form);
  }

  function renderGrants() {
    const byBot = new Map();
    for (const grant of grants) {
      if (!byBot.has(grant.internal_bot_id)) byBot.set(grant.internal_bot_id, []);
      byBot.get(grant.internal_bot_id).push(grant);
    }
    for (const [id, view] of grantViews) {
      const botGrants = byBot.get(id) || [];
      view.summary.textContent = `Доступ к личному чату · ${botGrants.length}`;
      const query = view.search.querySelector('input').value.trim().toLocaleLowerCase();
      const matches = botGrants.filter(grant => [grant.identity, grant.ad_domain, grant.user_huid]
        .some(value => value?.toLocaleLowerCase().includes(query)));
      view.search.hidden = !botGrants.length;
      view.entries.replaceChildren(...matches.map(renderGrant));
      if (!matches.length) view.entries.append(integrationText('p', botGrants.length ? 'Пользователи не найдены.' : 'Доступы ещё не выданы.', 'muted'));
    }
  }

  function renderGrant(grant) {
    const row = integrationText('div', '', 'data-row');
    const details = integrationText('div', '', 'data-main');
    const user = grant.identity || grant.user_huid;
    const identityLabels = { email: 'Email', ad: 'AD аккаунт', huid: 'HUID' };
    const identityLabel = identityLabels[grant.identity_type] || 'Пользователь';
    const domain = grant.identity_type === 'ad' && grant.ad_domain ? ` · ${grant.ad_domain}` : '';
    details.append(integrationText('strong', user), integrationText('small', identityLabel + domain));
    if (grant.created_at) details.append(integrationText('small', `Выдан ${formatDate(grant.created_at)}`));
    const remove = integrationButton('Отозвать', 'remove-button');
    remove.setAttribute('aria-label', `Отозвать доступ для ${user}`);
    remove.addEventListener('click', async () => {
      const name = grantViews.get(grant.internal_bot_id)?.name || '';
      if (!(await confirmAction('Отозвать доступ к личному чату', `Пользователь «${user}» потеряет доступ к личному чату с ботом «${name}».`, 'Отозвать доступ'))) return;
      saveChanges(remove, async () => {
        await api(`/api/v1/admin/grants/${grant.id}`, { method: 'DELETE' });
        await loadGrants();
        grantViews.get(grant.internal_bot_id)?.summary.focus();
      }, 'Доступ отозван.');
    });
    row.append(details, remove);
    return row;
  }

  async function loadGrants() {
    grants = await api('/api/v1/admin/grants');
    renderGrants();
  }

  function integrationText(tag, value, className = '') {
    const element = document.createElement(tag);
    element.textContent = value;
    element.className = className;
    return element;
  }

  function integrationButton(label, className = 'button button-quiet') {
    const button = integrationText('button', label, className);
    button.type = 'button';
    return button;
  }

  function recordDetails(title, ...content) {
    const details = document.createElement('details');
    details.className = 'integration-log';
    details.append(integrationText('summary', title), ...content);
    return details;
  }

  function recordBody(attributes, graph) {
    const body = integrationText('div', '', 'record-body');
    const list = integrationText('dl', '', 'record-attributes');
    for (const [label, value] of attributes) {
      const term = integrationText('dt', label);
      const description = integrationText('dd', '');
      description.append(value);
      list.append(term, description);
    }
    body.append(list);
    if (graph) body.append(graph);
    return body;
  }

  const graphTypes = {
    botx: 'BotX', bot: 'Внутренний бот', system: 'Внешняя система', agent: 'Агент', a2a: 'Исполнитель A2A',
  };
  const graphRelations = {
    exchange: 'Сообщения', send: 'Уведомления', rest: 'Запросы REST', a2a: 'Поручения A2A',
  };

  function svgElement(tag, attributes = {}) {
    const element = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [key, value] of Object.entries(attributes)) element.setAttribute(key, value);
    return element;
  }

  function relationshipGraph(center, { left = [], right = [], above = [] } = {}) {
    const panel = integrationText('figure', '', 'relationship-graph');
    const nodeWidth = 126;
    const nodeHeight = 62;
    const spacing = 80;
    const padding = 8;
    const topGap = 24;
    const topColumns = Math.min(above.length, 3);
    const topSpacing = 12;
    const topWidth = topColumns * nodeWidth + Math.max(0, topColumns - 1) * topSpacing;
    const topHeight = above.length ? Math.ceil(above.length / topColumns) * spacing - (spacing - nodeHeight) : 0;
    const sideGap = side => side.some(item => item.commands?.length) ? 143 : 40;
    const leftGap = sideGap(left);
    const rightGap = sideGap(right);
    const topOverhang = Math.max(0, (topWidth - nodeWidth) / 2);
    const leftWidth = Math.max(topOverhang, left.length ? nodeWidth + leftGap : 0);
    const rightWidth = Math.max(topOverhang, right.length ? nodeWidth + rightGap : 0);
    const sideHeight = nodeHeight + (Math.max(1, left.length, right.length) - 1) * spacing;
    const raised = topHeight ? topHeight + topGap : 0;
    const width = padding * 2 + leftWidth + nodeWidth + rightWidth;
    const height = padding * 2 + sideHeight + raised;
    const root = {
      ...center, x: padding + leftWidth, y: padding + raised + sideHeight / 2,
    };
    const descriptions = [];
    const relationTypes = new Set();
    const svg = svgElement('svg', {
      width, height, viewBox: `0 0 ${width} ${height}`, role: 'img',
    });
    const edges = svgElement('g');
    const nodes = svgElement('g');
    svg.append(edges, nodes);

    function addNode(node, primary = false) {
      const y = node.y - nodeHeight / 2;
      const group = svgElement('g', { class: `graph-node graph-node-${node.type}${primary ? ' graph-node-primary' : ''}` });
      const title = svgElement('title');
      title.textContent = `${node.name} · ${graphTypes[node.type]}`;
      const label = svgElement('foreignObject', { x: node.x, y, width: nodeWidth, height: nodeHeight });
      const text = integrationText('div', '', 'graph-node-label');
      const extras = [];
      const name = integrationText('strong', '');
      name.append(node.section ? recordLink(node.section, node.id, node.name) : node.name);
      if (node.type === 'agent') {
        // The brain sits above the bot it thinks for: a pill with a brain glyph and the name.
        const brain = svgElement('text', {
          x: node.x + nodeWidth / 2, y: y + 17, 'text-anchor': 'middle', class: 'graph-brain',
        });
        brain.textContent = '🧠';
        text.classList.add('graph-node-label-brain');
        text.append(name);
        extras.push(brain);
      } else {
        text.append(name, integrationText('small', graphTypes[node.type]));
      }
      label.append(text);
      group.append(title, svgElement('rect', {
        x: node.x, y, width: nodeWidth, height: nodeHeight, rx: node.type === 'agent' ? 22 : 8,
      }), label, ...extras);
      nodes.append(group);
    }

    function arrow(x, y, dx, dy) {
      const backX = x - 6 * dx;
      const backY = y - 6 * dy;
      return `M ${backX + 4 * dy} ${backY - 4 * dx} L ${x} ${y} L ${backX - 4 * dy} ${backY + 4 * dx}`;
    }

    function addConnection(source, target, relation, commands = []) {
      const vertical = source.x === target.x;
      const dx = vertical ? 0 : Math.sign(target.x - source.x);
      const dy = vertical ? Math.sign(target.y - source.y) : 0;
      const x1 = source.x + nodeWidth / 2 + dx * (nodeWidth / 2 + 2);
      const x2 = target.x + nodeWidth / 2 - dx * (nodeWidth / 2 + 2);
      const mid = (x1 + x2) / 2;
      const y1 = source.y + dy * (nodeHeight / 2 + 2);
      const y2 = target.y - dy * (nodeHeight / 2 + 2);
      const path = vertical
        ? `M ${x1} ${y1} L ${x2} ${y2}`
        : `M ${x1} ${y1} C ${mid} ${y1}, ${mid} ${y2}, ${x2} ${y2}`;
      const both = relation === 'exchange' || relation === 'brain';
      const group = svgElement('g', { class: `graph-edge graph-edge-${relation}` });
      group.append(svgElement('path', { d: path }), svgElement('path', { d: arrow(x2, y2, dx, dy) }));
      if (both) group.append(svgElement('path', { d: arrow(x1, y1, -dx, -dy) }));
      if (commands.length) {
        const labelWidth = Math.abs(x2 - x1) - 10;
        const label = svgElement('foreignObject', { x: mid - labelWidth / 2, y: (y1 + y2) / 2 - 22, width: labelWidth, height: 18 });
        const names = commands.join(', ');
        const text = integrationText('div', names, 'graph-edge-label');
        text.title = names;
        label.append(text);
        group.append(label);
      }
      edges.append(group);
      const type = graphRelations[relation];
      if (type) relationTypes.add(relation);
      descriptions.push(`${source.name} ${both ? '↔' : '→'} ${target.name}${type ? ' · ' + type : ''}${commands.length ? ' · ' + commands.join(', ') : ''}`);
    }

    for (const [isLeft, side] of [[true, left], [false, right]]) {
      const top = root.y - (side.length - 1) * spacing / 2;
      side.forEach((item, index) => {
        const x = isLeft ? root.x - nodeWidth - leftGap : root.x + nodeWidth + rightGap;
        const node = { ...item, x, y: top + index * spacing };
        addNode(node);
        addConnection(isLeft ? node : root, isLeft ? root : node, item.edge, item.commands);
      });
    }
    if (above[0]?.type === 'agent') {
      const agent = { ...above[0], x: root.x, y: padding + nodeHeight / 2 };
      addNode(agent);
      addConnection(agent, root, 'brain');
    } else if (above.length) {
      const centerX = root.x + nodeWidth / 2;
      above.forEach((item, index) => {
        const col = index % topColumns;
        const row = Math.floor(index / topColumns);
        const rowLength = Math.min(topColumns, above.length - row * topColumns);
        const rowWidth = rowLength * nodeWidth + (rowLength - 1) * topSpacing;
        addNode({
          ...item, x: centerX - rowWidth / 2 + col * (nodeWidth + topSpacing),
          y: padding + nodeHeight / 2 + row * spacing,
        });
      });
      const groupBottom = padding + topHeight + 4;
      const groupHalfWidth = (topWidth - nodeWidth) / 2;
      edges.append(svgElement('path', {
        class: 'graph-edge graph-edge-membership',
        d: `M ${centerX - groupHalfWidth} ${groupBottom} H ${centerX + groupHalfWidth} M ${centerX} ${groupBottom} V ${root.y - nodeHeight / 2 - 2}`,
      }));
      descriptions.push(`Агенты A2A системы «${root.name}» · ${above.map(item => item.name).join(', ')}`);
    }
    addNode(root, true);

    svg.setAttribute('aria-label', descriptions.length
      ? descriptions.join('. ')
      : `${center.name}, ${graphTypes[center.type]}. Нет прямых связей.`);
    const scroller = integrationText('div', '', 'graph-scroll');
    scroller.append(svg);
    if (width > 175) svg.style.minWidth = `${Math.ceil(width * 0.85)}px`;
    if (width > 175 || height > 265) {
      scroller.setAttribute('role', 'region');
      scroller.tabIndex = 0;
      scroller.setAttribute('aria-label', 'Схема связей с прокруткой');
    }
    panel.append(scroller);
    const graphLinks = linkList([center, ...left, ...right, ...above]
      .filter(node => node.section)
      .map(node => recordLink(node.section, node.id, `${node.name} · ${graphTypes[node.type]}`)), '');
    if (graphLinks instanceof HTMLElement) {
      graphLinks.classList.add('graph-links');
      panel.append(graphLinks);
    }
    if (relationTypes.size) {
      const legend = integrationText('figcaption', '', 'graph-legend');
      for (const relation of relationTypes) {
        legend.append(integrationText('span', graphRelations[relation], `graph-key graph-key-${relation}`));
      }
      panel.append(legend);
    }
    return panel;
  }

  function formatDate(timestamp) {
    return new Date(timestamp).toLocaleString('ru-RU');
  }

  function journalSelect(label, options, value, name) {
    const field = integrationText('label', label, 'filter-box');
    const select = document.createElement('select');
    select.name = name;
    for (const [optionValue, text] of options) select.add(new Option(text, optionValue));
    select.value = value;
    field.append(select);
    return field;
  }

  function journalDate(label, value, name) {
    const field = integrationText('label', label, 'filter-box');
    const input = document.createElement('input');
    input.type = 'datetime-local';
    input.name = name;
    input.value = value || '';
    field.append(input);
    return field;
  }

  function journalLink(label, url, reference) {
    const button = integrationButton(label, 'inline-button');
    button.addEventListener('click', () => {
      const key = 'diagnostics:' + url;
      const state = journalState.get(key) || {};
      Object.assign(state, { reference: String(reference), status: '', kind: '', since: '', until: '' });
      journalState.set(key, state);
      openDiagnostics(url);
    });
    return button;
  }

  function journalEntry({ type, status, time, reference, details }) {
    const entry = integrationText('details', '', 'journal-entry');
    const summary = document.createElement('summary');
    const row = integrationText('span', '', 'journal-summary');
    for (const value of [type, status, time, reference]) row.append(integrationText('span', value));
    const body = integrationText('div', '', 'journal-detail');
    body.append(...details);
    summary.append(row);
    entry.append(summary, body);
    return entry;
  }

  function journalTime(value) {
    return value ? new Date(value).toLocaleString('ru-RU', { timeZoneName: 'short' }) : '—';
  }

  function journalPanel(url, { title, kinds, statuses, render, loadSummary, inline = true }) {
    const stateKey = inline ? url : 'diagnostics:' + url;
    const state = journalState.get(stateKey) || {};
    journalState.set(stateKey, state);
    const toolbar = integrationText('form', '', 'journal-toolbar');
    const reference = filterBox('ID записи, чата или поручения');
    const referenceInput = reference.querySelector('input');
    referenceInput.name = 'reference';
    referenceInput.value = state.reference || '';
    const apply = integrationButton('Применить');
    apply.type = 'submit';
    toolbar.append(
      reference,
      journalSelect('Тип события', [['', 'Все типы'], ...Object.entries(kinds)], state.kind || '', 'kind'),
      journalSelect('Статус', [['', 'Все статусы'], ...Object.entries(statuses)], state.status || '', 'status'),
      journalDate('Создано с', state.since, 'since'),
      journalDate('Создано до', state.until, 'until'),
      journalSelect('На странице', [['10', '10'], ['25', '25'], ['50', '50']], state.limit || '10', 'limit'),
      apply,
    );
    const report = integrationText('p', '', 'journal-status');
    report.setAttribute('role', 'status');
    const summary = integrationText('p', '', 'agent-summary');
    summary.hidden = !loadSummary;
    const entries = integrationText('div', '', 'journal-entries');
    const paging = integrationText('div', '', 'journal-pagination');
    const previous = integrationButton('Назад');
    const next = integrationButton('Дальше');
    const refresh = integrationButton('Обновить журнал');
    const pageLabel = integrationText('span', '', 'field-help');
    paging.append(previous, next, pageLabel, refresh);
    const content = [summary, toolbar, report, entries, paging];
    const panel = inline ? recordDetails(title, ...content) : integrationText('div', '', 'diagnostic-journal');
    if (!inline) panel.append(...content);
    panel.dataset.logKey = url;
    let stack = [null];
    let cursor;
    let index = 0;
    let loaded = false;
    let loading = false;
    let updated = '';

    async function load(page = index, before = stack[page], filters = state) {
      if (loading) return;
      loading = true;
      apply.disabled = refresh.disabled = previous.disabled = next.disabled = true;
      entries.setAttribute('aria-busy', 'true');
      report.classList.remove('error');
      report.textContent = 'Загружаем журнал…';
      try {
        const query = new URLSearchParams();
        for (const key of ['reference', 'kind', 'status', 'limit', 'since', 'until']) {
          const value = filters[key];
          if (!value) continue;
          query.set(key, ['since', 'until'].includes(key) ? new Date(value).toISOString() : value);
        }
        query.set('limit', filters.limit || '10');
        if (before) query.set('before_id', before);
        const [result, metrics] = await Promise.all([
          api(`${url}?${query}`),
          loadSummary && page === 0 ? loadSummary() : null,
        ]);
        if (filters !== state) {
          Object.assign(state, filters);
          stack = [null];
        }
        if (metrics) summary.textContent = metrics;
        index = page;
        stack[page] = before;
        cursor = result.next_before_id;
        const columns = integrationText('div', '', 'journal-summary journal-columns');
        for (const label of ['Событие', 'Статус', 'Создано', 'Запись']) columns.append(integrationText('span', label));
        const rows = result.entries.map(entry => render(entry, () => load()));
        entries.replaceChildren(...(rows.length ? [columns, ...rows] : []));
        updated = journalTime(new Date());
        loaded = true;
        report.textContent = result.entries.length
          ? `Обновлено ${updated} · время браузера`
          : 'Записей по выбранным условиям нет. Измените фильтры или обновите журнал.';
        pageLabel.textContent = `Страница ${index + 1} · записей ${result.entries.length}`;
      } catch (error) {
        report.classList.add('error');
        report.textContent = `Журнал не загрузился. ${error.message}${updated ? ` Последнее обновление: ${updated}.` : ''}`;
      } finally {
        loading = apply.disabled = refresh.disabled = false;
        previous.disabled = !index;
        next.disabled = !cursor;
        entries.removeAttribute('aria-busy');
      }
    }

    toolbar.addEventListener('submit', event => {
      event.preventDefault();
      const values = Object.fromEntries(new FormData(toolbar));
      values.reference = values.reference.trim();
      load(0, null, values);
    });
    previous.disabled = next.disabled = true;
    previous.addEventListener('click', () => load(index - 1));
    next.addEventListener('click', () => load(index + 1, cursor));
    refresh.addEventListener('click', () => load());
    if (inline) {
      panel.open = openLogs.has(url);
      panel.addEventListener('toggle', () => {
        if (!panel.isConnected) return;
        if (panel.open) {
          openLogs.add(url);
          if (!loaded) load();
        } else openLogs.delete(url);
      });
    }
    if (!inline || panel.open) load();
    return panel;
  }

  const diagnosticsDialog = document.getElementById('diagnostics-dialog');
  const diagnosticsScope = document.getElementById('diagnostics-source');
  const diagnosticsBody = document.getElementById('diagnostics-content');
  const browserRequests = [];

  function rememberRequest(path, method, started, response) {
    if (adminView.hidden) return;
    const pathname = new URL(path, location.origin).pathname;
    if (!pathname.startsWith('/api/v1/admin/') || ['/login', '/logout', '/session'].some(action => pathname.endsWith(action))) return;
    browserRequests.unshift({
      path: pathname,
      method: method || 'GET',
      status: response?.status,
      requestId: response?.headers.get('X-Request-ID'),
      duration: Math.max(0, Math.round(performance.now() - started)),
      time: new Date(),
    });
    if (browserRequests.length > 100) browserRequests.pop();
  }

  function renderBrowserRequests() {
    const rows = integrationText('div', '', 'journal-entries');
    const update = () => rows.replaceChildren(...browserRequests.map(item => journalEntry({
      type: item.method,
      status: item.status ? `HTTP ${item.status}` : 'Ошибка сети',
      time: journalTime(item.time),
      reference: `${item.duration} мс`,
      details: [recordBody([
        ['Путь', copyable(item.path)],
        ['ID запроса', copyable(item.requestId)],
      ]), ...(item.requestId ? [outboundLink('Связанные исходящие запросы', item.requestId)] : [])],
    })));
    const refresh = integrationButton('Обновить список');
    refresh.addEventListener('click', update);
    diagnosticsBody.append(
      integrationText('p', 'До 100 последних запросов этой вкладки. Видны метод, путь, HTTP-статус и время ответа. Заголовки, параметры и тела запросов не записываются.', 'field-help'),
      refresh, rows,
    );
    update();
  }

  const outboundServices = {
    llm: 'LLM', a2a: 'A2A', rest: 'REST', botx: 'BotX', external_check: 'Проверка HTTP API',
  };
  let outgoingReference = '';
  let outgoingService = '';

  function outboundLink(label, reference, service = '') {
    const button = integrationButton(label, 'inline-button');
    button.addEventListener('click', () => {
      outgoingReference = String(reference);
      outgoingService = service;
      openDiagnostics('outgoing');
    });
    return button;
  }

  function renderOutboundRequests() {
    const filters = integrationText('form', '', 'journal-toolbar');
    const search = filterBox('ID запроса или связанной записи');
    const input = search.querySelector('input');
    input.name = 'reference';
    input.value = outgoingReference;
    const service = journalSelect('Сервис', [['', 'Все сервисы'], ...Object.entries(outboundServices)], outgoingService, 'service');
    const apply = integrationButton('Найти');
    apply.type = 'submit';
    filters.append(search, service, apply);
    const status = integrationText('p', '', 'journal-status');
    status.setAttribute('role', 'status');
    const rows = integrationText('div', '', 'journal-entries');
    const note = 'До 500 последних HTTP-запросов текущего процесса. После перезапуска список очищается. Настроенные URL, заголовки и тела не записываются.';
    diagnosticsBody.append(integrationText('p', note, 'field-help'), filters, status, rows);
    async function load() {
      const args = new URLSearchParams(new FormData(filters));
      status.classList.remove('error');
      status.textContent = 'Загружаем запросы…';
      apply.disabled = true;
      try {
        const { entries } = await api('/api/v1/admin/http-activity?' + args);
        rows.replaceChildren(...entries.map(item => journalEntry({
          type: `${outboundServices[item.service] || item.service} · ${item.method}`,
          status: item.http_status ? `HTTP ${item.http_status}` : item.error || 'Ошибка',
          time: journalTime(item.created_at),
          reference: `${item.duration_ms} мс`,
          details: [recordBody([
            ['Маршрут', item.route], ['ID запроса', copyable(item.id)], ['Вызов админки', copyable(item.parent_id)],
            ...Object.entries(item.references || {}).map(([key, value]) => [
              { event_id: 'Событие', pass_id: 'Проход LLM', agent_id: 'Агент', task_id: 'Поручение',
                integration_id: 'Внешняя система', bot_id: 'Подключение BotX', llm_id: 'LLM-подключение',
                attempt: 'Попытка', check_attempt: 'Попытка проверки' }[key] || key,
              copyable(value),
            ]),
          ])],
        })));
        status.textContent = entries.length ? `Найдено: ${entries.length}` : 'По выбранным условиям запросов нет.';
      } catch (error) {
        status.classList.add('error');
        status.textContent = 'Запросы не загрузились. ' + error.message;
      } finally {
        apply.disabled = false;
      }
    }
    filters.addEventListener('submit', event => {
      event.preventDefault();
      outgoingReference = input.value.trim();
      outgoingService = service.querySelector('select').value;
      input.value = outgoingReference;
      load();
    });
    load();
  }

  function renderDiagnosticsSource() {
    const url = diagnosticsScope.value;
    diagnosticsBody.replaceChildren();
    if (url === 'requests') renderBrowserRequests();
    else if (url === 'outgoing') renderOutboundRequests();
    else if (url) {
      const agent = agents.find(item => url === `${agentsUrl}/${item.id}/journal`);
      diagnosticsBody.append(agent ? agentJournal(agent, false) : deliveryLog(url, false));
    }
  }

  function openDiagnostics(url = '') {
    const selected = url || diagnosticsScope.value || 'requests';
    const groups = [
      ['BotX', bots.map(bot => [`/api/v1/admin/botx/${bot.bot_id}/logs`, bot.name])],
      ['Внешние системы', integrations.map(system => [`${integrationsUrl}/${system.id}/logs`, system.name])],
      ['Агенты', agents.map(agent => [`${agentsUrl}/${agent.id}/journal`, agent.name])],
    ];
    diagnosticsScope.replaceChildren(
      new Option('Запросы этой вкладки', 'requests'),
      new Option('Исходящие HTTP-запросы шлюза', 'outgoing'),
    );
    for (const [label, options] of groups) {
      if (!options.length) continue;
      const group = document.createElement('optgroup');
      group.label = label;
      for (const [value, name] of options) group.append(new Option(name, value));
      diagnosticsScope.append(group);
    }
    diagnosticsScope.value = selected;
    if (!diagnosticsScope.value) diagnosticsScope.value = 'requests';
    renderDiagnosticsSource();
    if (!diagnosticsDialog.open) diagnosticsDialog.showModal();
  }

  diagnosticsScope.addEventListener('change', renderDiagnosticsSource);
  for (const shortcut of document.querySelectorAll('[data-ai-panel]')) {
    shortcut.addEventListener('click', event => {
      event.preventDefault();
      const heading = document.getElementById(shortcut.dataset.aiPanel);
      heading.tabIndex = -1;
      heading.focus({ preventScroll: true });
      heading.scrollIntoView({ block: 'start' });
    });
  }
  document.getElementById('diagnostics-button').addEventListener('click', () => openDiagnostics());
  diagnosticsDialog.addEventListener('close', () => diagnosticsBody.replaceChildren());

  const deliveryKinds = {
    notification: 'Уведомление', assignment_event: 'Событие поручения',
    bot_reply: 'Ответ бота', create_chat: 'Создание чата',
  };

  function deliveryLog(url, inline = true) {
    return journalPanel(url, {
      title: 'Журнал доставки', kinds: deliveryKinds, statuses: jobStatuses, inline,
      render(entry) {
        const type = entry.kind === 'assignment_event'
          ? eventKinds[entry.event_kind] || deliveryKinds.assignment_event
          : deliveryKinds[entry.kind] || deliveryKinds.bot_reply;
        const status = entry.status === 'completed' && ['message', 'summary'].includes(entry.kind)
          ? 'Доставка подтверждена' : jobStatuses[entry.status] || entry.status;
        const attributes = [
          ['Задача доставки', copyable(entry.job_id)], ['Чат', copyable(entry.chat_id)],
          ['Создано', journalTime(entry.created_at)], ['Доставлено', journalTime(entry.delivered_at)],
          ['Следующая попытка', journalTime(entry.retry_at)], ['Попыток', String(entry.attempts ?? 0)],
        ];
        if (entry.token_prefix) attributes.push(['Ключ', entry.token_prefix + '…']);
        if (entry.request_id) attributes.push(['ID запроса', copyable(entry.request_id)]);
        if (entry.run_id) attributes.push(['ID поручения', copyable(entry.run_id)]);
        if (entry.delivered_message_id) attributes.push(['ID сообщения', copyable(entry.delivered_message_id)]);
        if (entry.delivery_error) attributes.push(['Код ошибки', copyable(entry.delivery_error)]);
        const links = integrationText('div', '', 'journal-links');
        if (entry.bot_id && !url.includes('/botx/')) {
          links.append(journalLink('Запись в журнале BotX', `/api/v1/admin/botx/${entry.bot_id}/logs`, entry.job_id));
        }
        if (entry.integration_id && !url.includes('/notification-integrations/')) {
          const destination = `${integrationsUrl}/${entry.integration_id}/logs`;
          links.append(journalLink('Запись в журнале системы', destination, entry.job_id));
        }
        const details = [recordBody(attributes), links];
        if (entry.text) details.push(integrationText('p', entry.text, 'delivery-text'));
        return journalEntry({
          type, status, time: journalTime(entry.created_at), reference: `№ ${entry.job_id} · ${entry.bot_name || 'BotX'}`, details,
        });
      },
    });
  }

  function renderIntegration(integration) {
    const card = document.createElement('article');
    card.className = 'template-card record-card';
    setRecordIdentity(card, 'integrations', integration.id, protocolLabels[integration.protocol] || 'Прежнее подключение', integration.name, integration.slug, integration.outbound_url);
    const tokenList = document.createElement('div');
    tokenList.className = 'data-list';
    const activeTokens = integration.tokens.filter(token => !token.revoked_at);
    for (const token of integration.tokens) {
      const row = document.createElement('div');
      row.className = 'data-row';
      const info = document.createElement('div');
      info.className = 'data-main';
      const scope = token.bot_id
        ? `Только ${bots.find(bot => bot.bot_id === token.bot_id)?.name || token.bot_id}`
        : token.purpose === 'notification' ? 'Все маршруты системы' : 'Внешняя система';
      info.append(
        integrationText('strong', `${token.prefix}…`),
        integrationText('small', tokenPurposeLabels[token.purpose] || token.purpose),
        integrationText('small', `Область: ${scope}`),
        integrationText('small', `Выдан ${formatDate(token.created_at)}`),
        integrationText('small', token.revoked_at ? `Отозван ${formatDate(token.revoked_at)}` : 'Действует'),
      );
      row.append(info);
      const revoke = integrationButton('Отозвать', 'remove-button');
      revoke.addEventListener('click', async () => {
        if (!(await confirmAction('Отозвать API-ключ', `Ключ ${token.prefix}… системы «${integration.name}» перестанет принимать запросы.
Область: ${scope}.`, 'Отозвать ключ'))) return;
        saveChanges(revoke, async () => {
          await api(`${integrationsUrl}/${integration.id}/tokens/${token.id}`, { method: 'DELETE' });
          await loadTopology();
        }, 'API-ключ отозван.');
      });
      if (!token.revoked_at) row.append(revoke);
      tokenList.append(row);
    }
    const issue = integrationButton('Выпустить API-ключ');
    issue.id = `issue-token-${integration.id}`;
    issue.setAttribute('aria-haspopup', 'dialog');
    issue.addEventListener('click', () => openTokenDialog(integration));
    if (!activeTokens.length) tokenList.append(integrationText('p', 'Нет действующих API-ключей.', 'muted'));
    const credentials = recordDetails(`API-ключи внешней системы · ${activeTokens.length}`, tokenList, issue);
    credentials.id = `system-tokens-${integration.id}`;
    credentials.open = Boolean(document.getElementById(credentials.id)?.open);
    const connections = integration.routes.map(route => ({ name: route.bot_name, section: 'botx', id: route.bot_id, type: 'botx', edge: 'send' }));
    const routeLinks = integration.routes.map(route => {
      const scope = route.chat_ids?.length ? ` · чатов в списке: ${route.chat_ids.length}` : ' · без ограничения по чатам';
      const label = integrationText('span', '');
      label.append(recordLink('botx', route.bot_id, route.bot_name), scope);
      return label;
    });
    const clients = internalBots.flatMap(bot => {
      const template = templates.find(item => item.id === bot.template_id);
      const agent = agents.find(item => item.id === bot.agent_id);
      const link = botSystemLink(bot, integration, template, agent);
      return link ? [{ name: bot.name, section: 'bots', id: bot.id, type: 'bot', ...link }] : [];
    });
    const { button: check, notice: checkResult } = connectionCheck(
      integration.name, `${integrationsUrl}/${integration.id}/check`, {
        label: 'Проверить TCP-порт',
        pending: 'Открываем TCP-подключение…',
        success: result => `TCP-порт ${result.port} доступен. Проверка HTTP API доступна в меню «Ещё».`,
        configured: Boolean(integration.outbound_url),
        disabledReason: 'Для проверки TCP-порта укажите адрес API.',
        fingerprint: integration.outbound_url,
      },
    );
    const { button: httpCheck, notice: httpResult } = connectionCheck(
      integration.name, `${integrationsUrl}/${integration.id}/check-http`, {
        label: 'Проверить HTTP API', pending: 'Отправляем HEAD на сохранённый адрес…',
        configured: Boolean(integration.outbound_url),
        disabledReason: 'Для проверки HTTP API укажите адрес.',
        fingerprint: JSON.stringify([integration.outbound_url, integration.outbound_auth_type, integration.outbound_token_set, integration.verify_tls]),
        success(result) {
          const code = result.http_status ? ` · HTTP ${result.http_status}` : '';
          return `${result.method}${code} · ${result.latency_ms} мс · ${result.message}${result.tls ? ' ' + result.tls + '.' : ''}`;
        },
      },
    );
    const removeSystem = integrationButton('Удалить', 'remove-button');
    removeSystem.addEventListener('click', () => deleteRecord(removeSystem, `Удалить внешнюю систему «${integration.name}»? Связи и API-ключи будут удалены.`, `${integrationsUrl}/${integration.id}`));
    card.append(
      recordHeading('integrations', integration, check, httpCheck, removeSystem),
      recordBody([
        ['Назначение', integrationText('span', integration.description, 'record-description')],
        ['Маршруты уведомлений', linkList(routeLinks, 'Нет маршрутов')],
        ['Слаг', integration.slug || 'Не задан'],
        ['Тип запросов', protocolLabels[integration.protocol] || 'Прежнее подключение'],
        ['Адрес API', copyable(integration.outbound_url)],
        ['Авторизация запросов бота', outboundAuthLabels[integration.outbound_auth_type]],
      ], relationshipGraph({ name: integration.name, type: 'system' }, {
        left: clients,
        right: connections,
        above: integration.protocol === 'a2a'
          ? integration.a2a_agents.map(target => ({
            name: target.name, type: 'a2a', section: 'integrations', id: `${integration.id}-target-${target.id}`,
          })) : [],
      })),
      checkResult, httpResult,
      credentials, deliveryLog(`${integrationsUrl}/${integration.id}/logs`),
    );
    // Agents exist only on A2A systems: they inherit that system's connection.
    if (integration.protocol === 'a2a') {
      card.insertBefore(renderExternalA2ATargets(integration), credentials);
    }
    return card;
  }

  function renderExternalA2ATargets(integration) {
    const list = integrationText('div', '', 'data-list');
    const targets = integration.a2a_agents;
    const search = filterBox('Найти исполнителя по имени или идентификатору', term => {
      for (const row of list.querySelectorAll('.data-row')) row.hidden = !row.dataset.search.includes(term);
    });
    search.hidden = !targets.length;
    if (!targets.length) {
      list.append(integrationText('p', 'Исполнители используют адрес и авторизацию внешней системы.', 'muted'));
    }
    for (const target of targets) {
      const row = integrationText('div', '', 'data-row');
      const main = integrationText('div', '', 'data-main');
      const users = agents.filter(agent => agent.a2a_target_ids?.includes(target.id));
      row.dataset.search = `${target.name} ${target.slug}`.toLocaleLowerCase();
      row.id = `record-integrations-${integration.id}-target-${target.id}`;
      row.tabIndex = -1;
      const description = integrationText('details', '');
      description.append(integrationText('summary', 'Описание'), integrationText('p', target.description, 'delivery-text'));
      main.append(
        integrationText('strong', target.name),
        description,
        integrationText('small', `Идентификатор: ${target.slug || '—'}`),
        integrationText('small', target.endpoint ? 'Адрес задан у исполнителя' : `Адрес и авторизация системы · ${outboundAuthLabels[integration.outbound_auth_type]}`),
        copyable(target.endpoint || integration.outbound_url),
        linkList(users.map(agent => recordLink('ai', 'agent-' + agent.id, agent.name)), 'Доступ пока не выдан'),
      );
      const edit = integrationButton('Изменить');
      edit.setAttribute('aria-haspopup', 'dialog');
      edit.addEventListener('click', () => openA2ATargetDialog(integration, target));
      const remove = integrationButton('Удалить', 'remove-button');
      remove.addEventListener('click', () => deleteRecord(remove, `Удалить исполнителя «${target.name}» из системы «${integration.name}»?${users.length ? '\nДоступ потеряют: ' + users.map(agent => agent.name).join(', ') : ''}`,
        `${integrationsUrl}/${integration.id}/a2a-agents/${target.id}`));
      row.append(main, edit, remove);
      list.append(row);
    }
    const add = integrationButton('Добавить исполнителя A2A');
    add.setAttribute('aria-haspopup', 'dialog');
    add.addEventListener('click', () => openA2ATargetDialog(integration));
    list.append(add);
    const details = recordDetails(`Исполнители A2A · ${targets.length}`, search, list);
    details.id = `system-a2a-${integration.id}`;
    details.open = Boolean(document.getElementById(details.id)?.open);
    return details;
  }

  function renderIntegrations() {
    integrationsList.replaceChildren(...integrations.map(renderIntegration));
    if (!integrations.length) {
      integrationsList.append(makeEmpty('Нет внешних систем', 'Добавьте систему для уведомлений или запросов бота.'));
    }
    refreshIntegrationSearch();
  }

  async function loadTopology() {
    const requestId = ++topologyRequest;
    const [nextBots, nextInternalBots, nextTemplates, nextIntegrations, nextAgents, nextLlms] = await Promise.all([
      api('/api/v1/admin/botx'),
      api('/api/v1/admin/internal-bots'),
      api('/api/v1/admin/bot-templates'),
      api(integrationsUrl),
      api(agentsUrl),
      api(llmsUrl),
    ]);
    // A slower earlier request must never overwrite a newer snapshot.
    if (requestId !== topologyRequest || adminView.hidden) return;
    bots = nextBots;
    internalBots = nextInternalBots;
    templates = nextTemplates;
    integrations = nextIntegrations;
    agents = nextAgents;
    llms = nextLlms;
    const templateSelect = document.getElementById('bot-template');
    fillTemplates(templateSelect, templateSelect.value || 'echo');
    renderBots();
    renderInternalBots();
    renderIntegrations();
    renderLLMs();
    renderAgents();
    const [, id] = location.hash.slice(1).split('/', 2);
    if (id) focusLinkedRecord(activeSection, id);
  }

  async function saveChanges(button, action, message) {
    button.disabled = true;
    showNotice('');
    try {
      await action();
      showNotice(message);
      if (!button.isConnected) {
        notice.tabIndex = -1;
        notice.focus();
      }
    } catch (error) {
      showNotice(error.message, true);
    } finally {
      button.disabled = false;
    }
  }

  async function deleteRecord(button, question, path) {
    if (!(await confirmAction('Удаление записи', question, 'Удалить'))) return;
    saveChanges(button, async () => { await api(path, { method: 'DELETE' }); await loadAll(); }, 'Запись удалена.');
  }

  async function loadAll() {
    showNotice('');
    const refreshButton = document.getElementById('refresh-button');
    refreshButton.disabled = true;
    try {
      await loadTopology();
      await loadGrants();
    } catch (error) {
      if (!loginView.hidden) return;
      showNotice(error.message || 'Не удалось загрузить данные.', true);
    } finally {
      refreshButton.disabled = false;
    }
  }

  loginForm.addEventListener('submit', async event => {
    event.preventDefault();
    const button = loginForm.querySelector('button[type="submit"]');
    const formData = new FormData(loginForm);
    button.disabled = true;
    loginMessage.textContent = '';
    try {
      await api('/api/v1/admin/login', {
        method: 'POST',
        body: JSON.stringify({ token: formData.get('token') }),
      });
      loginForm.reset();
      showAdmin();
      setActiveSection(location.hash.slice(1));
      await loadAll();
    } catch (error) {
      showLogin(error.message || 'Не удалось выполнить вход. Проверьте административный токен.');
    } finally {
      button.disabled = false;
    }
  });

  const dialogConfigs = {
    botx: {
      path: '/api/v1/admin/botx',
      id: record => record.bot_id,
      title: 'Подключить BotX',
      submit: 'Подключить',
      message: 'BotX подключён.',
      read(form, record) {
        const fields = Object.fromEntries(new FormData(form));
        const data = {
          name: fields.name.trim(),
          cts_url: fields.cts_url.trim() || null,
        };
        if (!record) return { ...data, bot_id: fields.bot_id.trim(), secret_key: fields.secret_key };
        return data;
      },
      fill(form, record) {
        form.elements.bot_id.value = record?.bot_id || '';
        form.elements.bot_id.readOnly = Boolean(record);
        form.elements.cts_url.value = record?.cts_url || '';
        form.elements.cts_url.required = !record || Boolean(record.cts_url);
        form.elements.secret_key.required = !record;
        form.elements.secret_key.disabled = Boolean(record);
        document.getElementById('bot-secret-field').hidden = Boolean(record);

      },
    },
    bots: {
      path: '/api/v1/admin/internal-bots',
      id: record => record.id,
      title: 'Новый внутренний бот',
      submit: 'Создать бота',
      message: 'Внутренний бот создан.',
      read: internalSettings,
      fill(form, record) {
        fillTemplates(form.elements.template_id, record?.template_id);
        renderTemplateSystems(form.elements.template_id);
        const connection = form.elements.botx_id;
        const available = bots.filter(bot => !bot.internal_bot_id || bot.internal_bot_id === record?.id);
        connection.replaceChildren(new Option('Без подключения', 'unlinked'));
        for (const bot of available) connection.add(new Option(bot.name, bot.bot_id));
        connection.value = record?.botx_id || 'unlinked';
        const help = document.getElementById('internal-botx-hint');
        help.replaceChildren(available.length ? 'Подключение можно выбрать позже.' : 'Свободных подключений нет. ');
        if (!available.length) help.append(recordLink('botx', '', 'Подключения BotX'));
        const system = form.elements.external_system_id;
        system.replaceChildren(new Option('Без внешней системы', ''));
        for (const item of integrations) system.add(new Option(item.name, item.id));
        system.value = record?.external_system_id || '';
        fillAgentSelect(form.elements.agent_id, record?.agent_id);
        form.elements.groups_enabled.checked = record?.groups_enabled ?? true;
      },
    },
    integrations: {
      path: integrationsUrl,
      id: record => record.id,
      title: 'Новая внешняя система',
      submit: 'Добавить систему',
      message: 'Система добавлена.',
      read: readIntegrationSettings,
      fill(form, record) {
        form.elements.description.value = record?.description || '';
        form.elements.outbound_url.value = record?.outbound_url || '';
        form.elements.slug.value = record?.slug || '';
        const protocol = form.elements.protocol;
        const legacy = protocol.querySelector('option[value=""]');
        legacy.hidden = legacy.disabled = !record || Boolean(record.protocol);
        protocol.value = record ? record.protocol || '' : 'rest';
        integrationRecord = record;
        form.elements.outbound_auth_type.value = record?.outbound_auth_type || 'none';
        form.elements.a2a_source.value = record?.a2a_source || '';
        form.elements.a2a_confirmation_enabled.checked = Boolean(record?.a2a_confirmation_enabled);
        form.elements.a2a_input_enabled.checked = Boolean(record?.a2a_input_enabled);
        document.getElementById('integration-a2a-source-field').open = record?.protocol === 'a2a';
        form.elements.verify_tls.checked = record?.verify_tls ?? true;
        form.dataset.savedAuthType = record?.outbound_token_set ? record.outbound_auth_type : '';
        updateIntegrationConnectionFields(form);
        integrationRoutes.replaceChildren();
        for (const route of record?.routes || []) addRouteFields(route);
        updateAddRouteButton();
      },
    },
    ai: {
      // Agents use their own editor (prompt revisions); the heading only needs the record id.
      path: agentsUrl,
      id: record => record.id,
    },
    llm: {
      // LLM connections use their own dialog as well.
      path: llmsUrl,
      id: record => record.id,
    },
  };
  const recordEditors = {};

  function showSectionHelp(section) {
    const template = document.getElementById(`help-${section}`);
    helpContent.replaceChildren(template.content.cloneNode(true));
    document.getElementById('help-heading').textContent = `Справка · ${sections[section].title}`;

    if (section === 'integrations') {
      const system = helpContent.querySelector('[data-help-system]');
      const select = helpContent.querySelector('[data-help-bot]');
      const example = helpContent.querySelector('[data-help-send]');
      const scope = helpContent.querySelector('[data-help-scope]');
      const recipient = helpContent.querySelector('[data-help-recipient]');
      const exampleInfo = helpContent.querySelector('[data-help-example-info]');
      for (const item of integrations) system.add(new Option(item.name, item.id));
      helpContent.querySelector('[data-help-integration]').hidden = !integrations.length;

      function updateExample() {
        const integration = integrations.find(item => String(item.id) === system.value);
        const route = integration?.routes.find(item => item.bot_id === select.value);
        const allowedChats = Boolean(route?.chat_ids?.length);
        for (const option of recipient.options) option.disabled = allowedChats && option.value !== 'chat_id';
        if (allowedChats) recipient.value = 'chat_id';
        exampleInfo.textContent = allowedChats
          ? 'В этом маршруте разрешены только перечисленные чаты. Подставьте UUID из списка маршрута.'
          : 'Замените пример на идентификатор или адрес получателя.';
        const examples = { chat_id: 'CHAT_UUID', email: 'user@example.org', user_huid: 'USER_HUID', run_id: 'RUN_UUID' };
        const data = { [recipient.value]: examples[recipient.value], text: 'Проверка доставки' };
        if (scope.value === 'system' && recipient.value !== 'run_id') data.bot_id = select.value || 'BOTX_UUID';
        const command = [
          'curl -sS -X POST "$GATEWAY_URL/api/v1/messages"',
          '  -H "X-API-Key: $INTEGRATION_API_KEY"',
          '  -H "Content-Type: application/json"',
          `  --data '${JSON.stringify(data)}'`,
        ].join(' \\\n');
        example.textContent = command;
      }

      function updateRoutes() {
        const routes = integrations.find(item => String(item.id) === system.value)?.routes || [];
        select.replaceChildren(...routes.map(route => new Option(route.bot_name, route.bot_id)));
        helpContent.querySelector('[data-help-route]').hidden = !routes.length;
        helpContent.querySelector('[data-help-no-routes]').hidden = Boolean(routes.length);
        helpContent.querySelector('[data-help-scenario]').hidden = !routes.length;
        updateExample();
      }

      system.addEventListener('change', updateRoutes);
      select.addEventListener('change', updateExample);
      scope.addEventListener('change', updateExample);
      recipient.addEventListener('change', updateExample);
      updateRoutes();
    }

    const topics = [...helpContent.querySelectorAll('section > h3')];
    if (topics.length > 1) {
      const nav = integrationText('nav', '');
      nav.setAttribute('aria-label', 'Темы справки');
      for (const topic of topics) {
        const link = integrationButton(topic.textContent, 'inline-button');
        topic.tabIndex = -1;
        link.addEventListener('click', () => { topic.focus({ preventScroll: true }); topic.scrollIntoView({ block: 'start' }); });
        nav.append(link);
      }
      helpContent.prepend(nav);
    }
    for (const block of helpContent.querySelectorAll('pre')) {
      const actions = integrationText('div', '', 'help-copy');
      const copy = integrationButton('Копировать команду', 'inline-button');
      const status = integrationText('span', '', 'copy-status');
      status.setAttribute('role', 'status');
      block.after(actions);
      actions.append(copy, status);
      copy.addEventListener('click', () => copyValue(block.innerText, copy, block));
    }
    helpDialog.showModal();
  }

  function recordHeading(section, record, ...extraActions) {
    const heading = integrationText('div', '', 'card-heading');
    const edit = integrationButton('Редактировать');
    edit.id = `edit-${section}-${dialogConfigs[section].id(record)}`;
    edit.setAttribute('aria-haspopup', 'dialog');
    edit.setAttribute('aria-label', `Редактировать «${record.name}»`);
    edit.addEventListener('click', () => recordEditors[section](record, edit.id));
    const actions = integrationText('div', '', 'card-actions');
    const primary = extraActions.filter(button => !button.classList.contains('remove-button')).slice(0, 1);
    const secondary = extraActions.filter(button => !primary.includes(button));
    actions.append(edit, ...primary);
    if (secondary.length) {
      const menu = integrationText('details', '', 'card-menu');
      const summary = integrationText('summary', 'Ещё', 'button button-quiet');
      summary.setAttribute('aria-label', `Другие действия · ${record.name}`);
      const items = integrationText('div', '', 'card-menu-items');
      items.append(...secondary);
      menu.append(summary, items);
      actions.append(menu);
    }
    heading.append(integrationText('h3', record.name), actions);
    return heading;
  }

  function refreshFieldHints(form) {
    for (const field of form.querySelectorAll('.form-field > input, .form-field > select, .form-field > textarea')) {
      const label = field.previousElementSibling;
      if (!label?.matches('label')) continue;
      let required = label.querySelector('.required-note');
      if (!required) {
        required = integrationText('span', 'обязательно', 'required-note');
        required.setAttribute('aria-hidden', 'true');
        label.append(required);
      }
      required.hidden = !field.required || field.readOnly;
      const help = field.parentElement.querySelector('.field-help');
      if (help && field.id) {
        help.id ||= field.id + '-hint';
        field.setAttribute('aria-describedby', help.id);
      }
    }
  }

  function bindFormDialog(dialog, save, reload) {
    const form = dialog.querySelector('form');
    const submit = form.querySelector('button[type="submit"]');
    const cancel = form.querySelector('[data-close-dialog]');
    const errorNotice = form.querySelector('.create-error');
    const footer = submit.closest('.modal-actions');
    footer.before(errorNotice);
    errorNotice.tabIndex = -1;
    refreshFieldHints(form);
    form.addEventListener('invalid', event => event.target.setAttribute('aria-invalid', 'true'), true);
    form.addEventListener('input', event => event.target.removeAttribute('aria-invalid'));
    form.addEventListener('change', event => event.target.removeAttribute('aria-invalid'));

    cancel.addEventListener('click', () => dialog.close());
    dialog.addEventListener('cancel', event => {
      if (submit.disabled) event.preventDefault();
    });
    dialog.addEventListener('close', () => {
      form.reset();
      for (const field of form.querySelectorAll('[aria-invalid]')) field.removeAttribute('aria-invalid');
      errorNotice.hidden = true;
      errorNotice.textContent = '';
    });

    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (submit.disabled) return;
      submit.disabled = cancel.disabled = true;
      errorNotice.hidden = true;
      let result;
      try {
        result = await save(form);
      } catch (error) {
        if (dialog.open && !error.handled) {
          errorNotice.textContent = error.message;
          errorNotice.hidden = false;
          const invalid = Array.isArray(error.detail) ? form.elements[error.detail[0]?.loc?.at(-1)] : null;
          if (invalid instanceof HTMLElement && !invalid.disabled) invalid.focus();
          else errorNotice.focus();
        }
        return;
      } finally {
        submit.disabled = cancel.disabled = false;
      }
      dialog.close();
      try {
        await reload();
        if (result.focusId && !document.querySelector('dialog[open]')) {
          const trigger = document.getElementById(result.focusId);
          const menu = trigger?.closest('.card-menu');
          if (menu) menu.open = true;
          trigger?.focus();
        }
        showNotice(result.message);
        if (result.link) {
          notice.append(' ', result.link);
          result.link.focus();
        }
      } catch (error) {
        if (!adminView.hidden) showNotice(result.message + ' Список не обновился. ' + error.message, true);
      }
    });
  }

  function bindRecordDialog(section) {
    const dialog = dialogs[section];
    const config = dialogConfigs[section];
    const form = dialog.querySelector('form');
    let currentRecord = null;
    let focusId;
    bindFormDialog(dialog, async form => {
      const record = currentRecord;
      const target = record ? `${config.path}/${config.id(record)}` : config.path;
      const result = { message: record ? 'Изменения сохранены.' : config.message, focusId };
      await api(target, {
        method: record ? 'PUT' : 'POST', body: JSON.stringify(await config.read(form, record)),
      });
      return result;
    }, async () => {
      await loadTopology();
      if (section === 'bots') await loadGrants();
    });
    return (record = null, editId) => {
      currentRecord = record;
      focusId = editId;
      form.reset();
      form.elements.name.value = record?.name || '';
      config.fill(form, record);
      dialog.querySelector('h2').textContent = record ? 'Редактирование · ' + record.name : config.title;
      const description = dialog.querySelector('.panel-heading p');
      if (description) description.hidden = Boolean(record);
      form.querySelector('button[type="submit"]').textContent = record ? 'Сохранить' : config.submit;
      dialog.showModal();
      form.elements.name.focus();
    };
  }

  // ---------------------------------------------------------------------------------------
  // Agents: cards with a journal, and a prompt editor that keeps the user's text on conflicts
  // ---------------------------------------------------------------------------------------

  const agentWakeKinds = { message: 'Сообщение', result: 'Результат поручения', timer: 'Таймер' };
  const agentEventStatuses = {
    pending: 'В очереди', processing: 'Обрабатывается', done: 'Обработано', failed: 'Ошибка',
    skipped: 'Пропущено', dead: 'Исчерпаны попытки',
  };
  const agentPassStatuses = {
    processing: 'Идёт', decision_saved: 'Решение сохранено', error: 'Ошибка',
  };
  const agentActionKinds = {
    send_message: 'Ответ в BotX',
    submit_task: 'Поручение A2A',
    poll_task: 'Опрос результата A2A',
    confirm_question: 'Вопрос A2A в BotX',
    confirm_update: 'Обновление вопроса A2A в BotX',
    confirm_response: 'Ответ на вопрос A2A для Portal',
  };
  const agentActionStatuses = {
    pending: 'В очереди', processing: 'Отправляется', completed: 'Доставлено',
    failed: 'Ошибка', uncertain: 'Не подтверждено',
  };

  function renderAgents() {
    agentsList.replaceChildren();
    if (!agents.length) {
      agentsList.append(makeEmpty('Агентов пока нет', 'Создайте агента и привяжите его к боту для обработки текста.'));
    }
    for (const agent of agents) {
      const internal = internalBots.find(bot => bot.id === agent.internal_bot_id);
      const system = integrations.find(item => item.id === (agent.external_system_id ?? internal?.external_system_id));
      const targets = integrations.flatMap(item => item.a2a_agents
        .filter(target => agent.a2a_target_ids?.includes(target.id))
        .map(target => recordLink('integrations', `${item.id}-target-${target.id}`, target.name)));
      const legacy = agent.a2a_target_ids === null && system;
      const card = document.createElement('article');
      card.className = 'template-card record-card';
      const remove = integrationButton('Удалить', 'remove-button');
      remove.addEventListener('click', () => deleteRecord(remove,
        `Удалить агента «${agent.name}»? Промпт, диалоги, задачи и журнал агента будут удалены.`,
        `${agentsUrl}/${agent.id}`));
      setRecordIdentity(card, 'ai', 'agent-' + agent.id, internal && agent.llm_configured ? 'Готов' : 'Требует настройки', agent.name, internal?.name, agent.llm_name, agent.llm_model);
      const chat = integrationButton('Тестовый чат');
      chat.disabled = !internal;
      chat.addEventListener('click', () => openBotTestChat(internal, templates.find(template => template.id === internal.template_id)));
      const llm = integrationText('span', agent.llm_configured ? agent.llm_name : 'Не настроена',
        `status-tag${agent.llm_configured ? '' : ' disabled'}`);
      card.append(
        recordHeading('ai', agent, chat, remove),
        recordBody([
          ['Готовность', internal && agent.llm_configured ? 'Бот и модель настроены' : 'Для запуска привяжите бота и выберите модель'],
          ['Бот', internal ? recordLink('bots', internal.id, internal.name) : 'Не привязан'],
          ['LLM', agent.llm_id ? recordLink('ai', 'llm-' + agent.llm_id, agent.llm_name) : llm],
          ['Модель', agent.llm_model || 'Не выбрана'],
          ['Исполнители A2A', legacy ? recordLink('integrations', system.id, `${system.name} (прежнее подключение)`)
            : linkList(targets, 'Не выбраны')],
          ['Ревизия промпта', String(agent.prompt_revision)],
          ['Изменён', `${formatDate(agent.updated_at)} · ${agent.updated_by || '—'}`],
        ], internal ? relationshipGraph({ name: internal.name, section: 'bots', id: internal.id, type: 'bot' }, {
          above: [{ name: agent.name, type: 'agent' }],
        }) : null),
        agentJournal(agent),
      );
      agentsList.append(card);
    }
    refreshAgentSearch();
  }

  function renderLLMs() {
    llmsList.replaceChildren();
    document.getElementById('llms-badge').textContent = String(llms.length);
    if (!llms.length) {
      llmsList.append(makeEmpty('LLM-подключений пока нет', 'Добавьте модель: адрес API, тип, токен и имя модели.'));
    }
    for (const llm of llms) {
      const card = document.createElement('article');
      card.className = 'template-card record-card';
      setRecordIdentity(card, 'ai', 'llm-' + llm.id, llm.connector_name || llm.connector, llm.name, llm.model, llm.base_url);
      const { button: check, notice: checkResult } = connectionCheck(
        llm.name, `${llmsUrl}/${llm.id}/check`, {
          label: 'Проверить модель',
          pending: 'Отправляем тестовый запрос модели…',
          fingerprint: llm.updated_at,
          success: result => {
            if (result.status === 'unavailable') throw new Error(result.error || 'Модель недоступна');
            const latency = `${result.latency_ms} мс`;
            return result.status === 'degraded'
              ? `Лимит запросов · ${result.warning} · ${latency}`
              : `Модель отвечает: ${result.model} · ${latency}`;
          },
        },
      );
      const remove = integrationButton('Удалить', 'remove-button');
      remove.addEventListener('click', () => deleteRecord(remove,
        `Удалить LLM-подключение «${llm.name}»?${llm.agents.length ? ` Агентам (${llm.agents.map(agent => agent.name).join(', ')}) потребуется выбрать другое подключение.` : ''}`,
        `${llmsUrl}/${llm.id}`));
      const key = integrationText('span', llm.has_key ? 'Сохранён' : 'Не задан', `status-tag${llm.has_key ? '' : ' disabled'}`);
      card.append(
        recordHeading('llm', llm, check, remove),
        recordBody([
          ['Тип', llm.connector_name || llm.connector],
          ['Адрес API', copyable(llm.base_url)],
          ['Модель', llm.model],
          ['Ключ API', key],
          ['Используют', linkList(llm.agents.map(agent => recordLink('ai', 'agent-' + agent.id, agent.name)), 'Связанных агентов нет')],
        ]),
        checkResult,
      );
      llmsList.append(card);
    }
    refreshLlmSearch();
  }

  function agentJournal(agent, inline = true) {
    return journalPanel(`${agentsUrl}/${agent.id}/journal`, {
      title: 'Состояние и журнал агента', kinds: agentWakeKinds, statuses: agentEventStatuses, inline,
      render: (entry, reload) => renderJournalEntry(agent, entry, reload),
      async loadSummary() {
        try {
          const detail = await api(`${agentsUrl}/${agent.id}`);
          return `Диалогов: ${detail.conversations} · открытых поручений: ${detail.open_tasks} · событий в очереди: ${detail.pending_events}`;
        } catch (_) {
          return 'Сводка агента временно недоступна.';
        }
      },
    });
  }

  async function retryJournalItem(button, path, description, message, reload) {
    if (!(await confirmAction(button.textContent, description, button.textContent))) return;
    button.disabled = true;
    const feedback = button.parentElement.querySelector('[data-retry-feedback]');
    feedback.textContent = 'Ставим в очередь…';
    feedback.classList.remove('journal-error');
    try {
      await api(path, { method: 'POST' });
      feedback.textContent = message;
      const panel = button.closest('[data-log-key]');
      const key = button.closest('.journal-entry')?.dataset.eventId;
      await reload();
      const entry = panel?.querySelector(`.journal-entry[data-event-id="${key}"]`);
      if (entry) {
        entry.open = true;
        const status = entry.querySelector('[data-retry-feedback]');
        if (status) status.textContent = message;
        else entry.querySelector('.journal-detail')?.prepend(integrationText('p', message, 'field-help'));
      }
    } catch (error) {
      feedback.textContent = error.message;
      feedback.classList.add('journal-error');
    } finally {
      button.disabled = false;
    }
  }

  function retryFeedback() {
    const status = integrationText('p', '', 'field-help');
    status.dataset.retryFeedback = '';
    status.setAttribute('role', 'status');
    return status;
  }

  function renderJournalEntry(agent, entry, reload) {
    const event = entry.event;
    const attributes = [
      ['Событие', copyable(event.id)], ['Диалог', copyable(event.conversation_id)],
      ['Чат', copyable(event.chat_id)], ['Создано', journalTime(event.created_at)],
      ['Готово к обработке', journalTime(event.not_before)], ['Обработано', journalTime(event.processed_at)],
      ['Попыток обработки', String(event.attempts ?? 0)],
    ];
    const taskId = entry.task?.task_id || event.task_id;
    if (taskId) attributes.push(['Поручение', copyable(taskId)]);
    if (entry.task) {
      attributes.push(['Статус поручения', entry.task.status || '—']);
      if (entry.task.a2a_target) attributes.push(['Исполнитель A2A', entry.task.a2a_target.name]);
    }
    const details = [recordBody(attributes)];
    if (entry.pass) details.push(outboundLink('HTTP-запросы прохода LLM', entry.pass.id, 'llm'));
    if (taskId) details.push(outboundLink('HTTP-запросы поручения', taskId, 'a2a'));
    if (entry.task?.integration_id) {
      const system = integrations.find(item => item.id === entry.task.integration_id);
      if (system) details.push(recordLink('integrations', system.id, `Внешняя система · ${system.name}`));
    }
    if (event.text) details.push(integrationText('p', event.sender_name ? `${event.sender_name}: ${event.text}` : event.text, 'delivery-text'));
    if (event.error_detail) {
      details.push(integrationText('p', [event.error_detail.code, event.error_detail.message].filter(Boolean).join(' · '), 'journal-error'));
    }
    if (event.error) details.push(integrationText('p', event.error, 'delivery-text journal-error'));
    if (entry.pass) {
      const pass = entry.pass;
      const duration = pass.finished_at && pass.started_at
        ? ` · ${new Date(pass.finished_at) - new Date(pass.started_at)} мс` : '';
      details.push(integrationText('strong',
        `Проход LLM № ${pass.id} · ${agentPassStatuses[pass.status] || pass.status} · ревизия ${pass.prompt_revision}`
        + ` · ${pass.model || 'модель не указана'} · попыток: ${pass.attempts}${duration}`));
      if (pass.error) details.push(integrationText('p', pass.error, 'delivery-text journal-error'));
    }

    for (const action of entry.actions) {
      const line = integrationText('div', '', 'journal-action');
      line.append(integrationText('strong',
        `${agentActionKinds[action.kind] || action.kind} № ${action.id} · ${agentActionStatuses[action.status] || action.status}`));
      line.append(integrationText('p', `Попыток: ${action.attempts ?? 0} · Завершено: ${journalTime(action.completed_at)}`, 'field-help'));
      if (action.text) line.append(integrationText('p', action.text, 'delivery-text'));
      if (action.last_error) line.append(integrationText('p', action.last_error, 'journal-error'));
      if (action.delivered_message_id) line.append(copyable(action.delivered_message_id));
      if (['failed', 'uncertain'].includes(action.status) && action.kind !== 'confirm_response'
          && (action.kind !== 'confirm_question' || action.status !== 'uncertain')) {
        const retry = integrationButton(action.kind === 'send_message' ? 'Повторить доставку' : 'Повторить действие');
        const risk = action.status === 'uncertain'
          ? 'Доставка могла уже состояться. Убедитесь, что повтор не создаст дубликат.' : '';
        if (risk) line.append(integrationText('p', risk, 'journal-danger-hint'));
        retry.addEventListener('click', () => retryJournalItem(retry,
          `${agentsUrl}/${agent.id}/actions/${action.id}/retry`,
          `Действие № ${action.id} агента «${agent.name}» вернётся в очередь. ${risk}`,
          'Действие возвращено в очередь.', reload));
        line.append(retry, retryFeedback());
      }
      details.push(line);
    }
    if (['failed', 'skipped', 'dead'].includes(event.status)) {
      const controls = integrationText('div', '', 'form-actions');
      const retry = integrationButton('Перезапустить обработку');
      retry.addEventListener('click', () => retryJournalItem(retry,
        `${agentsUrl}/${agent.id}/events/${event.id}/retry`,
        `Агент «${agent.name}» заново обработает событие № ${event.id}.`,
        'Событие возвращено в очередь.', reload));
      controls.append(retry, retryFeedback());
      details.push(controls);
    }
    const row = journalEntry({
      type: agentWakeKinds[event.kind] || event.kind,
      status: agentEventStatuses[event.status] || event.status,
      time: journalTime(event.created_at),
      reference: `№ ${event.id}`,
      details,
    });
    row.dataset.eventId = event.id;
    return row;
  }

  const agentForm = document.getElementById('agent-form');
  const agentPrompt = document.getElementById('agent-prompt');
  const agentRevisionInfo = document.getElementById('agent-revision-info');
  const agentConflict = document.getElementById('agent-conflict');
  const agentFormError = agentForm.querySelector('.create-error');
  let agentRecord = null;
  let agentFocusId;
  let agentLoadedPrompt = '';
  let agentLoadedRevision = null;
  let agentExpectedRevision = null;
  let agentConflictDetail = null;
  let agentLoadRequest = 0;
  let overwriteRevision = null;
  const agentSubmit = agentForm.querySelector('[type="submit"]');
  const agentHistory = document.getElementById('agent-history');
  const agentHistoryContent = document.getElementById('agent-history-content');
  let historyCursor;
  let historyLoading = false;
  let historyStarted = false;

  async function loadAgentHistory() {
    if (historyLoading || !agentRecord) return;
    const request = agentLoadRequest;
    const url = `${agentsUrl}/${agentRecord.id}/revisions`;
    const feedback = integrationText('p', 'Загружаем ревизии…', 'field-help');
    feedback.setAttribute('role', 'status');
    agentHistoryContent.append(feedback);
    historyLoading = true;
    try {
      const page = await api(url + (historyCursor ? '?before=' + historyCursor : ''));
      if (request !== agentLoadRequest || !dialogs.ai.open) return;
      historyStarted = true;
      historyCursor = page.next_before;
      for (const revision of page.entries) {
        const row = recordDetails(
          `Ревизия ${revision.revision} · ${formatDate(revision.created_at)} · ${revision.author || 'Автор не указан'}`,
        );
        const pre = integrationText('pre', '');
        row.append(pre);
        let loaded = false;
        let loading = false;
        row.addEventListener('toggle', async () => {
          if (loaded || loading || !row.open) return;
          loading = true;
          pre.textContent = 'Загружаем текст…';
          try {
            const detail = await api(`${url}/${revision.revision}`);
            if (!row.isConnected) return;
            pre.textContent = detail.prompt;
            loaded = true;
          } catch (error) {
            pre.textContent = error.message + ' Сверните и снова откройте ревизию.';
          } finally {
            loading = false;
          }
        });
        agentHistoryContent.append(row);
      }
      if (!page.entries.length) agentHistoryContent.append(integrationText('p', 'Ревизий пока нет.', 'field-help'));
      if (historyCursor) {
        const more = integrationButton('Загрузить ранние ревизии');
        more.addEventListener('click', () => { more.remove(); loadAgentHistory(); });
        agentHistoryContent.append(more);
      }
    } catch (error) {
      if (request !== agentLoadRequest || !dialogs.ai.open) return;
      const retry = integrationButton('Повторить загрузку истории');
      retry.addEventListener('click', () => { retry.remove(); loadAgentHistory(); });
      feedback.textContent = error.message;
      agentHistoryContent.append(retry);
      return;
    } finally {
      if (request === agentLoadRequest) historyLoading = false;
      if (feedback.textContent === 'Загружаем ревизии…') feedback.remove();
    }
  }

  agentHistory.addEventListener('toggle', () => {
    if (agentHistory.open && !historyStarted) loadAgentHistory();
  });
  dialogs.ai.addEventListener('close', () => {
    if (dialogs.ai.open) return;
    agentHistoryContent.replaceChildren();
    document.getElementById('agent-current-prompt').textContent = '';
    document.getElementById('agent-draft-prompt').textContent = '';
    agentLoadedPrompt = '';
    agentConflictDetail = null;
  });

  const agentSaveLabel = () => agentConflictDetail ? 'Сначала разрешите конфликт' : agentRecord ? 'Сохранить' : 'Создать агента';
  const agentDraftKey = () => agentRecord?.id ?? 'new';

  agentPrompt.addEventListener('input', () => {
    if (agentPrompt.value === agentLoadedPrompt) drafts.delete(agentDraftKey());
    else drafts.set(agentDraftKey(), { text: agentPrompt.value, revision: agentExpectedRevision });
    if (agentConflictDetail) updatePromptComparison();
  });

  document.getElementById('agent-open-prompt').addEventListener('click', () => {
    agentPrompt.focus({ preventScroll: true });
    document.getElementById('agent-prompt-section').scrollIntoView({ block: 'start' });
  });

  function fillAgentSelects(record) {
    const select = agentForm.elements.internal_bot_id;
    const candidates = internalBots.filter(bot =>
      !agents.some(agent => agent.internal_bot_id === bot.id && agent.id !== record?.id));
    select.replaceChildren(new Option('Без бота — привязать позже', ''));
    for (const bot of candidates) select.add(new Option(bot.name, bot.id));
    select.value = record?.internal_bot_id || '';
    const llm = agentForm.elements.llm_id;
    llm.replaceChildren(new Option('Подключение не выбрано', ''));
    for (const item of llms) llm.add(new Option(`${item.name} · ${item.model}`, item.id));
    llm.value = record?.llm_id || '';
    const targets = document.getElementById('agent-a2a-targets');
    targets.replaceChildren();
    const search = filterBox('Поиск исполнителя', term => {
      for (const group of targets.querySelectorAll('fieldset')) {
        const choices = [...group.querySelectorAll('.a2a-target-choice')];
        for (const choice of choices) {
          choice.hidden = !choice.dataset.search.includes(term) && !choice.querySelector('input').checked;
        }
        group.hidden = choices.every(choice => choice.hidden);
      }
    });
    const legacy = agentForm.elements.legacy_a2a;
    const oldSystemId = record?.external_system_id ?? internalBots.find(bot => bot.id === record?.internal_bot_id)?.external_system_id;
    const showLegacy = Boolean(record && record.a2a_target_ids === null && oldSystemId);
    document.getElementById('agent-legacy-a2a').hidden = !showLegacy;
    legacy.checked = showLegacy;
    for (const system of integrations) {
      if (!system.a2a_agents.length) continue;
      const group = document.createElement('fieldset');
      group.className = 'a2a-target-group';
      group.append(integrationText('legend', system.name));
      for (const target of system.a2a_agents) {
        const wrapper = integrationText('div', '', 'a2a-target-choice');
        wrapper.dataset.search = `${system.name} ${target.name} ${target.slug}`.toLocaleLowerCase();
        const label = integrationText('label', '', 'check-label');
        const checkbox = document.createElement('input');
        checkbox.type = 'checkbox';
        checkbox.name = 'a2a_target_ids';
        checkbox.value = target.id;
        checkbox.checked = record?.a2a_target_ids?.includes(target.id) || false;
        const description = integrationText('details', '');
        description.append(integrationText('summary', 'Описание'), integrationText('p', target.description, 'field-help'));
        label.append(checkbox, target.name);
        wrapper.append(label, description);
        group.append(wrapper);
      }
      targets.append(group);
    }
    if (!targets.childElementCount) {
      const help = integrationText('p', 'Добавьте исполнителей. ', 'field-help');
      help.append(recordLink('integrations', '', 'Перейти к внешним системам'));
      targets.append(help);
    } else targets.prepend(search);
    setAgentTargetState();
  }

  function setAgentTargetState() {
    const legacy = agentForm.elements.legacy_a2a.checked;
    agentForm.querySelectorAll('.a2a-target-group').forEach(group => { group.disabled = legacy; });
  }
  agentForm.elements.legacy_a2a.addEventListener('change', setAgentTargetState);

  function showAgentFormError(message) {
    agentFormError.textContent = message;
    agentFormError.hidden = false;
    agentFormError.focus();
  }

  function updatePromptComparison() {
    const saved = (agentConflictDetail.current_prompt || '').split('\n');
    const draft = agentPrompt.value.split('\n');
    let first = 0;
    let end = 0;
    while (first < Math.min(saved.length, draft.length) && saved[first] === draft[first]) first += 1;
    while (end < Math.min(saved.length, draft.length) - first && saved.at(-end - 1) === draft.at(-end - 1)) end += 1;
    const display = (target, lines) => {
      const last = lines.length - end;
      const changed = integrationText('mark', lines.slice(first, last).join('\n'), 'prompt-change');
      target.replaceChildren(
        lines.slice(0, first).map(line => line + '\n').join(''),
        changed,
        end ? '\n' + lines.slice(last).join('\n') : '',
      );
    };
    display(document.getElementById('agent-current-prompt'), saved);
    display(document.getElementById('agent-draft-prompt'), draft);
  }

  function showPromptConflict(detail) {
    agentConflictDetail = detail;
    document.getElementById('agent-conflict-info').textContent = `Актуальная ревизия: ${detail.current_revision}.`;
    updatePromptComparison();
    agentConflict.hidden = false;
    agentConflict.querySelector('details').open = true;
    agentSubmit.textContent = agentSaveLabel();
    agentConflict.focus({ preventScroll: true });
    agentConflict.scrollIntoView({ block: 'start' });
  }

  async function openAgentDialog(record = null, editId) {
    const request = ++agentLoadRequest;
    agentRecord = record;
    agentHistory.open = historyStarted = historyLoading = false;
    agentHistory.hidden = !record;
    historyCursor = null;
    agentHistoryContent.replaceChildren();
    agentFocusId = editId;
    agentLoadedPrompt = '';
    agentLoadedRevision = record?.prompt_revision ?? null;
    agentExpectedRevision = agentLoadedRevision;
    agentConflictDetail = overwriteRevision = null;
    agentConflict.hidden = true;
    agentForm.reset();
    agentFormError.hidden = true;
    agentForm.elements.name.value = record?.name || '';
    const draft = drafts.get(agentDraftKey());
    agentPrompt.value = record ? '' : draft?.text || '';
    agentPrompt.disabled = Boolean(record);
    agentSubmit.disabled = Boolean(record);
    agentRevisionInfo.textContent = record ? 'Загружаем промпт…'
      : draft ? 'Черновик восстановлен из текущей сессии.' : 'Первая ревизия будет создана при сохранении.';
    fillAgentSelects(record);
    document.getElementById('agent-dialog-heading').textContent = record ? 'Редактирование · ' + record.name : 'Новый агент';
    dialogs.ai.querySelector('.panel-heading p').hidden = Boolean(record);
    agentSubmit.textContent = agentSaveLabel();
    dialogs.ai.showModal();
    agentForm.elements.name.focus();
    if (!record) return;
    try {
      const detail = await api(`${agentsUrl}/${record.id}`);
      if (request !== agentLoadRequest || !dialogs.ai.open) return;
      agentLoadedPrompt = detail.prompt;
      agentLoadedRevision = agentExpectedRevision = detail.prompt_revision;
      agentPrompt.value = draft?.text ?? detail.prompt;
      agentPrompt.disabled = agentSubmit.disabled = false;
      agentRevisionInfo.textContent = `Ревизия ${detail.prompt_revision} · ${formatDate(detail.updated_at)} · ${detail.updated_by || '—'}`
        + (draft ? ' · восстановлен черновик текущей сессии' : '');
      if (draft && draft.revision !== detail.prompt_revision && draft.text !== detail.prompt) {
        agentExpectedRevision = draft.revision;
        showPromptConflict({ current_revision: detail.prompt_revision, current_prompt: detail.prompt });
      }
    } catch (error) {
      if (request !== agentLoadRequest || !dialogs.ai.open) return;
      agentRevisionInfo.textContent = 'Промпт не загрузился.';
      agentSubmit.disabled = false;
      showAgentFormError(error.message + ' Закройте форму и попробуйте ещё раз.');
    }
  }

  document.getElementById('agent-take-current').addEventListener('click', async () => {
    if (!(await confirmAction('Взять актуальную версию', 'Текст текущей ревизии заменит ваш черновик.', 'Взять актуальную версию'))) return;
    if (!dialogs.ai.open || !agentConflictDetail) return;
    agentLoadedPrompt = agentPrompt.value = agentConflictDetail.current_prompt || '';
    agentLoadedRevision = agentExpectedRevision = agentConflictDetail.current_revision;
    drafts.delete(agentDraftKey());
    agentConflictDetail = null;
    agentConflict.hidden = true;
    agentSubmit.textContent = agentSaveLabel();
    agentRevisionInfo.textContent = `Ревизия ${agentLoadedRevision}`;
    agentPrompt.focus();
  });

  document.getElementById('agent-overwrite').addEventListener('click', async () => {
    const conflict = agentConflictDetail;
    if (!conflict || !agentForm.reportValidity()) return;
    if (!(await confirmAction('Перезаписать промпт', `Ваш черновик заменит ревизию ${conflict.current_revision} агента «${agentRecord.name}».`, 'Перезаписать'))) return;
    if (!dialogs.ai.open || agentConflictDetail !== conflict) return;
    overwriteRevision = conflict.current_revision;
    agentForm.requestSubmit();
  });

  bindFormDialog(dialogs.ai, async form => {
    const revision = overwriteRevision;
    overwriteRevision = null;
    if (agentConflictDetail && revision === null) {
      agentConflict.focus({ preventScroll: true });
      agentConflict.scrollIntoView({ block: 'start' });
      throw Object.assign(new Error('Конфликт ревизий'), { handled: true });
    }
    if (agentPrompt.disabled) throw new Error('Промпт не загрузился. Откройте форму ещё раз.');
    const prompt = form.elements.prompt.value;
    if (!prompt.trim()) throw new Error('Промпт агента не может быть пустым.');
    const record = agentRecord;
    const data = {
      name: form.elements.name.value.trim(),
      internal_bot_id: form.elements.internal_bot_id.value || null,
      llm_id: form.elements.llm_id.value || null,
      external_system_id: record?.external_system_id ?? null,
    };
    if (!form.elements.legacy_a2a.checked) {
      data.a2a_target_ids = new FormData(form).getAll('a2a_target_ids').map(Number);
    }
    // The prompt is sent with the revision it was loaded from, or omitted when untouched.
    if (!record || prompt !== agentLoadedPrompt) {
      data.prompt = prompt;
      if (record) data.expected_revision = revision ?? agentExpectedRevision;
    }
    try {
      await api(record ? `${agentsUrl}/${record.id}` : agentsUrl, {
        method: record ? 'PUT' : 'POST', body: JSON.stringify(data),
      });
    } catch (error) {
      if (record && error.status === 409 && error.detail?.code === 'revision_conflict') {
        showPromptConflict(error.detail);
        throw Object.assign(new Error('revision conflict shown in the editor'), { handled: true });
      }
      throw error;
    }
    drafts.delete(agentDraftKey());
    return { message: record ? 'Изменения сохранены.' : 'Агент создан.', focusId: agentFocusId };
  }, loadTopology);

  // ---------------------------------------------------------------------------------------
  // LLM connections
  // ---------------------------------------------------------------------------------------

  const llmForm = document.getElementById('llm-form');
  const llmFormError = llmForm.querySelector('.create-error');
  let llmRecord = null;
  let llmFocusId;

  function openLLMDialog(record = null, editId) {
    llmRecord = record;
    llmFocusId = editId;
    llmForm.reset();
    llmFormError.hidden = true;
    llmForm.elements.name.value = record?.name || '';
    llmForm.elements.connector.value = record?.connector || 'litellm_http';
    const authHint = document.getElementById('llm-connector-hint');
    authHint.hidden = !record?.auth_header_name && !record?.auth_scheme;
    authHint.textContent = record?.auth_header_name || record?.auth_scheme
      ? `Сохранён отдельный профиль авторизации: ${[record.auth_header_name, record.auth_scheme].filter(Boolean).join(' · ')}.`
      : '';
    llmForm.elements.base_url.value = record?.base_url || '';
    llmForm.elements.model.value = record?.model || '';
    llmForm.elements.timeout_seconds.value = record?.timeout_seconds ?? 60;
    llmForm.elements.verify_tls.checked = record?.verify_tls ?? true;
    llmForm.elements.ca_bundle.disabled = false;
    llmForm.elements.clear_ca_bundle.disabled = !record?.has_ca_bundle;
    document.getElementById('llm-clear-ca-bundle').hidden = !record?.has_ca_bundle;
    llmForm.elements.api_key.disabled = false;
    llmForm.elements.api_key.placeholder = record?.has_key ? 'Ключ сохранён' : '';
    llmForm.elements.clear_api_key.disabled = !record?.has_key;
    document.getElementById('llm-clear-key').hidden = !record?.has_key;
    document.getElementById('llm-key-help').textContent = record?.has_key
      ? 'Оставьте поле пустым, чтобы сохранить текущий ключ.'
      : 'Введите ключ, если провайдер требует авторизацию.';
    document.getElementById('llm-dialog-heading').textContent = record ? 'Редактирование · ' + record.name : 'Новое LLM-подключение';
    llmForm.querySelector('button[type="submit"]').textContent = record ? 'Сохранить' : 'Добавить LLM';
    llmDialog.showModal();
    llmForm.elements.name.focus();
  }

  llmForm.elements.clear_api_key.addEventListener('change', () => {
    llmForm.elements.api_key.disabled = llmForm.elements.clear_api_key.checked;
  });
  llmForm.elements.clear_ca_bundle.addEventListener('change', () => {
    llmForm.elements.ca_bundle.disabled = llmForm.elements.clear_ca_bundle.checked;
  });

  bindFormDialog(llmDialog, async form => {
    const record = llmRecord;
    const data = {
      name: form.elements.name.value.trim(),
      connector: form.elements.connector.value,
      base_url: form.elements.base_url.value.trim(),
      model: form.elements.model.value.trim(),
      clear_api_key: form.elements.clear_api_key.checked,
      timeout_seconds: Number(form.elements.timeout_seconds.value),
      verify_tls: form.elements.verify_tls.checked,
    };
    const key = form.elements.api_key.value.trim();
    if (key && !data.clear_api_key) data.api_key = key;
    const caBundle = form.elements.ca_bundle.value.trim();
    if (form.elements.clear_ca_bundle.checked) data.ca_bundle = null;
    else if (caBundle) data.ca_bundle = caBundle;
    if (!data.name) throw new Error('Укажите название LLM-подключения.');
    if (!data.model) throw new Error('Укажите имя модели.');
    await api(record ? `${llmsUrl}/${record.id}` : llmsUrl, {
      method: record ? 'PUT' : 'POST', body: JSON.stringify(data),
    });
    return { message: record ? 'Изменения сохранены.' : 'LLM-подключение добавлено.', focusId: llmFocusId };
  }, loadTopology);

  const a2aTargetDialog = document.getElementById('a2a-target-dialog');
  let a2aTargetContext;
  let a2aSlugTouched = false;

  function cleanSlugInput(value) {
    // A plain slug: dots and spaces (and any colon) become a dash, the rest goes.
    return value.toLowerCase().replace(/[\s.:]+/g, '-').replace(/[^a-z0-9_-]/g, '')
      .replace(/^-+/, '').slice(0, 64);
  }

  function slugify(value) {
    const latin = ['a','b','v','g','d','e','yo','zh','z','i','y','k','l','m','n','o','p','r','s','t','u','f','kh','ts','ch','sh','sch','','y','','e','yu','ya'];
    const cyrillic = 'абвгдеёжзийклмнопрстуфхцчшщъыьэюя';
    const transliterated = value.toLowerCase().replace(/[а-яё]/g, letter => latin[cyrillic.indexOf(letter)]);
    return cleanSlugInput(transliterated).replace(/-+$/, '');
  }

  const a2aTargetForm = a2aTargetDialog.querySelector('form');
  a2aTargetForm.elements.name.addEventListener('input', () => {
    if (!a2aSlugTouched) a2aTargetForm.elements.slug.value = slugify(a2aTargetForm.elements.name.value);
  });
  a2aTargetForm.elements.slug.addEventListener('input', event => {
    a2aSlugTouched = true;
    event.target.value = cleanSlugInput(event.target.value);
  });

  function openA2ATargetDialog(integration, target = null) {
    a2aTargetContext = { integration, target };
    const form = a2aTargetDialog.querySelector('form');
    form.reset();
    form.querySelector('.create-error').hidden = true;
    for (const field of ['name', 'description', 'slug']) form.elements[field].value = target?.[field] || '';
    a2aSlugTouched = Boolean(target?.slug);
    document.getElementById('a2a-target-heading').textContent = target ? 'Редактирование исполнителя A2A' : 'Новый исполнитель A2A';
    document.getElementById('a2a-target-system').textContent = integration.name;
    a2aTargetDialog.showModal();
  }
  bindFormDialog(a2aTargetDialog, async form => {
    const { integration, target } = a2aTargetContext;
    const data = {
      name: form.elements.name.value.trim(),
      description: form.elements.description.value,
      slug: form.elements.slug.value.trim(),
    };
    const path = `${integrationsUrl}/${integration.id}/a2a-agents`;
    await api(target ? `${path}/${target.id}` : path, {
      method: target ? 'PUT' : 'POST', body: JSON.stringify(data),
    });
    return { message: target ? 'Изменения сохранены.' : 'Внешний агент A2A добавлен.' };
  }, loadTopology);
  function updateIntegrationConnectionFields(form) {
    const protocol = form.elements.protocol.value;
    const isA2A = protocol === 'a2a';
    const auth = form.elements.outbound_auth_type;
    form.elements.slug.disabled = !protocol;
    form.elements.slug.required = Boolean(protocol);
    form.elements.outbound_url.required = isA2A;
    form.elements.outbound_url.placeholder = isA2A
      ? 'https://api.example.org/api/v1/a2a/tasks' : 'https://api.example.org/v1';
    document.getElementById('integration-url-label').textContent = isA2A
      ? 'Адрес приёма поручений A2A' : (protocol === 'rest' ? 'Базовый адрес API' : 'Адрес API');
    const needsToken = auth.value !== 'none';
    const canKeepToken = auth.value === form.dataset.savedAuthType;
    document.getElementById('integration-url-help').textContent = isA2A
      ? 'Укажите полный URL приёма поручений.'
      : 'Адрес можно оставить пустым для системы, которая только отправляет уведомления.';
    const basic = auth.value === 'basic';
    const basicChanged = Boolean(form.elements.basic_login.value || form.elements.basic_password.value);
    for (const field of [form.elements.basic_login, form.elements.basic_password]) {
      field.disabled = !basic;
      field.required = basic && (!canKeepToken || basicChanged);
    }
    document.getElementById('integration-basic').hidden = !basic;
    document.getElementById('integration-basic-help').textContent = canKeepToken
      ? 'Оставьте оба поля пустыми, чтобы сохранить учётные данные.' : 'Укажите логин и пароль для HTTP Basic.';
    const showToken = needsToken && !basic;
    form.elements.outbound_token.required = showToken && !canKeepToken;
    form.elements.outbound_token.disabled = !showToken;
    document.getElementById('integration-outbound-token-field').hidden = !showToken;
    document.getElementById('integration-outbound-token-help').hidden = !showToken || !canKeepToken;
    form.elements.a2a_source.disabled = !isA2A;
    form.elements.a2a_confirmation_enabled.disabled = !isA2A;
    form.elements.a2a_input_enabled.disabled = !isA2A;
    const advanced = document.getElementById('integration-a2a-source-field');
    advanced.hidden = !isA2A;
    if (isA2A && (form.elements.a2a_source.value || form.elements.a2a_confirmation_enabled.checked
        || form.elements.a2a_input_enabled.checked)) advanced.open = true;
    const impact = document.getElementById('integration-protocol-impact');
    const effects = integrationChangeImpact(integrationRecord, protocol);
    impact.hidden = !effects;
    impact.textContent = effects;
    refreshFieldHints(form);
  }

  const internalForm = document.getElementById('internal-bot-form');
  internalForm.elements.template_id.addEventListener('change', event => renderTemplateSystems(event.target));
  const integrationForm = document.getElementById('integration-form');
  let integrationRecord;
  for (const field of ['basic_login', 'basic_password']) {
    integrationForm.elements[field].addEventListener('input', () => updateIntegrationConnectionFields(integrationForm));
  }
  integrationForm.elements.slug.addEventListener('input', event => {
    event.target.value = cleanSlugInput(event.target.value);
  });
  integrationForm.elements.protocol.addEventListener('change', () => {
    if (integrationForm.elements.protocol.value === 'a2a') {
      document.getElementById('integration-a2a-source-field').open = true;
    }
    updateIntegrationConnectionFields(integrationForm);
  });
  integrationForm.elements.outbound_auth_type.addEventListener('change', () => updateIntegrationConnectionFields(integrationForm));
  for (const section of ['botx', 'bots', 'integrations']) recordEditors[section] = bindRecordDialog(section);
  recordEditors.ai = openAgentDialog;
  recordEditors.llm = openLLMDialog;
  createButton.addEventListener('click', () => recordEditors[activeSection]());
  document.getElementById('create-llm-button').addEventListener('click', () => openLLMDialog());
  document.querySelectorAll('[data-help-section]').forEach(button => {
    button.addEventListener('click', () => showSectionHelp(button.dataset.helpSection));
  });

  document.addEventListener('click', event => {
    if (document.querySelector('dialog[open]')) return;
    for (const menu of document.querySelectorAll('.card-menu[open]')) {
      if (!menu.contains(event.target)) menu.open = false;
    }
  });
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || document.querySelector('dialog[open]')) return;
    const opened = document.querySelector('.card-menu[open]');
    if (opened) {
      opened.open = false;
      opened.querySelector('summary').focus();
    }
  });
  window.addEventListener('hashchange', () => setActiveSection(location.hash.slice(1)));
  document.querySelectorAll('.side-link').forEach(button => {
    button.addEventListener('click', () => { location.hash = button.dataset.section; });
  });
  const integrationRoutes = document.getElementById('integration-routes');
  const addRouteButton = document.getElementById('add-integration-route');

  function updateAddRouteButton() {
    const selects = [...integrationRoutes.querySelectorAll('select')];
    const selected = new Set(selects.map(item => item.value).filter(Boolean));
    for (const select of selects) {
      for (const option of select.options) {
        option.disabled = Boolean(option.value && option.value !== select.value && selected.has(option.value));
      }
    }
    addRouteButton.disabled = selects.length >= Math.min(bots.length, 100);
    addRouteButton.textContent = bots.length ? 'Добавить маршрут BotX' : 'Сначала подключите BotX';
  }

  function addRouteFields(route = null) {
    const row = document.createElement('div');
    row.className = 'route-fields';
    const label = document.createElement('label');
    label.className = 'field-label';
    label.append('Подключение BotX');
    const select = document.createElement('select');
    select.required = true;
    label.append(select);
    const remove = document.createElement('button');
    remove.className = 'remove-button';
    remove.type = 'button';
    remove.textContent = 'Убрать маршрут';
    const chatsLabel = integrationText('label', 'Разрешённые чаты (UUID через пробел или запятую)', 'field-label route-chats');
    const chats = document.createElement('textarea');
    chats.rows = 2;
    chats.maxLength = 4200;
    chats.value = (route?.chat_ids || []).join('\n');
    chatsLabel.append(chats, integrationText('span', 'Пустой список разрешает уведомления во все доступные чаты.', 'field-help'));
    row.append(label, remove, chatsLabel);
    select.addEventListener('change', updateAddRouteButton);
    chats.addEventListener('input', () => chats.setCustomValidity(''));
    select.add(new Option(bots.length ? 'Выберите BotX' : 'Сначала подключите BotX', ''));
    for (const bot of bots) select.add(new Option(bot.name, bot.bot_id));
    select.value = route?.bot_id || '';
    remove.addEventListener('click', () => {
      const next = row.nextElementSibling || row.previousElementSibling;
      row.remove();
      updateAddRouteButton();
      (next?.querySelector('select') || addRouteButton).focus();
    });
    integrationRoutes.append(row);
    updateAddRouteButton();
    return select;
  }

  addRouteButton.addEventListener('click', () => addRouteFields().focus());

  function integrationChangeImpact(record, protocol) {
    if (record?.protocol !== 'a2a' || protocol === 'a2a' || !record.a2a_agents.length) return '';
    const affected = agents.filter(agent => record.a2a_agents.some(target => agent.a2a_target_ids?.includes(target.id)));
    const users = affected.length ? ` Доступ потеряют: ${affected.map(agent => agent.name).join(', ')}.` : '';
    return `При сохранении будут удалены исполнители A2A: ${record.a2a_agents.map(target => target.name).join(', ')}.${users}`;
  }

  async function readIntegrationSettings(form, record) {
    const routes = [];
    const botIds = new Set();
    for (const row of integrationRoutes.children) {
      const botId = row.querySelector('select').value;
      if (botIds.has(botId)) throw new Error('Каждый BotX можно выбрать только один раз.');
      botIds.add(botId);
      const input = row.querySelector('textarea');
      const ids = [...new Set(input.value.trim().split(/[\s,]+/).filter(Boolean))];
      if (ids.length > 100 || ids.some(id => !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(id))) {
        input.setCustomValidity('Укажите до 100 UUID чатов в формате xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx.');
        input.reportValidity();
        throw Object.assign(new Error('Неверный UUID чата'), { handled: true });
      }
      const current = record?.routes.find(route => route.bot_id === botId)?.chat_ids || [];
      routes.push({ bot_id: botId, ...(ids.join(' ') === current.join(' ') ? {} : { chat_ids: ids }) });
    }
    const fields = new FormData(form);
    const basic = fields.get('outbound_auth_type') === 'basic';
    const login = fields.get('basic_login');
    if (basic && login?.includes(':')) throw new Error('Логин HTTP Basic не может содержать двоеточие.');
    const token = basic && login ? `${login}:${fields.get('basic_password')}` : fields.get('outbound_token');
    const protocol = fields.get('protocol') || null;
    const effects = integrationChangeImpact(record, protocol);
    const previousSlug = record?.slug;
    const slugChanged = previousSlug && previousSlug !== fields.get('slug');
    const removed = record?.routes.filter(route => !botIds.has(route.bot_id)) || [];
    const warnings = [
      effects,
      slugChanged ? `Команды, которые используют «${previousSlug}», потеряют связь с системой.` : '',
      removed.length ? `Будут удалены маршруты и их ключи: ${removed.map(route => route.bot_name).join(', ')}.` : '',
    ].filter(Boolean);
    if (warnings.length && !(await confirmAction(`Изменения системы «${record.name}»`, warnings.join('\n'), 'Подтвердить изменения'))) {
      throw Object.assign(new Error('Изменения отменены'), { handled: true });
    }
    return {
      name: (fields.get('name') || '').trim(),
      description: fields.get('description'),
      slug: fields.get('slug') || null,
      protocol,
      outbound_url: (fields.get('outbound_url') || '').trim() || null,
      outbound_auth_type: fields.get('outbound_auth_type'),
      verify_tls: form.elements.verify_tls.checked,
      a2a_source: fields.get('a2a_source')?.trim() || null,
      a2a_confirmation_enabled: protocol === 'a2a' && form.elements.a2a_confirmation_enabled.checked,
      a2a_input_enabled: protocol === 'a2a' && form.elements.a2a_input_enabled.checked,
      ...(token ? { outbound_token: token } : {}),
      ...(effects ? { delete_a2a_agents: true } : {}),
      routes,
    };
  }

  const tokenDialog = document.getElementById('token-dialog');
  const tokenResult = document.getElementById('issued-token-result');
  const closeTokenButton = document.getElementById('close-token-dialog');
  const confirmTokenButton = document.getElementById('confirm-issue-token');
  const copyTokenButton = document.getElementById('copy-issued-token');
  const tokenMessage = document.getElementById('token-dialog-message');
  const tokenPurpose = document.getElementById('token-purpose');
  const tokenBot = document.getElementById('token-bot');
  const tokenBotField = document.getElementById('token-bot-field');
  const tokenSaved = document.getElementById('token-saved');
  let tokenTarget;

  function showTokenMessage(message, error = false) {
    tokenMessage.textContent = message;
    tokenMessage.classList.toggle('error', error);
    tokenMessage.hidden = !message;
  }

  function updateTokenScope() {
    // Keys for portal callbacks are scoped to the external system, not to a BotX route.
    const external = tokenPurpose.value !== 'notification';
    tokenBotField.hidden = external;
    tokenBot.disabled = external;
    const scopeHelp = document.getElementById('token-scope-help');
    scopeHelp.textContent = !tokenTarget.routes.length ? 'Настройте хотя бы один маршрут для доставки уведомлений.'
      : tokenBot.value === '*' ? 'Ключ сможет использовать все маршруты этой системы.' : 'Ключ будет работать только с выбранным подключением BotX.';
    confirmTokenButton.disabled = !external && (!tokenBot.value || !tokenTarget.routes.length);
  }

  function openTokenDialog(system) {
    tokenTarget = system;
    document.getElementById('token-dialog-heading').textContent = 'Выпустить API-ключ';
    document.getElementById('token-system-name').textContent = system.name;
    tokenPurpose.value = 'notification';
    tokenPurpose.disabled = false;
    tokenBot.replaceChildren(new Option('Выберите маршрут', ''));
    for (const route of system.routes) {
      const suffix = route.chat_ids?.length ? ` · разрешено чатов: ${route.chat_ids.length}` : '';
      tokenBot.add(new Option(route.bot_name + suffix, route.bot_id));
    }
    if (system.routes.length) tokenBot.add(new Option('Все маршруты системы', '*'));
    tokenBot.value = system.routes.length === 1 ? system.routes[0].bot_id : '';
    updateTokenScope();
    issuedToken.value = '';
    tokenSaved.checked = false;
    closeTokenButton.disabled = false;
    copyTokenButton.textContent = navigator.clipboard ? 'Скопировать' : 'Выделить ключ';
    tokenResult.hidden = copyTokenButton.hidden = true;
    confirmTokenButton.hidden = false;
    closeTokenButton.textContent = 'Отмена';
    showTokenMessage('');
    tokenDialog.showModal();
  }
  tokenPurpose.addEventListener('change', updateTokenScope);
  tokenBot.addEventListener('change', updateTokenScope);
  tokenSaved.addEventListener('change', () => { closeTokenButton.disabled = !tokenSaved.checked; });

  closeTokenButton.addEventListener('click', () => tokenDialog.close());
  tokenDialog.addEventListener('cancel', event => {
    if (closeTokenButton.disabled) event.preventDefault();
  });
  tokenDialog.addEventListener('close', () => {
    issuedToken.value = '';
    tokenResult.hidden = true;
    if (activeSection === 'integrations' && !adminView.hidden) {
      document.getElementById(`issue-token-${tokenTarget?.id}`)?.focus();
    }
  });
  confirmTokenButton.addEventListener('click', async () => {
    const system = tokenTarget;
    const purpose = tokenPurpose.value;
    const route = tokenBot.value;
    if (confirmTokenButton.disabled || (purpose === 'notification' && !route)) return;
    confirmTokenButton.disabled = closeTokenButton.disabled = true;
    tokenPurpose.disabled = tokenBot.disabled = true;
    showTokenMessage('');
    try {
      const scope = purpose === 'notification'
        ? { purpose, bot_id: route === '*' ? null : route }
        : { purpose };
      const result = await api(`${integrationsUrl}/${system.id}/tokens`, {
        method: 'POST',
        body: JSON.stringify(scope),
      });
      if (tokenDialog.open && tokenTarget === system) {
        issuedToken.value = result.token;
        tokenResult.hidden = copyTokenButton.hidden = false;
        // The scope is now fixed for the issued key, so the controls must not suggest otherwise.
        tokenPurpose.disabled = true;
        tokenBot.disabled = true;
        confirmTokenButton.hidden = true;
        document.getElementById('token-dialog-heading').textContent = 'Ключ выпущен';
        closeTokenButton.textContent = 'Готово';
        issuedToken.focus();
        issuedToken.select();
      }
    } catch (error) {
      if (tokenDialog.open) showTokenMessage(error.message, true);
      return;
    } finally {
      if (tokenResult.hidden) {
        tokenPurpose.disabled = closeTokenButton.disabled = false;
        updateTokenScope();
      }
    }
    try {
      await loadTopology();
    } catch (error) {
      const message = 'API-ключ выпущен. Список не обновился. ' + error.message;
      if (tokenDialog.open && tokenTarget === system) showTokenMessage(message, true);
      else if (!adminView.hidden) showNotice(message, true);
    }
  });
  copyTokenButton.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(issuedToken.value);
      if (tokenDialog.open) showTokenMessage('API-ключ скопирован. Подтвердите, что сохранили его.');
    } catch (_) {
      if (!tokenDialog.open) return;
      issuedToken.focus();
      issuedToken.select();
      showTokenMessage('Ключ выделен. Нажмите Ctrl+C или ⌘C, затем подтвердите сохранение.');
    }
  });

  const botxKeyDialog = document.getElementById('botx-key-dialog');
  let keyBotId;
  function openBotxKeyDialog(bot) {
    keyBotId = bot.bot_id;
    document.getElementById('botx-key-heading').textContent = `${bot.has_key ? 'Заменить' : 'Установить'} ключ · ${bot.name}`;
    botxKeyDialog.showModal();
  }
  bindFormDialog(botxKeyDialog, async form => {
    const botId = keyBotId;
    const secretKey = new FormData(form).get('secret_key');
    await api(`/api/v1/admin/botx/${botId}/secret-key`, {
      method: 'PATCH',
      body: JSON.stringify({ secret_key: secretKey }),
    });
    lastChecks.delete(`/api/v1/admin/botx/${botId}/check`);
    return { message: 'Ключ BotX сохранён.', focusId: `set-botx-key-${botId}` };
  }, loadTopology);


  const botxNotifyDialog = document.getElementById('botx-notify-dialog');
  let notifyBot;
  function openBotxNotifyDialog(bot) {
    notifyBot = bot;
    document.getElementById('botx-notify-heading').textContent = `Отправить сообщение · ${bot.name}`;
    botxNotifyDialog.showModal();
  }
  bindFormDialog(botxNotifyDialog, async form => {
    const fields = new FormData(form);
    const result = await api(`/api/v1/admin/botx/${notifyBot.bot_id}/notify`, {
      method: 'POST',
      body: JSON.stringify({ email: (fields.get('email') || '').trim(), text: fields.get('text') }),
    });
    return {
      message: `Сообщение поставлено в очередь. Задача № ${result.job_id}.`,
      link: journalLink('Открыть запись доставки', `/api/v1/admin/botx/${notifyBot.bot_id}/logs`, result.job_id),
      focusId: `notify-botx-${notifyBot.bot_id}`,
    };
  }, loadTopology);


  const grantDialog = document.getElementById('grant-dialog');
  let grantBotId;
  function openGrantDialog(handler, connection) {
    grantBotId = handler.id;
    document.getElementById('grant-dialog-heading').textContent = `Разрешить личный чат · ${handler.name}`;
    const type = document.getElementById('grant-identity-type');
    for (const option of type.options) option.disabled = option.value !== 'huid' && !connection?.notification_ready;
    type.value = connection?.notification_ready ? 'email' : 'huid';
    document.getElementById('grant-connection-help').hidden = Boolean(connection?.notification_ready);
    updateIdentityFields();
    grantDialog.showModal();
  }
  bindFormDialog(grantDialog, async form => {
    const fields = new FormData(form);
    const botId = grantBotId;
    const grant = {
      internal_bot_id: botId,
      identity_type: fields.get('identity_type'),
      identity: (fields.get('identity') || '').trim(),
      permission: 'use',
    };
    if (grant.identity_type === 'ad') grant.ad_domain = (fields.get('ad_domain') || '').trim();
    if (grant.identity_type !== 'huid') {
      const match = await api('/api/v1/admin/grants/resolve', { method: 'POST', body: JSON.stringify(grant) });
      if (!(await confirmAction('Разрешить личный чат', `Пользователь: ${match.display_name || grant.identity}\nHUID: ${match.user_huid}`, 'Выдать доступ'))) {
        throw Object.assign(new Error('Доступ не выдан'), { handled: true });
      }
      if (!grantDialog.open || grantBotId !== botId) throw Object.assign(new Error('Диалог закрыт'), { handled: true });
      grant.resolved_huid = match.user_huid;
    }
    await api('/api/v1/admin/grants', { method: 'POST', body: JSON.stringify(grant) });
    const view = grantViews.get(botId);
    if (view) view.details.open = true;
    return { message: 'Доступ выдан.' };
  }, loadGrants);
  document.getElementById('grant-identity-type').addEventListener('change', updateIdentityFields);
  document.getElementById('refresh-button').addEventListener('click', loadAll);
  document.getElementById('logout-button').addEventListener('click', async event => {
    const button = event.currentTarget;
    button.disabled = true;
    try { await api('/api/v1/admin/logout', { method: 'POST' }); }
    catch (_) { /* credentials still leave the page even if the session expired */ }
    showLogin('');
    document.getElementById('admin-token').focus();
    button.disabled = false;
  });

  updateIdentityFields();

  (async () => {
    try {
      await api('/api/v1/admin/session');
      showAdmin();
      setActiveSection(location.hash.slice(1));
      await loadAll();
    } catch (_) {
      if (loginView.hidden) showLogin('');
    }
  })();
})();
