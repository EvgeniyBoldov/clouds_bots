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
    assignment_events: 'Для событий поручений (Копатыч)',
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
      description: 'LLM-подключения и агенты — мозг внутренних ботов с версионированным промптом.',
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
  const jobStatuses = {
    pending: 'В очереди', processing: 'Отправляется', polling: 'Отправляется',
    completed: 'Принято BotX', failed: 'Ошибка доставки',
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
    let response;
    try {
      response = await fetch(path, { credentials: 'include', ...rest, headers: requestHeaders });
    } catch (_) {
      throw new Error('Нет связи с сервером. Проверьте подключение.');
    }
    if (response.status === 401 && path !== '/api/v1/admin/login') {
      showLogin('Сессия завершена. Войдите снова.');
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
    document.querySelector('dialog[open]')?.close();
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
    const section = Object.hasOwn(aliases, name) ? aliases[name] : name;
    const selected = Object.hasOwn(sections, section) ? section : 'botx';
    if (selected !== activeSection) document.querySelector('dialog[open]')?.close();
    activeSection = selected;
    createButton.setAttribute('aria-controls', dialogs[selected].id);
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

  function connectionCheck(name, url, pending, success, configured = true, disabledTitle = 'Сначала сохраните адрес системы.') {
    const button = integrationButton('Проверить связь');
    button.setAttribute('aria-label', `Проверить связь с «${name}»`);
    button.disabled = !configured;
    if (!configured) button.title = disabledTitle;
    const resultNotice = integrationText('p', '', 'notice botx-check-result');
    resultNotice.setAttribute('role', 'status');
    resultNotice.hidden = true;
    button.addEventListener('click', async () => {
      button.disabled = true;
      resultNotice.hidden = false;
      resultNotice.classList.remove('error');
      resultNotice.textContent = pending;
      try {
        resultNotice.textContent = success(await api(url, { method: 'POST' }));
      } catch (error) {
        resultNotice.classList.add('error');
        resultNotice.textContent = error.message;
      } finally {
        button.disabled = false;
      }
    });
    return { button, notice: resultNotice };
  }

  function renderBots() {
    botsList.replaceChildren();
    document.getElementById('bot-count').textContent = String(bots.length);
    document.getElementById('bots-badge').textContent = String(bots.length);
    if (!bots.length) botsList.append(makeEmpty('Подключений пока нет', 'Добавьте учётные данные BotX.'));
    for (const bot of bots) {
      const row = document.createElement('article');
      row.className = 'template-card record-card';
      const systems = integrations.filter(system => system.routes.some(route => route.bot_id === bot.bot_id));
      const handler = bot.internal_bot_id ? [{ name: bot.internal_bot_name, type: 'bot', edge: 'exchange' }] : [];
      const state = integrationText('span', bot.notification_ready ? 'Подключён' : 'Недоступен',
        `status-tag${bot.notification_ready ? '' : ' disabled'}`);
      const { button: check, notice: checkResult } = connectionCheck(
        bot.name, `/api/v1/admin/botx/${bot.bot_id}/check`, 'Проверяем доступ к CTS…',
        result => `CTS доступен. Доступных чатов: ${result.chat_count}.`,
        bot.notification_ready,
        'Сначала сохраните учётные данные BotX.',
      );
      const key = integrationButton('Установить ключ');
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
        recordHeading('botx', bot, key, notify, check, removeBotx),
        recordBody([
          ['Статус', state],
          ['Bot ID', integrationText('span', bot.bot_id, 'mono')],
          ['CTS URL', bot.cts_url || 'Не указан'],
          ['Режим', handler.length ? 'Входящие и отправка' : 'Только отправка'],
        ], relationshipGraph({ name: bot.name, type: 'botx' }, {
          left: systems.map(system => ({ name: system.name, type: 'system', edge: 'send' })),
          right: handler,
        })),
        checkResult,
        deliveryLog(`/api/v1/admin/botx/${bot.bot_id}/logs`),
      );
      botsList.append(row);
    }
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
        return link ? [{ name: item.name, type: 'system', ...link }] : [];
      });
      const grant = integrationButton('Выдать доступ');
      grant.setAttribute('aria-haspopup', 'dialog');
      grant.disabled = !connection;
      if (!connection) grant.title = 'Свяжите внутреннего бота с BotX';
      grant.addEventListener('click', () => openGrantDialog(handler));
      const chat = integrationButton('Открыть чат');
      chat.setAttribute('aria-haspopup', 'dialog');
      chat.addEventListener('click', () => openBotTestChat(handler, template));
      const removeBot = integrationButton('Удалить', 'remove-button');
      removeBot.addEventListener('click', () => deleteRecord(removeBot, `Удалить внутреннего бота «${handler.name}» и выданные на него права доступа?${brain ? ` Его агент «${brain.name}» будет удалён вместе с ним.` : ''}`, `/api/v1/admin/internal-bots/${handler.id}`));
      card.append(
        recordHeading('bots', handler, chat, grant, removeBot),
        recordBody([
          ['Бэкенд команд', template?.name || handler.template_id],
          ['Агент для текста', brain ? brain.name : 'Только команды'],
          ['LLM агента', brain ? (brain.llm_name || 'По умолчанию (настройки шлюза)') : '—'],
          ['Групповые чаты', handler.groups_enabled ? 'Включены' : 'Выключены'],
          ['Внешние системы', systems.map(item => item.name).join(', ') || 'Не настроены'],
        ], relationshipGraph({ name: handler.name, type: 'bot' }, {
          left: connection ? [{ name: connection.name, type: 'botx', edge: 'exchange' }] : [],
          right: systems,
          above: brain ? [{ name: brain.name, type: 'agent' }] : [],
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
      const details = recordDetails('Выданные доступы', entries);
      details.open = expanded.has(handler.id);
      const summary = details.firstElementChild;
      grantViews.set(handler.id, { details, summary, entries });
      card.append(details);
      list.append(card);
    }
    renderGrants();
  }

  const testDialog = document.getElementById('bot-test-chat');
  const testForm = document.getElementById('bot-test-form');
  const testText = testForm.elements.text;
  const testSend = testForm.querySelector('[type="submit"]');
  const testCommands = document.getElementById('bot-test-command');
  const testMessages = document.getElementById('bot-test-messages');
  const testStatus = document.getElementById('bot-test-status');
  let activeTestChat = null;

  function setTestReply(chat, message = null) {
    chat.reply = message;
    document.getElementById('bot-test-reply').hidden = !message;
    document.getElementById('bot-test-reply-text').textContent = message?.text || '';
  }

  function testChatIsOpen(chat) {
    return testDialog.open && activeTestChat === chat;
  }

  async function openBotTestChat(bot, template) {
    const chat = { url: null, name: bot.name, timer: null, messageIds: '' };
    activeTestChat = chat;
    testForm.reset();
    setTestReply(chat);
    testMessages.replaceChildren();
    testStatus.textContent = 'Открываем чат…';
    testSend.disabled = true;
    testCommands.replaceChildren(new Option('Выберите команду', ''));
    for (const command of template?.commands || []) {
      testCommands.add(new Option(command.description ? command.name + ' — ' + command.description : command.name, command.name));
    }
    testCommands.disabled = testCommands.options.length === 1;
    document.getElementById('bot-test-chat-heading').textContent = 'Тестовый чат · ' + bot.name;
    testDialog.showModal();
    try {
      const url = '/api/v1/admin/internal-bots/' + bot.id + '/test-chats';
      const { chat_id } = await api(url, { method: 'POST' });
      if (!testChatIsOpen(chat)) return;
      chat.url = url + '/' + chat_id;
      testSend.disabled = false;
      testText.focus();
      await pollTestChat(chat);
    } catch (error) {
      if (testChatIsOpen(chat)) testStatus.textContent = error.message;
    }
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
          entry.append(integrationText('strong', fromUser ? 'Вы' : chat.name), integrationText('p', message.text));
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
        testMessages.replaceChildren(...entries);
        if (nearBottom) testMessages.scrollTop = testMessages.scrollHeight;
      }
      const status = chat.sendError || (result.pending ? 'Бот обрабатывает сообщение…' : result.error || '');
      if (testStatus.textContent !== status) testStatus.textContent = status;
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
    testText.value = testCommands.value;
    testCommands.value = '';
    testText.focus();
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
    hint.hidden = !systems.size;
    hint.textContent = systems.size ? `Системы для команд: ${[...systems].join(', ')}.` : '';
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
  }

  function renderGrants() {
    const byBot = new Map();
    for (const grant of grants) {
      if (!byBot.has(grant.internal_bot_id)) byBot.set(grant.internal_bot_id, []);
      byBot.get(grant.internal_bot_id).push(grant);
    }
    for (const [id, view] of grantViews) {
      const botGrants = byBot.get(id) || [];
      view.summary.textContent = `Выданные доступы · ${botGrants.length}`;
      view.entries.replaceChildren(...botGrants.map(renderGrant));
      if (!botGrants.length) view.entries.append(integrationText('p', 'Доступы ещё не выданы.', 'muted'));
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
    const remove = integrationButton('Отозвать', 'remove-button');
    remove.setAttribute('aria-label', `Отозвать доступ для ${user}`);
    remove.addEventListener('click', () => {
      if (!window.confirm(`Отозвать доступ для «${user}»?`)) return;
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
    botx: 'BotX', bot: 'Внутренний бот', system: 'Внешняя система', agent: 'AI', a2a: 'Внешний агент A2A',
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
    const nodeHeight = 52;
    const spacing = 70;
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
      if (node.type === 'agent') {
        // The brain sits above the bot it thinks for: a pill with a brain glyph and the name.
        const brain = svgElement('text', {
          x: node.x + nodeWidth / 2, y: y + 17, 'text-anchor': 'middle', class: 'graph-brain',
        });
        brain.textContent = '🧠';
        text.classList.add('graph-node-label-brain');
        text.append(integrationText('strong', node.name));
        extras.push(brain);
      } else {
        text.append(integrationText('strong', node.name), integrationText('small', graphTypes[node.type]));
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

  function deliveryLog(url) {
    const entries = document.createElement('div');
    entries.className = 'data-list';
    const refresh = integrationButton('Обновить журнал');
    const more = integrationButton('Показать ещё');
    more.hidden = true;
    let cursor = null;
    let loading = false;
    async function load(beforeId = null) {
      if (loading) return;
      loading = refresh.disabled = more.disabled = true;
      try {
        const query = beforeId ? `?before_id=${beforeId}` : '';
        const result = await api(`${url}${query}`);
        if (!beforeId) entries.replaceChildren();
        if (!result.entries.length && !beforeId) {
          entries.append(makeEmpty('Отправок пока нет', 'Здесь появятся ответы бота, события поручений и уведомления.'));
        }
        for (const entry of result.entries) {
          const source = entry.kind === 'assignment_event'
            ? (eventKinds[entry.event_kind] || 'Ответ по поручению')
            : entry.kind === 'notification' ? 'Уведомление' : 'Ответ бота';
          const status = entry.status === 'completed' && ['message', 'summary'].includes(entry.kind)
            ? 'Доставка подтверждена' : (jobStatuses[entry.status] || entry.status);
          const context = [formatDate(entry.delivered_at || entry.created_at), entry.bot_name];
          if (entry.token_prefix) context.push(`API-ключ ${entry.token_prefix}…`);
          const row = integrationText('div', '', 'data-row data-main');
          row.append(
            integrationText('strong', `${source} · ${status}`),
            integrationText('small', context.join(' · ')),
          );
          if (entry.text) row.append(integrationText('p', entry.text, 'delivery-text'));
          if (entry.delivery_error) {
            const error = entry.delivery_error === 'timeout' ? 'Истекло время ожидания BotX' : 'BotX не подтвердил отправку';
            row.append(integrationText('small', error));
          }
          entries.append(row);
        }
        cursor = result.next_before_id;
        more.hidden = !cursor;
      } catch (error) {
        showNotice(error.message, true);
      } finally {
        loading = refresh.disabled = more.disabled = false;
      }
    }
    refresh.addEventListener('click', () => load());
    more.addEventListener('click', () => load(cursor));
    const actions = integrationText('div', '', 'form-actions');
    actions.append(refresh, more);
    const details = recordDetails('Журнал доставки', actions, entries);
    details.dataset.logKey = url;
    details.open = openLogs.has(url);
    details.addEventListener('toggle', () => {
      if (!details.isConnected) return;
      if (details.open) { openLogs.add(url); load(); }
      else openLogs.delete(url);
    });
    if (details.open) load();
    return details;
  }

  function renderIntegration(integration) {
    const card = document.createElement('article');
    card.className = 'template-card record-card';
    const tokenList = document.createElement('div');
    tokenList.className = 'data-list';
    const activeTokens = integration.tokens.filter(token => !token.revoked_at);
    for (const token of activeTokens) {
      const row = document.createElement('div');
      row.className = 'data-row';
      const info = document.createElement('div');
      info.className = 'data-main';
      const scope = token.bot_id
        ? `Только ${bots.find(bot => bot.bot_id === token.bot_id)?.name || token.bot_id}`
        : 'Для всех маршрутов системы';
      info.append(
        integrationText('strong', `${token.prefix}…`),
        integrationText('small', tokenPurposeLabels[token.purpose] || scope),
        integrationText('small', `Выдан ${formatDate(token.created_at)}`),
      );
      row.append(info);
      const revoke = integrationButton('Отозвать', 'remove-button');
      revoke.addEventListener('click', () => {
        if (!window.confirm(`Отозвать API-ключ ${token.prefix}…?`)) return;
        saveChanges(revoke, async () => {
          await api(`${integrationsUrl}/${integration.id}/tokens/${token.id}`, { method: 'DELETE' });
          await loadTopology();
        }, 'API-ключ отозван.');
      });
      row.append(revoke);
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
    const connections = integration.routes.map(route => ({ name: route.bot_name, type: 'botx', edge: 'send' }));
    const clients = internalBots.flatMap(bot => {
      const template = templates.find(item => item.id === bot.template_id);
      const agent = agents.find(item => item.id === bot.agent_id);
      const link = botSystemLink(bot, integration, template, agent);
      return link ? [{ name: bot.name, type: 'bot', ...link }] : [];
    });
    const { button: check, notice: checkResult } = connectionCheck(
      integration.name, `${integrationsUrl}/${integration.id}/check`, 'Проверяем TCP-подключение…',
      result => `TCP-порт ${result.port} доступен.`, Boolean(integration.outbound_url),
    );
    const removeSystem = integrationButton('Удалить', 'remove-button');
    removeSystem.addEventListener('click', () => deleteRecord(removeSystem, `Удалить внешнюю систему «${integration.name}»? Связи и API-ключи будут удалены.`, `${integrationsUrl}/${integration.id}`));
    card.append(
      recordHeading('integrations', integration, check, removeSystem),
      recordBody([
        ['Назначение', integrationText('span', integration.description, 'record-description')],
        ['Маршруты уведомлений BotX', String(connections.length)],
        ['Слаг', integration.slug || 'Не задан'],
        ['Тип запросов', protocolLabels[integration.protocol] || 'Прежнее подключение'],
        ['Адрес API', integration.outbound_url || 'Не указан'],
        ['Авторизация запросов бота', outboundAuthLabels[integration.outbound_auth_type]],
      ], relationshipGraph({ name: integration.name, type: 'system' }, {
        left: clients,
        right: connections,
        above: integration.protocol === 'a2a'
          ? integration.a2a_agents.map(target => ({ name: target.name, type: 'a2a' })) : [],
      })),
      checkResult,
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
    if (!targets.length) {
      list.append(integrationText('p', 'Добавьте исполнителей — адрес и Bearer-токен наследуются от этой системы.', 'muted'));
    }
    for (const target of targets) {
      const row = integrationText('div', '', 'data-row');
      const main = integrationText('div', '', 'data-main');
      const users = agents.filter(agent => agent.a2a_target_ids?.includes(target.id));
      main.append(
        integrationText('strong', target.name),
        integrationText('p', target.description, 'delivery-text'),
        integrationText('small', `Слаг: ${target.slug || '—'}`),
        integrationText('small', target.endpoint || integration.outbound_url),
        integrationText('small', users.length ? `Доступен агентам: ${users.map(agent => agent.name).join(', ')}` : 'Доступ пока не выдан'),
      );
      const edit = integrationButton('Изменить');
      edit.setAttribute('aria-haspopup', 'dialog');
      edit.addEventListener('click', () => openA2ATargetDialog(integration, target));
      const remove = integrationButton('Удалить', 'remove-button');
      remove.addEventListener('click', () => deleteRecord(remove, `Удалить внешнего агента «${target.name}»?`,
        `${integrationsUrl}/${integration.id}/a2a-agents/${target.id}`));
      row.append(main, edit, remove);
      list.append(row);
    }
    const add = integrationButton('Добавить агента A2A');
    add.setAttribute('aria-haspopup', 'dialog');
    add.addEventListener('click', () => openA2ATargetDialog(integration));
    list.append(add);
    const details = recordDetails(`Внешние агенты A2A · ${targets.length}`, list);
    details.id = `system-a2a-${integration.id}`;
    details.open = Boolean(document.getElementById(details.id)?.open);
    return details;
  }

  function renderIntegrations() {
    integrationsList.replaceChildren(...integrations.map(renderIntegration));
    if (!integrations.length) {
      integrationsList.append(makeEmpty('Нет внешних систем', 'Добавьте систему для уведомлений или запросов бота.'));
    }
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
  }

  async function saveChanges(button, action, message) {
    button.disabled = true;
    showNotice('');
    try {
      await action();
      showNotice(message);
    } catch (error) {
      showNotice(error.message, true);
    } finally {
      button.disabled = false;
    }
  }

  function deleteRecord(button, question, path) {
    if (!window.confirm(question)) return;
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
        connection.replaceChildren(new Option(available.length ? 'Выберите BotX' : 'Нет свободных подключений BotX', ''));
        connection.add(new Option('Без подключения', 'unlinked'));
        for (const bot of available) connection.add(new Option(bot.name, bot.bot_id));
        connection.value = record ? record.botx_id || 'unlinked' : '';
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
        protocol.options[0].disabled = !record || Boolean(record.protocol);
        protocol.value = record ? record.protocol || '' : 'rest';
        form.elements.outbound_auth_type.value = record?.outbound_auth_type || 'none';
        form.elements.a2a_source.value = record?.a2a_source || '';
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
      for (const item of integrations) system.add(new Option(item.name, item.id));
      helpContent.querySelector('[data-help-integration]').hidden = !integrations.length;

      function updateExample() {
        const data = { bot_id: select.value || 'BOTX_UUID', chat_id: 'CHAT_UUID', text: 'Проверка доставки' };
        const command = [
          'curl -sS -X POST "$GATEWAY_URL/api/v1/messages"',
          '  -H "X-API-Key: $INTEGRATION_API_KEY"',
          '  -H "Content-Type: application/json"',
          `  --data '${JSON.stringify(data)}'`,
        ].join(' \\' + '\n');
        const note = '# адресат — ровно один: chat_id, user_huid, email или run_id; доставка — в личный чат с ботом';
        example.textContent = note + '\n' + command;
      }

      function updateRoutes() {
        const routes = integrations.find(item => String(item.id) === system.value)?.routes || [];
        select.replaceChildren(...routes.map(route => new Option(route.bot_name, route.bot_id)));
        helpContent.querySelector('[data-help-route]').hidden = !routes.length;
        helpContent.querySelector('[data-help-no-routes]').hidden = Boolean(routes.length);
        updateExample();
      }

      system.addEventListener('change', updateRoutes);
      select.addEventListener('change', updateExample);
      updateRoutes();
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
    actions.append(edit, ...extraActions);
    heading.append(integrationText('h3', record.name), actions);
    return heading;
  }

  function bindFormDialog(dialog, save, reload) {
    const form = dialog.querySelector('form');
    const submit = form.querySelector('button[type="submit"]');
    const cancel = form.querySelector('[data-close-dialog]');
    const errorNotice = form.querySelector('.create-error');

    cancel.addEventListener('click', () => dialog.close());
    dialog.addEventListener('cancel', event => {
      if (submit.disabled) event.preventDefault();
    });
    dialog.addEventListener('close', () => {
      form.reset();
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
        }
        return;
      } finally {
        submit.disabled = cancel.disabled = false;
      }
      dialog.close();
      try {
        await reload();
        if (result.focusId && !document.querySelector('dialog[open]')) {
          document.getElementById(result.focusId)?.focus();
        }
        showNotice(result.message);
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
        method: record ? 'PUT' : 'POST', body: JSON.stringify(config.read(form, record)),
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
    pending: 'В очереди', processing: 'Обрабатывается', done: 'Обработано', failed: 'Ошибка', skipped: 'Пропущено',
  };
  const agentPassStatuses = {
    processing: 'Идёт', decision_saved: 'Решение сохранено', error: 'Ошибка',
  };
  const agentActionKinds = { send_message: 'Ответ в BotX', submit_task: 'Поручение A2A', poll_task: 'Опрос результата A2A' };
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
      const targets = integrations.flatMap(item => item.a2a_agents.filter(target => agent.a2a_target_ids?.includes(target.id)));
      const legacy = agent.a2a_target_ids === null && system;
      const card = document.createElement('article');
      card.className = 'template-card record-card';
      const remove = integrationButton('Удалить', 'remove-button');
      remove.addEventListener('click', () => deleteRecord(remove,
        `Удалить агента «${agent.name}»? Промпт, диалоги, задачи и журнал агента будут удалены.`,
        `${agentsUrl}/${agent.id}`));
      const llm = integrationText('span', agent.llm_configured ? agent.llm_name : 'Не настроена',
        `status-tag${agent.llm_configured ? '' : ' disabled'}`);
      if (!agent.llm_configured) llm.title = 'Выберите сохранённое LLM-подключение в настройках агента';
      card.append(
        recordHeading('ai', agent, remove),
        recordBody([
          ['Бот', internal?.name || 'Не привязан'],
          ['LLM', llm],
          ['Модель', agent.llm_model || 'По умолчанию (настройки шлюза)'],
          ['Внешние агенты A2A', legacy ? `${system.name} (прежнее подключение)`
            : targets.map(target => target.name).join(', ') || 'Не выбраны'],
          ['Ревизия промпта', String(agent.prompt_revision)],
          ['Изменён', `${formatDate(agent.updated_at)} · ${agent.updated_by || '—'}`],
        ], internal ? relationshipGraph({ name: internal.name, type: 'bot' }, {
          above: [{ name: agent.name, type: 'agent' }],
        }) : null),
        agentJournal(agent),
      );
      agentsList.append(card);
    }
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
      const { button: check, notice: checkResult } = connectionCheck(
        llm.name, `${llmsUrl}/${llm.id}/check`, 'Отправляем тестовый запрос модели…', result => {
          if (result.status === 'unavailable') throw new Error(result.error || 'Модель недоступна');
          const latency = `${result.latency_ms} мс`;
          return result.status === 'degraded'
            ? `Маршрут, модель и ключ действительны (превышен лимит запросов): ${result.warning} · ${latency}`
            : `Модель отвечает: ${result.model} · ${latency}`;
        },
      );
      const remove = integrationButton('Удалить', 'remove-button');
      remove.addEventListener('click', () => deleteRecord(remove,
        `Удалить LLM-подключение «${llm.name}»?${llm.agents.length ? ` Агенты (${llm.agents.map(agent => agent.name).join(', ')}) перейдут на настройки шлюза.` : ''}`,
        `${llmsUrl}/${llm.id}`));
      const key = integrationText('span', llm.has_key ? 'Сохранён' : 'Не задан', `status-tag${llm.has_key ? '' : ' disabled'}`);
      card.append(
        recordHeading('llm', llm, check, remove),
        recordBody([
          ['Тип', llm.connector_name || llm.connector],
          ['Адрес API', integrationText('span', llm.base_url, 'mono')],
          ['Модель', llm.model],
          ['Ключ API', key],
          ['Используют агентов', String(llm.agents.length)],
        ]),
        checkResult,
      );
      llmsList.append(card);
    }
  }

  function agentJournal(agent) {
    const entries = document.createElement('div');
    entries.className = 'data-list';
    const summary = integrationText('p', '', 'agent-summary');
    const refresh = integrationButton('Обновить журнал');
    const more = integrationButton('Показать ещё');
    more.hidden = true;
    let cursor = null;
    let loading = false;
    async function load(beforeId = null) {
      if (loading) return;
      loading = refresh.disabled = more.disabled = true;
      try {
        const [detail, result] = await Promise.all([
          beforeId ? Promise.resolve(null) : api(`${agentsUrl}/${agent.id}`),
          api(`${agentsUrl}/${agent.id}/journal${beforeId ? `?before_id=${beforeId}` : ''}`),
        ]);
        if (detail) {
          summary.textContent = `Диалогов: ${detail.conversations} · открытых задач: ${detail.open_tasks}`
            + ` · событий в очереди: ${detail.pending_events}`;
        }
        if (!beforeId) entries.replaceChildren();
        if (!result.entries.length && !beforeId) {
          entries.append(makeEmpty('Событий пока нет', 'Здесь появятся сообщения, таймеры и результаты поручений.'));
        }
        for (const entry of result.entries) entries.append(renderJournalEntry(agent, entry, load));
        cursor = result.next_before_id;
        more.hidden = !cursor;
      } catch (error) {
        showNotice(error.message, true);
      } finally {
        loading = refresh.disabled = more.disabled = false;
      }
    }
    refresh.addEventListener('click', () => load());
    more.addEventListener('click', () => load(cursor));
    const actions = integrationText('div', 'form-actions');
    actions.append(refresh, more);
    const details = recordDetails('Состояние и журнал агента', summary, actions, entries);
    details.dataset.logKey = `agent:${agent.id}`;
    details.open = openLogs.has(details.dataset.logKey);
    details.addEventListener('toggle', () => {
      if (!details.isConnected) return;
      if (details.open) { openLogs.add(details.dataset.logKey); load(); }
      else openLogs.delete(details.dataset.logKey);
    });
    if (details.open) load();
    return details;
  }

  async function retryJournalItem(button, path, message, reload) {
    button.disabled = true;
    try {
      await api(path, { method: 'POST' });
      showNotice(message);
      await reload();
    } catch (error) {
      showNotice(error.message, true);
    } finally {
      button.disabled = false;
    }
  }

  function renderJournalEntry(agent, entry, reload) {
    const row = integrationText('div', '', 'data-row');
    const main = integrationText('div', '', 'data-main');
    const event = entry.event;
    const context = [agentEventStatuses[event.status] || event.status, formatDate(event.not_before || event.created_at)];
    if (event.chat_id) context.push(`чат ${event.chat_id.slice(0, 8)}…`);
    if (event.attempts > 1) context.push(`попыток: ${event.attempts}`);
    main.append(integrationText('strong', `${agentWakeKinds[event.kind] || event.kind} · ${context.join(' · ')}`));
    if (event.text) {
      main.append(integrationText('p', event.sender_name ? `${event.sender_name}: ${event.text}` : event.text, 'delivery-text'));
    }
    if (event.kind === 'result') {
      const outcome = event.result_status === 'failed' && event.error_detail
        ? `ошибка: ${event.error_detail.code || ''} ${event.error_detail.message || ''}`.trim()
        : event.result_status;
      main.append(integrationText('small', `Поручение ${event.task_id} · ${outcome}`));
    }
    if (entry.task?.a2a_target) main.append(integrationText('small', `Исполнитель A2A: ${entry.task.a2a_target.name}`));
    if (entry.pass) {
      const pass = entry.pass;
      main.append(integrationText('small', `Проход · ${agentPassStatuses[pass.status] || pass.status} · ревизия ${pass.prompt_revision}`
        + ` · ${pass.model || 'модель не указана'} · попыток: ${pass.attempts}`));
      if (pass.error) main.append(integrationText('p', pass.error, 'delivery-text journal-error'));
    }
    for (const action of entry.actions) {
      const line = integrationText('div', '', 'data-row journal-action');
      const info = integrationText('div', '', 'data-main');
      info.append(integrationText('strong',
        `${agentActionKinds[action.kind] || action.kind} · ${agentActionStatuses[action.status] || action.status}`));
      if (action.text) info.append(integrationText('p', action.text, 'delivery-text'));
      if (action.last_error) info.append(integrationText('small', action.last_error));
      line.append(info);
      if (['failed', 'uncertain'].includes(action.status)) {
        const retry = integrationButton('Повторить');
        if (action.status === 'uncertain') retry.title = 'Сначала убедитесь, что сообщение не дошло: повтор может его дублировать';
        retry.addEventListener('click', () => retryJournalItem(retry,
          `${agentsUrl}/${agent.id}/actions/${action.id}/retry`, 'Действие возвращено в очередь доставки.', reload));
        line.append(retry);
      }
      main.append(line);
    }
    if (event.error && !entry.pass) main.append(integrationText('p', event.error, 'delivery-text journal-error'));
    row.append(main);
    if (['failed', 'skipped'].includes(event.status)) {
      const retry = integrationButton('Обработать заново');
      retry.addEventListener('click', () => retryJournalItem(retry,
        `${agentsUrl}/${agent.id}/events/${event.id}/retry`, 'Событие возвращено в очередь.', reload));
      row.append(retry);
    }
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
        const label = integrationText('label', '', 'check-label a2a-target-choice');
        const checkbox = document.createElement('input');
        checkbox.type = 'checkbox';
        checkbox.name = 'a2a_target_ids';
        checkbox.value = target.id;
        checkbox.checked = record?.a2a_target_ids?.includes(target.id) || false;
        const description = document.createElement('span');
        description.append(integrationText('strong', target.name), integrationText('small', target.description));
        label.append(checkbox, description);
        group.append(label);
      }
      targets.append(group);
    }
    if (!targets.childElementCount) {
      targets.append(integrationText('p', 'Добавьте исполнителей в разделе «Внешние системы».', 'field-help'));
    }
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
  }

  function showPromptConflict(detail) {
    document.getElementById('agent-conflict-info').textContent = `Актуальная ревизия: ${detail.current_revision}.`;
    document.getElementById('agent-current-prompt').textContent = detail.current_prompt || '';
    agentConflict.hidden = false;
    // The editor has now seen the current version; a repeated save overwrites it.
    agentExpectedRevision = detail.current_revision;
    agentRevisionInfo.textContent = `Ревизия промпта: ${detail.current_revision} · ваш текст основан на ревизии ${agentLoadedRevision}`;
    agentConflict.scrollIntoView({ block: 'nearest' });
  }

  async function openAgentDialog(record = null, editId) {
    agentRecord = record;
    agentFocusId = editId;
    agentLoadedPrompt = '';
    agentLoadedRevision = record?.prompt_revision ?? null;
    agentExpectedRevision = agentLoadedRevision;
    agentConflict.hidden = true;
    agentForm.reset();
    agentFormError.hidden = true;
    agentForm.elements.name.value = record?.name || '';
    agentPrompt.value = '';
    agentRevisionInfo.textContent = record
      ? 'Загружаем промпт…'
      : 'Промпт обязателен. Первая ревизия будет создана при сохранении.';
    fillAgentSelects(record);
    document.getElementById('agent-dialog-heading').textContent = record ? 'Редактирование · ' + record.name : 'Новый агент';
    const description = dialogs.ai.querySelector('.panel-heading p');
    if (description) description.hidden = Boolean(record);
    agentForm.querySelector('button[type="submit"]').textContent = record ? 'Сохранить' : 'Создать агента';
    dialogs.ai.showModal();
    agentForm.elements.name.focus();
    if (!record) return;
    agentPrompt.disabled = true;
    try {
      const detail = await api(`${agentsUrl}/${record.id}`);
      if (agentRecord !== record || !dialogs.ai.open) return;
      agentLoadedPrompt = detail.prompt;
      agentLoadedRevision = agentExpectedRevision = detail.prompt_revision;
      agentPrompt.value = detail.prompt;
      agentRevisionInfo.textContent = `Ревизия промпта: ${detail.prompt_revision} · изменён ${formatDate(detail.updated_at)}`
        + ` · ${detail.updated_by || '—'}`;
    } catch (error) {
      if (dialogs.ai.open) showAgentFormError(error.message);
    } finally {
      agentPrompt.disabled = false;
    }
  }

  document.getElementById('agent-take-current').addEventListener('click', () => {
    if (!window.confirm('Заменить текст в редакторе актуальной версией промпта?')) return;
    agentPrompt.value = document.getElementById('agent-current-prompt').textContent;
    agentConflict.hidden = true;
    agentPrompt.focus();
  });

  bindFormDialog(dialogs.ai, async form => {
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
      if (record) data.expected_revision = agentExpectedRevision;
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
    return cleanSlugInput(value).replace(/-+$/, '');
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
    document.getElementById('a2a-target-heading').textContent = target ? 'Редактирование агента A2A' : 'Новый внешний агент A2A';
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
    document.getElementById('integration-outbound-token-label').textContent = auth.value === 'basic'
      ? 'Логин:пароль' : 'Токен';
    form.elements.outbound_token.required = needsToken && !canKeepToken;
    form.elements.outbound_token.disabled = !needsToken;
    document.getElementById('integration-outbound-token-field').hidden = !needsToken;
    document.getElementById('integration-outbound-token-help').hidden = !canKeepToken;
  }

  const internalForm = document.getElementById('internal-bot-form');
  internalForm.elements.template_id.addEventListener('change', event => renderTemplateSystems(event.target));
  const integrationForm = document.getElementById('integration-form');
  integrationForm.elements.slug.addEventListener('input', event => {
    event.target.value = cleanSlugInput(event.target.value);
  });
  for (const field of ['protocol', 'outbound_auth_type']) {
    integrationForm.elements[field].addEventListener('change', () => updateIntegrationConnectionFields(integrationForm));
  }
  for (const section of ['botx', 'bots', 'integrations']) recordEditors[section] = bindRecordDialog(section);
  recordEditors.ai = openAgentDialog;
  recordEditors.llm = openLLMDialog;
  createButton.addEventListener('click', () => recordEditors[activeSection]());
  document.getElementById('create-llm-button').addEventListener('click', () => openLLMDialog());
  document.querySelectorAll('[data-help-section]').forEach(button => {
    button.addEventListener('click', () => showSectionHelp(button.dataset.helpSection));
  });

  window.addEventListener('hashchange', () => setActiveSection(location.hash.slice(1)));
  document.querySelectorAll('.side-link').forEach(button => {
    button.addEventListener('click', () => { location.hash = button.dataset.section; });
  });
  const integrationRoutes = document.getElementById('integration-routes');
  const addRouteButton = document.getElementById('add-integration-route');

  function updateAddRouteButton() {
    addRouteButton.disabled = integrationRoutes.childElementCount >= Math.min(bots.length, 100);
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
    row.append(label, remove);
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

  function readIntegrationSettings(form, record) {
    const routes = [];
    const botIds = new Set();
    for (const row of integrationRoutes.children) {
      const botId = row.querySelector('select').value;
      if (botIds.has(botId)) throw new Error('Каждый BotX можно выбрать только один раз.');
      botIds.add(botId);
      routes.push({ bot_id: botId });
    }
    const fields = new FormData(form);
    const token = fields.get('outbound_token');
    const protocol = fields.get('protocol') || null;
    // Agents inherit the A2A connection: leaving A2A deletes them, with a confirmation.
    const removesAgents = record?.protocol === 'a2a' && protocol !== 'a2a' && record.a2a_agents?.length > 0;
    if (removesAgents && !window.confirm(
      `Смена типа запросов удалит внешних агентов A2A: ${record.a2a_agents.map(item => item.name).join(', ')}. Продолжить?`
    )) {
      throw new Error('Сохранение отменено: оставьте тип A2A или подтвердите удаление агентов.');
    }
    return {
      name: (fields.get('name') || '').trim(),
      description: fields.get('description'),
      slug: fields.get('slug') || null,
      protocol,
      outbound_url: (fields.get('outbound_url') || '').trim() || null,
      outbound_auth_type: fields.get('outbound_auth_type'),
      verify_tls: form.elements.verify_tls.checked,
      a2a_source: fields.get('a2a_source').trim() || null,
      ...(token ? { outbound_token: token } : {}),
      ...(removesAgents ? { delete_a2a_agents: true } : {}),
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
  }

  function openTokenDialog(system) {
    if (confirmTokenButton.disabled) return;
    tokenTarget = system;
    document.getElementById('token-system-name').textContent = system.name;
    tokenPurpose.value = 'notification';
    tokenPurpose.disabled = false;
    tokenBot.replaceChildren(new Option('Все маршруты системы', ''));
    for (const route of system.routes) tokenBot.add(new Option(route.bot_name, route.bot_id));
    tokenBot.value = '';
    updateTokenScope();
    issuedToken.value = '';
    tokenResult.hidden = copyTokenButton.hidden = true;
    confirmTokenButton.hidden = false;
    closeTokenButton.textContent = 'Отмена';
    showTokenMessage('');
    tokenDialog.showModal();
  }
  tokenPurpose.addEventListener('change', updateTokenScope);

  closeTokenButton.addEventListener('click', () => tokenDialog.close());
  tokenDialog.addEventListener('cancel', event => {
    if (confirmTokenButton.disabled) event.preventDefault();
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
    confirmTokenButton.disabled = closeTokenButton.disabled = true;
    showTokenMessage('');
    try {
      const purpose = tokenPurpose.value;
      const scope = purpose === 'notification'
        ? { purpose, bot_id: tokenBot.value || null }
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
        closeTokenButton.textContent = 'Готово';
        issuedToken.focus();
        issuedToken.select();
      }
    } catch (error) {
      if (tokenDialog.open) showTokenMessage(error.message, true);
      return;
    } finally {
      confirmTokenButton.disabled = closeTokenButton.disabled = false;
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
      if (tokenDialog.open) showTokenMessage('API-ключ скопирован.');
    } catch (_) {
      if (!tokenDialog.open) return;
      issuedToken.focus();
      issuedToken.select();
      showTokenMessage('Скопируйте выделенный API-ключ вручную.');
    }
  });

  const botxKeyDialog = document.getElementById('botx-key-dialog');
  let keyBotId;
  function openBotxKeyDialog(bot) {
    keyBotId = bot.bot_id;
    document.getElementById('botx-key-heading').textContent = `Установить ключ · ${bot.name}`;
    botxKeyDialog.showModal();
  }
  bindFormDialog(botxKeyDialog, async form => {
    const botId = keyBotId;
    const secretKey = new FormData(form).get('secret_key');
    await api(`/api/v1/admin/botx/${botId}/secret-key`, {
      method: 'PATCH',
      body: JSON.stringify({ secret_key: secretKey }),
    });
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
      message: `Сообщение для ${fields.get('email')} поставлено в очередь (задача ${result.job_id}).`,
      focusId: `notify-botx-${notifyBot.bot_id}`,
    };
  }, loadTopology);


  const grantDialog = document.getElementById('grant-dialog');
  let grantBotId;
  function openGrantDialog(handler) {
    grantBotId = handler.id;
    document.getElementById('grant-dialog-heading').textContent = `Выдать доступ · ${handler.name}`;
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
