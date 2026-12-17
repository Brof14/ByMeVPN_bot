(() => {
  "use strict";
  const tg = window.Telegram && window.Telegram.WebApp;
  const root = document.getElementById("app");
  const API = "/api/v1";
  const cacheKey = "bymevpn-miniapp-session-v1";
  const pendingKey = "bymevpn-miniapp-pending-v1";
  const BOT = "https://t.me/ByMeVPNbot";
  const SUPPORT = "https://t.me/ByMeVPNSupportBot";
  const ASSETS = "/app/assets";

  const state = {
    access: "", refresh: "", user: null, subscription: null,
    devices: [], devicesLoaded: false, deviceLimit: 0,
    payments: [], historyLoaded: false,
    giveaway: null, renewal: null, paymentMethodData: null,
    planCatalog: null, selectedPlan: null, devicesTier: 2,
    giftCatalog: null, giftPeriod: "6m", giftOrder: null, giftCode: "",
    paymentOrder: null, paymentRequestId: null, paymentProvider: "yookassa",
    purchaseCompleted: false, paymentBusy: false,
    screen: "home", previous: "home",
    connection: null, connectionLoaded: false,
    selectedPlatform: "android", selectedClient: "happ", selectedDevice: null,
    busy: false, emailPending: false, emailCandidate: "",
    emailLoginPending: false, emailLoginCandidate: "",
    cardLinkRequestId: "", cardCheckInvoice: "",
  };

  const esc = value => String(value == null ? "" : value)
    .replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const money = (value, currency) => new Intl.NumberFormat("ru-RU").format(Number(value) || 0)
    + " " + (currency === "RUB" ? "₽" : esc(currency || ""));
  const date = value => {
    const n = Number(value) || 0;
    if (!n) return "—";
    return new Intl.DateTimeFormat("ru-RU", { day: "numeric", month: "long", year: "numeric" })
      .format(new Date(n * 1000));
  };
  const shortDate = value => {
    const n = Number(value) || 0;
    if (!n) return "—";
    return new Intl.DateTimeFormat("ru-RU", { day: "numeric", month: "long" }).format(new Date(n * 1000));
  };
  const daysLeft = sub => {
    if (Number.isFinite(Number(sub && sub.seconds_remaining))) {
      return Math.max(0, Math.ceil(Number(sub.seconds_remaining) / 86400));
    }
    if (sub && sub.expires_at_unix) {
      return Math.max(0, Math.ceil((Number(sub.expires_at_unix) - Date.now() / 1000) / 86400));
    }
    return null;
  };
  const active = sub => !!sub && ["active", "trial", "grace"].includes(sub.status);
  const plural = (value, one, few, many) => {
    const n = Math.abs(Number(value) || 0) % 100, unit = n % 10;
    if (n > 10 && n < 20) return many;
    if (unit > 1 && unit < 5) return few;
    if (unit === 1) return one;
    return many;
  };

  const ICONS = {
    apple: '<svg viewBox="0 0 24 24"><path d="M16.4 12.6c0-2.3 1.9-3.4 2-3.5-1.1-1.6-2.8-1.8-3.4-1.8-1.4-.1-2.8.9-3.5.9s-1.8-.8-3-.8c-1.5 0-2.9.9-3.7 2.3-1.6 2.7-.4 6.8 1.1 9 .8 1.1 1.7 2.3 2.9 2.2 1.2 0 1.6-.7 3-.7s1.8.7 3 .7 2-1.1 2.8-2.2c.9-1.2 1.2-2.4 1.2-2.5 0 0-2.4-.9-2.4-3.6zM14.2 5.4c.6-.8 1.1-1.9 1-3-.9 0-2.1.6-2.7 1.4-.6.7-1.1 1.8-1 2.9 1 .1 2.1-.5 2.7-1.3z"/></svg>',
    android: '<svg viewBox="0 0 24 24"><path d="M17.6 9.5H6.4a.5.5 0 0 0-.5.5v7.6c0 .6.4 1 1 1h.6v2.2c0 .6.4 1 1 1s1-.4 1-1v-2.2h5v2.2c0 .6.4 1 1 1s1-.4 1-1v-2.2h.6c.6 0 1-.4 1-1V10c0-.3-.2-.5-.5-.5zM6.4 11h2.4v2.2H6.4V11zm9.2 0H18v2.2h-2.4V11zM8 6.8l-.9-1.5.4-.2.9 1.5-.4.2zm8 0-.4-.2.9-1.5.4.2-.9 1.5zM7 5.5C7.8 4.6 9 4 10.5 4s2.7.6 3.5 1.5H7zm2.5-2.6c.3 0 .5.2.5.5s-.2.5-.5.5-.5-.2-.5-.5.2-.5.5-.5z"/></svg>',
    windows: '<svg viewBox="0 0 24 24"><path d="M3 5.5l7.5-1v7H3v-6zm0 13l7.5 1v-7H3v6zM11.5 4.3L21 3v8.5h-9.5V4.3zM21 21l-9.5-1.3v-7.2H21V21z"/></svg>',
    tv: '<svg viewBox="0 0 24 24"><path d="M21 4H3c-1.1 0-2 .9-2 2v10c0 1.1.9 2 2 2h18c1.1 0 2-.9 2-2V6c0-1.1-.9-2-2-2zm-1 11H4V6h16v9zM8.5 20h7v1.5h-7V20z"/></svg>',
    laptop: '<svg viewBox="0 0 148 92"><rect x="8" y="4" width="132" height="70" rx="6" fill="#0f3f7d" stroke="#46e4ff" stroke-width="2"/><rect x="16" y="12" width="116" height="54" rx="3" fill="#0a2a52"/><path d="M2 80h144l-8 8H10z" fill="#134d73"/></svg>',
    link: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M10 13a5 5 0 0 0 7 0l3-3a5 5 0 0 0-7-7l-1 1"/><path d="M14 11a5 5 0 0 0-7 0l-3 3a5 5 0 0 0 7 7l1-1"/></svg>',
  };

  const PLATFORMS = [
    { id: "ios", name: "Apple", sub: "iPhone, iPad, Mac", icon: "apple" },
    { id: "android", name: "Android", sub: "Телефоны, планшеты", icon: "android" },
    { id: "windows", name: "Windows", sub: "ПК, ноутбуки", icon: "windows" },
    { id: "tv", name: "TB", sub: "Apple TV, Android TV", icon: "tv" },
  ];

  const CLIENTS = {
    happ: { name: "HAPP", logo: ASSETS + "/happ.png", download: {
      android: "https://github.com/Happ-proxy/happ-android/releases/latest",
      ios: "https://apps.apple.com/us/app/happ-proxy-utility/id6504287215",
      windows: "https://github.com/Happ-proxy/happ-desktop/releases/latest/download/setup-Happ.x64.exe",
      tv: "https://github.com/Happ-proxy/happ-android/releases/latest",
    } },
    incy: { name: "INCY", logo: ASSETS + "/incy.png", download: {
      android: "https://play.google.com/store/apps/details?id=llc.itdev.incy",
      ios: "https://apps.apple.com/us/app/incy/id6756943388",
      windows: "https://play.google.com/store/apps/details?id=llc.itdev.incy",
      tv: "https://play.google.com/store/apps/details?id=llc.itdev.incy",
    } },
  };

  const PLAN_LABELS = { "1m": "1 месяц", "3m": "3 месяца", "6m": "6 месяцев", "12m": "12 месяцев" };
  const PLAN_MONTHS = { "1m": 1, "3m": 3, "6m": 6, "12m": 12 };
  const planOrder = plans => (plans || []).slice().sort((a, b) => {
    const ma = PLAN_MONTHS[String(a.code || "").split("_")[0]] || 0;
    const mb = PLAN_MONTHS[String(b.code || "").split("_")[0]] || 0;
    return mb - ma;
  });
  const planPeriod = plan => String(plan.code || "").split("_")[0];
  const planBonus = plan => {
    const months = PLAN_MONTHS[planPeriod(plan)] || 0;
    const included = Math.round((Number(plan.days) || 0) / 30);
    return Math.max(0, included - months);
  };
  const planMonthly = plan => {
    const included = Math.round((Number(plan.days) || 0) / 30) || 1;
    return Math.round((Number(plan.price_rub) || 0) / included);
  };

  // ------------------------------------------------------------ networking

  function readSession() {
    try {
      const saved = JSON.parse(sessionStorage.getItem(cacheKey) || "{}");
      state.access = saved.access || "";
      state.refresh = saved.refresh || "";
    } catch (_) {}
  }
  function saveSession() {
    try {
      sessionStorage.setItem(cacheKey, JSON.stringify({ access: state.access, refresh: state.refresh }));
    } catch (_) {}
  }
  function savePending(payload) {
    try {
      sessionStorage.setItem(pendingKey, JSON.stringify(payload || {}));
    } catch (_) {}
  }
  function readPending() {
    try {
      return JSON.parse(sessionStorage.getItem(pendingKey) || "{}");
    } catch (_) {
      return {};
    }
  }
  function clearPending() {
    try { sessionStorage.removeItem(pendingKey); } catch (_) {}
  }
  async function rawApi(path, options) {
    const opts = options || {};
    const headers = { Accept: "application/json", "Content-Type": "application/json", ...(opts.headers || {}) };
    if (state.access) headers.Authorization = "Bearer " + state.access;
    const response = await fetch(API + path, { ...opts, headers, cache: "no-store" });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = new Error((body && body.detail) || "Не удалось выполнить запрос");
      error.status = response.status;
      throw error;
    }
    return body;
  }
  async function api(path, options, retried) {
    try {
      return await rawApi(path, options);
    } catch (error) {
      if (error.status === 401 && !retried && state.refresh && path !== "/auth/refresh") {
        const refreshed = await fetch(API + "/auth/refresh", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ refresh: state.refresh }),
          cache: "no-store",
        });
        const data = await refreshed.json().catch(() => ({}));
        if (refreshed.ok && data.access && data.refresh) {
          state.access = data.access;
          state.refresh = data.refresh;
          saveSession();
          return api(path, options, true);
        }
        state.access = "";
        state.refresh = "";
        saveSession();
      }
      throw error;
    }
  }

  async function authenticate() {
    if (state.access && state.refresh) {
      try { await api("/me"); return true; } catch (_) {}
    }
    const initData = tg && tg.initData;
    if (!initData) return false;
    const result = await rawApi("/auth/telegram/webapp", {
      method: "POST",
      body: JSON.stringify({ init_data: initData }),
    });
    state.access = result.access_token || "";
    state.refresh = result.refresh_token || "";
    state.user = result.user || {};
    const tgUser = tg && tg.initDataUnsafe && tg.initDataUnsafe.user;
    if (tgUser && !state.user.name) {
      state.user.name = [tgUser.first_name, tgUser.last_name].filter(Boolean).join(" ");
    }
    saveSession();
    return true;
  }

  async function loadBootstrap() {
    const data = await api("/miniapp/bootstrap");
    state.user = data.user || state.user || {};
    state.subscription = data.subscription || {};
    state.devices = [];
    state.devicesLoaded = false;
    state.deviceLimit = data.device_limit || Number(state.subscription.max_devices) || 0;
    state.payments = [];
    state.historyLoaded = false;
    state.giveaway = null;
    state.renewal = null;

    api("/devices").then(data => {
      state.devices = (data.devices || data.items || []).map(d => ({
        id: d.id,
        name: d.name || d.device_model || d.model || "Устройство",
        platform: d.platform || d.os || "Неизвестная система",
        last_seen: d.last_seen || d.last_active || "",
        is_current: !!d.is_current,
      }));
      state.deviceLimit = data.device_limit || state.deviceLimit;
      state.devicesLoaded = true;
      render();
    }).catch(() => {});

    api("/miniapp/giveaway").then(data => {
      state.giveaway = data && data.active ? data.campaign : null;
      render();
    }).catch(() => {});

    api("/mobile/v2/renewal").then(data => {
      state.renewal = data;
      if (state.screen === "subscription") render();
    }).catch(() => {});
  }

  async function loadDevices() {
    const data = await api("/devices");
    state.devices = (data.devices || data.items || []).map(d => ({
      id: d.id,
      name: d.name || d.device_model || d.model || "Устройство",
      platform: d.platform || d.os || "Неизвестная система",
      last_seen: d.last_seen || d.last_active || "",
      is_current: !!d.is_current,
    }));
    state.deviceLimit = data.device_limit || state.deviceLimit;
    state.devicesLoaded = true;
    render();
  }

  async function loadHistory() {
    const data = await api("/miniapp/history?limit=50");
    state.payments = data.items || [];
    state.historyLoaded = true;
    render();
  }

  async function loadConnection() {
    state.connection = null;
    state.connectionLoaded = false;
    render();
    try {
      state.connection = await api("/miniapp/connection");
      state.connectionLoaded = true;
    } catch (error) {
      toast(error.message || "Не удалось подготовить подключение", "error");
      state.connectionLoaded = true;
    }
    render();
  }

  // ---------------------------------------------------------------- chrome

  function toast(message, type) {
    let el = document.getElementById("tm-toast");
    if (!el) {
      el = document.createElement("div");
      el.id = "tm-toast";
      el.className = "tm-toast";
      el.setAttribute("role", "status");
      document.body.appendChild(el);
    }
    el.textContent = message;
    el.dataset.type = type || "success";
    el.classList.add("visible");
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => el.classList.remove("visible"), 2600);
  }

  function openSheet(html, options) {
    const opts = options || {};
    closeSheet();
    const wrap = document.createElement("div");
    wrap.id = "tm-sheet-overlay";
    wrap.className = "tm-overlay";
    wrap.innerHTML = '<div class="tm-sheet" role="dialog" aria-modal="true">' + html + "</div>";
    if (opts.dismissible !== false) {
      wrap.addEventListener("click", event => { if (event.target === wrap) closeSheet(); });
    }
    document.body.appendChild(wrap);
    const focusable = wrap.querySelector("[data-sheet-close]");
    if (focusable) focusable.focus();
    return wrap;
  }

  function closeSheet() {
    const existing = document.getElementById("tm-sheet-overlay");
    if (existing) existing.remove();
  }

  function confirmSheet(options) {
    return new Promise(resolve => {
      const wrap = openSheet(
        '<div class="tm-sheet-title">' + esc(options.title || "Подтверждение") + "</div>" +
        (options.body || "") +
        '<div class="tm-sheet-actions">' +
        '<button class="tm-button tm-button-white" data-sheet-choice="yes">' + esc(options.confirm || "Подтвердить") + "</button>" +
        '<button class="tm-button tm-button-glass" data-sheet-choice="no">' + esc(options.cancel || "Отмена") + "</button>" +
        "</div>",
        { dismissible: options.dismissible !== false }
      );
      wrap.addEventListener("click", event => {
        const choice = event.target.closest("[data-sheet-choice]");
        if (!choice) return;
        closeSheet();
        resolve(choice.dataset.sheetChoice === "yes");
      });
    });
  }

  function shell(content) {
    return '<main class="tm-main">' + content + '</main><footer class="tm-footer">@ByMeVPNbot</footer>';
  }

  function page(title, body) {
    return shell(
      '<section class="tm-page">' +
      '<div class="tm-page-head"><h1>' + esc(title) + "</h1></div>" + body +
      "</section>"
    );
  }

  function row(icon, title, description, action, extra) {
    return '<button class="tm-row" data-action="' + action + '"' + (extra || "") + ">" +
      '<span class="tm-row-icon">' + icon + "</span>" +
      '<span class="tm-row-copy"><strong>' + esc(title) + "</strong>" +
      (description ? "<small>" + description + "</small>" : "") + "</span>" +
      '<span class="tm-arrow">›</span></button>';
  }

  function linkField(url, label) {
    return '<button class="tm-link-field" data-action="copy-sub">' +
      "<span>" + esc(url || label || "Скопировать ссылку подписки") + "</span>" +
      '<span class="tm-copy-glyph">▢</span></button>';
  }

  // ---------------------------------------------------------------- plans

  function planCard(plan, options) {
    const opts = options || {};
    const code = planPeriod(plan);
    const bonus = planBonus(plan);
    const selected = state.selectedPlan && state.selectedPlan.code === plan.code;
    const badge = bonus > 0
      ? '<span class="tm-plan-badge">+' + bonus + " " + plural(bonus, "мес", "мес", "мес") + "</span>"
      : "";
    const radio = opts.radio
      ? '<span class="tm-plan-radio' + (selected ? " checked" : "") + '"></span>'
      : "";
    return '<button class="tm-plan-card' + (selected ? " selected" : "") + '" data-action="' +
      (opts.action || "plan-select") + '" data-code="' + esc(plan.code) + '">' +
      badge +
      '<span class="tm-plan-period">' + esc(PLAN_LABELS[code] || plan.name || "") + "</span>" +
      '<span class="tm-plan-price">' +
      '<span class="tm-plan-total">' + money(plan.price_rub, "RUB") + "</span>" +
      '<span class="tm-plan-month">' + planMonthly(plan) + " ₽<br>в месяц</span>" +
      "</span>" + radio + "</button>";
  }

  function plansScreen() {
    const catalog = state.planCatalog;
    const sub = state.subscription || {};
    const tier = Number(state.devicesTier || sub.max_devices || state.deviceLimit || 2);
    const headline = '<h1 class="tm-plan-headline"><em>VPN,</em> который<br>не придётся<br>менять.</h1>';
    const lead = '<p class="tm-small-lead">Все тарифы = ' + tier + " " +
      plural(tier, "устройство", "устройства", "устройств") + ".</p>";
    if (!catalog) {
      return shell('<section class="tm-page tm-plans-page">' + headline + lead +
        '<div class="tm-loading"><span class="tm-spinner"></span></div></section>');
    }
    const plans = planOrder(catalog.plans);
    const cards = plans.map(plan => planCard(plan)).join("");
    const trial = catalog.trial || {};
    const trialLabel = trial.name || "7 дней за 10 ₽";
    const primary = state.selectedPlan
      ? '<button class="tm-button tm-button-white" data-action="plan-continue">Оплатить ' +
        money(state.selectedPlan.price_rub, "RUB") + "</button>"
      : '<button class="tm-button tm-button-white" data-action="plan-continue" disabled>Выбери период</button>';
    return shell(
      '<section class="tm-page tm-plans-page">' + headline + lead +
      '<div class="tm-app-mark"><img src="' + ASSETS + "/bymevpn-logo.png" + '" alt=""></div>' +
      '<div class="tm-plan-list">' + cards + "</div>" +
      '<div class="tm-chip center">✓ Можно отменить в любое время</div>' +
      primary +
      '<button class="tm-button tm-button-glass tm-section-gap" data-action="paid-trial-bot">' +
      esc("Пробный тариф · " + trialLabel) + "</button>" +
      '<p class="tm-plan-note">Пробный тариф для новых аккаунтов оформляется в Telegram-боте через ЮKassa. Оплата подписки — за весь период; цены загружаются из действующего каталога ByMeVPN.</p>' +
      "</section>"
    );
  }

  function changePlanScreen() {
    const catalog = state.planCatalog;
    const plans = catalog ? planOrder(catalog.plans) : [];
    return shell(
      '<section class="tm-page tm-plans-page">' +
      '<h1 class="tm-plan-headline">Выберите<br><em>новый тариф</em></h1>' +
      '<p class="tm-small-lead">Все тарифы = ' + Number(state.devicesTier || 2) + " устройства.</p>" +
      '<div class="tm-app-mark"><img src="' + ASSETS + "/bymevpn-logo.png" + '" alt=""></div>' +
      '<div class="tm-plan-list">' + (plans.map(plan => planCard(plan)).join("") || '<div class="tm-loading"><span class="tm-spinner"></span></div>') + "</div>" +
      '<button class="tm-button tm-button-white tm-section-gap" data-action="plan-save"' +
      (state.selectedPlan ? "" : " disabled") + ">Сохранить</button>" +
      "</section>"
    );
  }

  // -------------------------------------------------------------- payment

  function paymentSheet() {
    const plan = state.selectedPlan || {};
    const enabled = !!(state.planCatalog && state.planCatalog.purchase_enabled);
    const wrap = openSheet(
      '<div class="tm-grabber"></div>' +
      '<div class="tm-pay-head"><strong>BYMEVPN</strong><span class="tm-pay-currency">RUB</span></div>' +
      '<div class="tm-pay-logos"><span>МИР</span><span>ЮKassa</span></div>' +
      '<div class="tm-pay-summary"><span>' + esc(plan.name || "Подписка") + "</span>" +
      "<strong>" + money(plan.price_rub, "RUB") + "</strong>" +
      "<small>" + esc(plan.days || "") + " дней · " + esc(plan.devices || "") + " устройств</small></div>" +
      '<button class="tm-button tm-button-white" data-action="pay" data-provider="yookassa"' +
      (enabled && !state.paymentBusy ? "" : " disabled") + ">Оплатить " + money(plan.price_rub, "RUB") + "</button>" +
      '<button class="tm-pay-option" data-action="pay" data-provider="crypto"' +
      (enabled && !state.paymentBusy ? "" : " disabled") + '>' +
      '<span class="tm-pay-logo crypto">◎</span><span><strong>CryptoBot</strong>' +
      "<small>Оплата криптовалютой</small></span><b>›</b></button>" +
      '<div class="tm-notice-card" style="margin-top:12px"><strong>Карта не из России?</strong>' +
      "Оплата зарубежной картой с помощью Visa и Mastercard.</div>" +
      '<p class="tm-legal">Нажимая «Оплатить», вы соглашаетесь с условиями сервиса. ' +
      "Платёж обрабатывается провайдером ЮKassa. Данные карты ByMeVPN не получает.</p>" +
      '<p class="tm-legal">Отменить подписку можно в любой момент.</p>' +
      '<div class="tm-telegram-mark"><i>T</i>Telegram Mini Apps</div>',
      { dismissible: true }
    );
    wrap.addEventListener("click", event => {
      const action = event.target.closest("[data-action]");
      if (!action) return;
      if (action.dataset.action === "pay") {
        event.stopPropagation();
        startPayment(action.dataset.provider);
      }
    });
  }

  function paymentPendingScreen() {
    const plan = state.selectedPlan || {};
    return shell(
      '<section class="tm-page">' +
      '<div class="tm-success"><div class="tm-success-icon">◷</div>' +
      "<h2>Заверши<br><em>оплату</em></h2>" +
      "<p>Оплата проходит на странице провайдера. После подтверждения подписка активируется автоматически.</p>" +
      '<button class="tm-button tm-button-white" data-action="check-payment">Проверить оплату</button>' +
      '<button class="tm-button tm-button-glass tm-section-gap" data-action="back">Назад</button>' +
      "</div></section>"
    );
  }

  function activatedScreen() {
    const platformName = (tg && tg.platform) === "windows" ? "Windows"
      : (tg && tg.platform) === "mac" ? "Mac"
      : (tg && tg.platform) === "ios" ? "iPhone"
      : (tg && tg.platform) === "android" ? "Android" : "этом устройстве";
    return shell(
      '<section class="tm-page">' +
      '<div class="tm-app-mark" style="margin-top:26px"><img src="' + ASSETS + "/bymevpn-logo.png" + '" alt=""></div>' +
      '<h1 class="tm-display center" style="text-align:center">Подписка.<br><em class="tm-gradient-text">активирована.</em></h1>' +
      '<p class="tm-lead center">Выбери на каком устройстве настроить VPN. Это нужно сделать один раз — дальше работает само.</p>' +
      '<div class="tm-chip center">✦ +1 билет в розыгрыше</div>' +
      '<div class="tm-pay-done"><b>✓</b><span>Оплата прошла успешно</span></div>' +
      '<button class="tm-button tm-button-white" data-action="connect">Настроить на этом ' + platformName + "</button>" +
      '<button class="tm-button tm-button-glass tm-section-gap" data-action="home">Позже</button>' +
      "</section>"
    );
  }

  // ----------------------------------------------------------------- home

  function homeScreen() {
    const sub = state.subscription || {};
    const isActive = active(sub);
    const days = daysLeft(sub);
    const devices = state.devicesLoaded ? state.devices : [];
    const deviceRows = devices.slice(0, 2).map(d =>
      '<button class="tm-device-line" data-action="device-detail" data-id="' + esc(d.id) + '">' +
      "<span>" + esc(d.name || "Устройство") + "</span><b>›</b></button>").join("");
    const devicePanel =
      '<section class="tm-devices-panel">' +
      '<div class="tm-device-caption">Устройства подключено ' + (state.devicesLoaded ? devices.length : "—") +
      " из " + esc(state.deviceLimit || sub.max_devices || "—") + "</div>" +
      (deviceRows || '<div class="tm-device-empty">' +
        (state.devicesLoaded ? "Пока нет подключённых устройств" : "Загружаем устройства…") + "</div>") +
      '<button class="tm-device-manage" data-action="devices">Все устройства <span>›</span></button>' +
      "</section>";
    const raffle = state.giveaway
      ? '<button class="tm-raffle" data-action="bonus"><span class="tm-raffle-icon">✦</span><span>' +
        "<strong>" + esc(state.giveaway.title || "Розыгрыш") + "</strong>" +
        "<small>Мои билеты · " + esc(state.giveaway.referral_count || 0) + "<br>Открыть розыгрыш</small>" +
        "</span><b>›</b></button>"
      : "";
    const status = isActive ? (sub.status === "trial" ? "Пробная версия" : "Подписка активна") : "Подписка не активна";
    const left = isActive ? (days === null ? "Доступ активен" : "Осталось " + days + " " + plural(days, "день", "дня", "дней")) : "Нужна подписка";
    const renewal = isActive
      ? [sub.plan_name || "", shortDate(sub.expires_at_unix)].filter(Boolean).join(", ")
      : "Не активировано";
    return shell(
      '<section class="tm-home">' +
      '<div class="tm-brandline">BYMEVPN</div>' +
      '<div class="tm-home-title-row"><h1 class="tm-home-title">Мой аккаунт</h1>' +
      '<button class="tm-icon-button" data-action="home" aria-label="Обновить">⟳</button></div>' +
      '<div class="tm-account-stats"><div><strong>' + esc(status) + "</strong><small>" + esc(left) +
      "</small></div><i></i><div><strong>Продление</strong><small>" + esc(renewal) + "</small></div></div>" +
      row("👥", "Управлять подпиской", "", "subscription") +
      (!isActive ? '<button class="tm-button tm-button-white tm-section-gap" data-action="plans">Выбрать тариф</button>' : "") +
      devicePanel + raffle +
      '<button class="tm-gift-banner" data-action="gift"><span>ПОДАРИТЬ<br>VPN</span><b>✧</b></button>' +
      '<div class="tm-home-actions"><button data-action="support">ⓘ Поддержка <b>›</b></button>' +
      '<button data-action="share-bot">↗ Поделиться <b>›</b></button></div>' +
      '<button class="tm-row tm-section-gap" data-action="gift-redeem"><span class="tm-row-icon">🎁</span>' +
      '<span class="tm-row-copy"><strong>Активировать подарок</strong><small>Введи код, который прислал друг</small></span>' +
      '<span class="tm-arrow">›</span></button>' +
      '<button class="tm-row tm-section-gap" data-action="history"><span class="tm-row-icon">◷</span>' +
      '<span class="tm-row-copy"><strong>История покупок</strong><small>Платежи и операции</small></span>' +
      '<span class="tm-arrow">›</span></button>' +
      "</section>"
    );
  }

  // --------------------------------------------------------- subscription

  function tiktokIphoneScreen() {
    return page("TikTok на iPhone",
      '<section class="tm-sub-section">' +
      '<p class="tm-lead">Если TikTok недоступен или работает некорректно, выполните шаги по порядку.</p>' +
      '<ol class="tm-tiktok-steps">' +
      '<li><strong>Измените регион iPhone на США.</strong><span>Настройки → Основные → Язык и регион → Регион.</span></li>' +
      '<li><strong>Удалите TikTok.</strong><span>Перед удалением сохраните нужные черновики: они могут исчезнуть вместе с приложением.</span></li>' +
      '<li><strong>Включите ByMeVPN.</strong><span>Подключитесь к VPN до повторной установки.</span></li>' +
      '<li><strong>Установите TikTok заново.</strong><span>Скачайте приложение и войдите в свой аккаунт.</span></li>' +
      '</ol>' +
      '<button class="tm-button tm-button-white" data-action="back-subscription">Вернуться к подписке</button>' +
      '</section>'
    );
  }

  function subscriptionScreen() {
    const sub = state.subscription || {};
    const isActive = active(sub);
    const days = daysLeft(sub);
    const method = state.paymentMethodData || {};
    const renewal = state.renewal || {};
    const cardLabel = method.payment_method_title
      ? method.payment_method_title.replace(/^(\S+)\s+(\d{4})\s*(\d{2})\s*(\d{2})?$/, "•••• $2")
      : "Карта не привязана";
    const connectionUrl = state.connection && state.connection.subscription_url;
    const planTitle = sub.status === "trial"
      ? "Пробный доступ"
      : (isActive ? (sub.plan_name || "Подписка активна") : "Подписка не активна");
    const renewalCard = renewal.auto_renew
      ? '<div class="tm-connect-meta"><strong>Автопродление включено</strong><small>Следующее списание будет по сохранённому способу оплаты.</small></div>'
      : '<div class="tm-connect-meta"><strong>Автопродление выключено</strong><small>Новых автоматических списаний нет.</small></div>';
    return page("Подписка",
      '<section class="tm-sub-hero">' +
      '<div class="tm-sub-hero-top"><span class="tm-sub-eyebrow">' + (isActive ? "ДОСТУП АКТИВЕН" : "НЕТ АКТИВНОЙ ПОДПИСКИ") + '</span>' +
      '<span class="tm-sub-status' + (isActive ? " active" : "") + '">' + (isActive ? "Активна" : "Не активна") + "</span></div>" +
      '<strong class="tm-sub-hero-title">' + esc(planTitle) + "</strong>" +
      '<div class="tm-sub-hero-stats">' +
      '<div><small>Осталось</small><b>' + (isActive && days !== null ? esc(days + " " + plural(days, "день", "дня", "дней")) : "—") + "</b></div>" +
      '<div><small>Действует до</small><b>' + (isActive ? esc(shortDate(sub.expires_at_unix)) : "—") + "</b></div>" +
      "</div>" +
      "</section>" +
      (isActive
        ? '<section class="tm-sub-section tm-sub-connect"><h2>Подключение</h2>' +
          '<p>Ссылка подписки подходит для Happ, INCY и других совместимых VPN-клиентов.</p>' +
          (connectionUrl
            ? linkField(connectionUrl, "Скопировать ссылку подписки")
            : '<button class="tm-link-field" data-action="connect"><span>Получить ссылку подключения</span><span class="tm-copy-glyph">↗</span></button>') +
          '<button class="tm-button tm-button-white tm-section-gap" data-action="connect">Настроить подключение</button>' +
          "</section>"
        : '<section class="tm-sub-section"><button class="tm-button tm-button-white" data-action="plans">Выбрать подписку</button></section>') +
      '<button class="tm-row tm-section-gap" data-action="tiktok-iphone"><span class="tm-row-icon">♪</span>' +
      '<span class="tm-row-copy"><strong>TikTok на iPhone</strong><small>Краткая инструкция по настройке</small></span><span class="tm-arrow">›</span></button>' +
      '<div class="tm-dashed"></div>' +
      '<section class="tm-sub-section"><h2>Тариф</h2>' +
      '<button class="tm-row" data-action="plans"><span class="tm-row-icon">◉</span>' +
      '<span class="tm-row-copy"><strong>Изменить тариф</strong><small>Срок и количество устройств</small></span><span class="tm-arrow">›</span></button>' +
      "</section>" +
      '<div class="tm-dashed"></div>' +
      '<section class="tm-sub-section"><h2>Способ оплаты</h2>' +
      '<div class="tm-payment-method">💳 &nbsp;' + esc(cardLabel) + "</div>" +
      '<button class="tm-row" data-action="payment-method"><span class="tm-row-icon">✎</span>' +
      '<span class="tm-row-copy"><strong>Изменить карту</strong></span><span class="tm-arrow">›</span></button>' +
      "</section>" +
      '<div class="tm-dashed"></div>' +
      '<section class="tm-sub-section"><h2>Автопродление</h2>' +
      renewalCard +
      (renewal.auto_renew
        ? '<button class="tm-button tm-button-glass tm-section-gap" data-action="cancel-renewal">Отключить автопродление</button>'
        : renewal.can_enable
          ? '<button class="tm-button tm-button-glass tm-section-gap" data-action="enable-renewal">Включить автопродление</button>'
          : "") +
      "</section>" +
      '<div class="tm-dashed"></div>' +
      '<section class="tm-sub-section"><h2>Резервный вход</h2>' +
      '<button class="tm-row" data-action="backup"><span class="tm-row-icon">🔑</span>' +
      '<span class="tm-row-copy"><strong>Резервный вход</strong><small>Дополнительный способ восстановления доступа</small></span><span class="tm-arrow">›</span></button>' +
      "</section>"
    );
  }

    function cardSheet() {
    const method = state.paymentMethodData || {};
    const hasCard = !!method.has_payment_method;
    const amount = Number(method.card_verify_amount_rub) || 10;
    openSheet(
      '<div class="tm-grabber"></div>' +
      '<div class="tm-sheet-title">Изменить карту</div>' +
      '<button class="tm-button tm-button-white" data-action="card-link">Привязать новую карту</button>' +
      '<div class="tm-notice-card tm-section-gap"><strong>' + (hasCard ? "Текущая карта" : "Карта не привязана") + "</strong>" +
      esc(method.payment_method_title || "Сохранённого способа оплаты пока нет") + "</div>" +
      '<div class="tm-notice-card">Спишем <em>' + amount + " ₽</em> для проверки новой карты — деньги вернутся через несколько минут. " +
      "Следующее списание подписки пройдёт уже с новой карты.</div>" +
      '<p class="tm-legal">Оплачивая подписку, ты соглашаешься с условиями сервиса и обработкой персональных данных.</p>' +
      '<div class="tm-telegram-mark"><i>T</i>Telegram Mini Apps</div>'
    );
  }

  // -------------------------------------------------------------- devices

  function devicesScreen() {
    const rows = state.devices.map(d =>
      '<button class="tm-device-item" data-action="device-detail" data-id="' + esc(d.id) + '">' +
      '<span class="tm-row-icon">▣</span><span><strong>' + esc(d.name || "Устройство") + "</strong>" +
      "<small>" + esc(d.platform || "") + (d.last_seen ? " · " + esc(d.last_seen) : "") + "</small></span><b>›</b></button>").join("");
    return page("Устройства",
      '<div class="tm-device-count">' + state.devices.length + " <small>из " + esc(state.deviceLimit || "—") + " устройств</small></div>" +
      (rows ? '<div class="tm-device-list">' + rows + "</div>"
        : '<div class="tm-notice-card">Пока нет подключённых устройств.</div>') +
      '<button class="tm-button tm-button-white" data-action="connect">Подключить устройство</button>'
    );
  }

  function deviceDetailScreen() {
    const d = state.selectedDevice || {};
    const name = d.name || "Устройство";
    return page("Устройство",
      '<div class="tm-device-hero">' + ICONS.laptop +
      "<h2>" + esc(name) + "</h2>" +
      "<p>Подключён " + esc(d.last_seen || "недавно") + "</p></div>" +
      '<button class="tm-button tm-button-white" data-action="reconnect">Переподключить</button>' +
      '<p class="tm-center-note">Заново добавит VPN в приложение</p>' +
      '<div class="tm-dashed"></div>' +
      '<button class="tm-button tm-button-remove" data-action="remove-device">Убрать устройство</button>' +
      '<p class="tm-center-note">VPN отключится — сможешь подключить другое. Вернуть можно через 15 минут</p>' +
      '<div class="tm-dashed"></div>' +
      '<p class="tm-block-note">Устройство продано или у другого человека? ' +
      '<button class="tm-text-link tm-warm" style="margin:0;display:inline" data-action="block-device">Заблокировать навсегда</button></p>'
    );
  }

  function removeDeviceSheet() {
    const d = state.selectedDevice || {};
    const name = d.name || "Устройство";
    openSheet(
      '<div class="tm-grabber"></div>' +
      '<div class="tm-sheet-title">Отключение устройства</div>' +
      '<div class="tm-notice-card"><strong>Отключить ' + esc(name) + "?</strong>" +
      "VPN перестанет работать на нём, а место освободится под другое устройство. Подключить " + esc(name) +
      " снова можно будет через 15 минут.</div>" +
      '<div class="tm-sheet-actions">' +
      '<button class="tm-button tm-button-white" data-action="remove-device-confirm">Отключить ' + esc(name) + "</button>" +
      '<button class="tm-button tm-button-glass" data-sheet-choice="close">Отмена</button>' +
      "</div>" +
      '<p class="tm-center-note">Устройство у другого человека? ' +
      '<button class="tm-text-link" style="margin:0;display:inline" data-action="block-device">Заблокировать навсегда</button></p>'
    );
  }

  // ----------------------------------------------------- connect workflow

  function connectScreen() {
    const sub = state.subscription || {};
    const clientId = state.selectedClient === "incy" ? "incy" : "happ";
    const platform = PLATFORMS.some(item => item.id === state.selectedPlatform)
      ? state.selectedPlatform : "android";
    const supportedClients = ["ios", "android"].includes(platform) ? ["happ", "incy"] : ["happ"];
    const chosenClient = supportedClients.includes(clientId) ? clientId : "happ";
    const client = CLIENTS[chosenClient];
    const connection = state.connection || {};
    const url = connection.subscription_url || "";
    const deepLink = chosenClient === "incy" ? connection.incy_link : connection.happ_link;
    const qr = chosenClient === "incy" ? connection.qr_incy_svg : connection.qr_svg;
    const download = client.download[platform] || client.download.android;
    const days = daysLeft(sub);
    const platformTabs = PLATFORMS.map(item =>
      '<button class="tm-connect-platform' + (item.id === platform ? " active" : "") +
      '" data-action="connection-platform" data-platform="' + item.id + '" aria-pressed="' +
      (item.id === platform ? "true" : "false") + '">' +
      ICONS[item.icon] + '<span>' + esc(item.name) + "</span></button>"
    ).join("");
    const clientTabs = supportedClients.map(id =>
      '<button class="tm-connect-client' + (id === chosenClient ? " active" : "") +
      '" data-action="connection-client" data-client="' + id + '" aria-pressed="' +
      (id === chosenClient ? "true" : "false") + '">' +
      '<img src="' + CLIENTS[id].logo + '" alt="">' +
      "<span><strong>" + CLIENTS[id].name + "</strong><small>" +
      (id === chosenClient ? "Выбрано" : "Доступно") + "</small></span></button>"
    ).join("");
    const status = active(sub)
      ? '<section class="tm-connect-status"><span class="tm-sub-status active">Подписка активна</span>' +
        '<strong>' + (days === null ? "Доступ открыт" : esc(days + " " + plural(days, "день", "дня", "дней"))) + "</strong>" +
        '<small>до ' + esc(shortDate(sub.expires_at_unix)) + "</small></section>"
      : '<section class="tm-connect-status"><strong>Нет активной подписки</strong><small>Оформите тариф, чтобы подключить устройства.</small></section>';
    const qrBlock = qr
      ? '<div class="tm-connect-qr-wrap">' + qr + '</div>'
      : '<div class="tm-connect-qr-placeholder">QR-код появится после загрузки ссылки</div>';
    const connectAction = deepLink
      ? '<button class="tm-button tm-button-white tm-connect-open" data-action="open-client">Открыть ' + client.name + "</button>"
      : (!state.connectionLoaded
        ? '<div class="tm-connect-loading"><span class="tm-spinner"></span><small>Подготавливаем подключение…</small></div>'
        : '<button class="tm-button tm-button-white tm-connect-open" data-action="connection-reload">Повторить подготовку</button>');
    return page("Подключение",
      status +
      '<section class="tm-connect-section"><div class="tm-connect-heading"><h2>Устройство</h2><small>Выберите платформу</small></div>' +
      '<div class="tm-connect-platform-grid">' + platformTabs + "</div></section>" +
      '<section class="tm-connect-section"><div class="tm-connect-heading"><h2>VPN-клиент</h2><small>Для выбранной системы</small></div>' +
      '<div class="tm-connect-client-grid">' + clientTabs + "</div>" +
      '<a class="tm-connect-download" href="' + esc(download) + '" target="_blank" rel="noopener">Скачать ' + client.name + " <span>↗</span></a>" +
      "</section>" +
      '<section class="tm-connect-section tm-connect-main-card"><div class="tm-connect-heading"><h2>Подключить это устройство</h2></div>' +
      '<p class="tm-lead">Откройте ссылку в ' + client.name + '. Приложение добавит конфигурацию — останется включить VPN.</p>' +
      connectAction +
      '<button class="tm-button tm-button-glass tm-section-gap" data-action="connection-guide">Инструкция по шагам</button>' +
      "</section>" +
      '<section class="tm-connect-section"><div class="tm-connect-heading"><h2>Другое устройство</h2><small>Отсканируйте QR-код</small></div>' +
      '<div class="tm-connect-qr-card">' + qrBlock +
      '<div class="tm-connect-qr-copy"><strong>Перенесите подписку</strong><small>Откройте ' + client.name + ' на другом устройстве и отсканируйте код.</small>' +
      '<button class="tm-button tm-button-glass" data-action="share-connection">Поделиться ссылкой</button></div></div>' +
      "</section>" +
      '<section class="tm-connect-section"><div class="tm-connect-heading"><h2>Ссылка подписки</h2><small>Для ручного импорта</small></div>' +
      (url ? linkField(url, "Скопировать ссылку") : '<p class="tm-center-note">Загружаем ссылку подключения…</p>') +
      '<p class="tm-center-note">Ссылка конфиденциальна. Не отправляйте её незнакомым людям.</p></section>' +
      '<div class="tm-connect-finish"><button class="tm-button tm-button-glass" data-action="confirm-connected">Уже подключил</button></div>'
    );
  }

    function clientChoiceScreen() {
    const options = ["happ", "incy"].map(id =>
      '<button class="tm-choice" data-action="client" data-client="' + id + '">' +
      '<img src="' + CLIENTS[id].logo + '" alt="' + CLIENTS[id].name + '">' +
      "<strong>Да, установлен " + CLIENTS[id].name + "</strong></button>").join("");
    return page("Клиент",
      '<div class="tm-client-heading"><div class="tm-client-logos">' +
      '<img src="' + CLIENTS.happ.logo + '" alt="HAPP"><img src="' + CLIENTS.incy.logo + '" alt="INCY">' +
      "</div>" +
      "<h2>У тебя установлен<br><em>HAPP или INCY?</em></h2>" +
      "<p>Проверь, есть ли какое-то из этих приложений на том устройстве и ответь на вопрос.</p></div>" +
      '<div class="tm-choice-list">' + options +
      '<button class="tm-button tm-button-glass tm-section-gap" data-action="install-guide">Нет этих приложений</button>' +
      "</div>"
    );
  }

  function happInstalledScreen() {
    return page("Happ",
      '<div class="tm-client-heading">' +
      '<div class="tm-client-logos"><img src="' + CLIENTS.happ.logo + '" alt="HAPP"></div>' +
      "<h2>У тебя установлен<br><em>Happ?</em></h2>" +
      "<p>Проверь, есть ли такое приложение на этом устройстве и ответь на вопрос.</p></div>" +
      '<div class="tm-choice-list">' +
      '<button class="tm-button tm-button-white" data-action="happ-installed">Да, установлен</button>' +
      '<button class="tm-button tm-button-glass" data-action="install-guide">Нет</button>' +
      "</div>"
    );
  }

  function installGuideScreen() {
    const client = CLIENTS[state.selectedClient] || CLIENTS.happ;
    const platform = state.selectedPlatform === "tv" ? "tv" : state.selectedPlatform;
    const download = client.download[platform] || client.download.android;
    return page("Установка",
      '<div class="tm-install-logo"><img src="' + client.logo + '" alt="' + client.name + '"></div>' +
      '<h2 class="tm-big-heading">ByMeVPN работает через приложение <em>' + client.name + ".</em></h2>" +
      '<p class="tm-lead">Установи его по кнопке внизу и вернись сюда, чтобы завершить настройку.</p>' +
      '<a class="tm-button tm-button-white" href="' + esc(download) + '" target="_blank" rel="noopener">Скачать ' + client.name + "</a>" +
      '<button class="tm-button tm-button-glass tm-section-gap" data-action="happ-installed">Уже установил ' + client.name + "</button>"
    );
  }

  function androidGuideScreen() {
    const client = CLIENTS.happ;
    const qr = state.connection ? state.connection.qr_svg : "";
    return page("Инструкция",
      '<h2 class="tm-steps-title">1. Установи Happ <img src="' + client.logo + '" alt=""></h2>' +
      '<p class="tm-step-note">Открой Google Play → найди «Happ» → <em>установи</em></p>' +
      '<div class="tm-divider-dash">— Или напрямую —</div>' +
      '<a class="tm-button tm-button-glass" href="' + esc(client.download.android) + '" target="_blank" rel="noopener">Скачать APK напрямую</a>' +
      '<h2 class="tm-steps-title">2. Подключи VPN</h2>' +
      (qr
        ? '<div class="tm-qr-row"><div class="tm-qr">' + qr + "</div><p><em>Сканируй</em> камерой Android-устройства. Happ подключится сразу</p></div>"
        : '<div class="tm-qr tm-qr-loading">Готовим QR-код…</div>') +
      '<div class="tm-dashed"></div>' +
      '<p class="tm-step-note center">Или открой ссылку на Android-устройстве.<br>Happ запустится сам</p>' +
      '<button class="tm-row" data-action="share-connection"><span class="tm-row-icon">✈</span>' +
      '<span class="tm-row-copy"><strong>Поделиться в Telegram</strong></span><span class="tm-arrow">›</span></button>' +
      '<button class="tm-row" data-action="copy-sub"><span class="tm-row-icon">▤</span>' +
      '<span class="tm-row-copy"><strong>Скопировать ссылку</strong></span><span class="tm-arrow">›</span></button>' +
      '<div class="tm-dashed"></div>' +
      '<button class="tm-button tm-button-white" data-action="confirm-connected">Готово, VPN работает</button>'
    );
  }

  function iosGuideScreen() {
    const client = CLIENTS.incy;
    const qr = state.connection ? state.connection.qr_incy_svg : "";
    return page("Инструкция",
      '<h2 class="tm-steps-title">1. Установи ' + client.name + ' <img src="' + client.logo + '" alt=""></h2>' +
      '<p class="tm-step-note">Открой App Store → найди «' + client.name + "» → <em>установи</em></p>" +
      '<h2 class="tm-steps-title">2. Подключи VPN</h2>' +
      '<div class="tm-divider-dash">— QR-код —</div>' +
      (qr
        ? '<div class="tm-qr-row"><div class="tm-qr">' + qr + "</div><p><em>Сканируй</em> камерой Apple-устройства. " + client.name + " подключится сразу</p></div>"
        : '<div class="tm-qr tm-qr-loading">Готовим QR-код…</div>') +
      '<div class="tm-divider-dash">— Или ссылкой —</div>' +
      '<button class="tm-row" data-action="share-connection"><span class="tm-row-icon">✈</span>' +
      '<span class="tm-row-copy"><strong>Поделиться в Telegram</strong></span><span class="tm-arrow">›</span></button>' +
      '<button class="tm-row" data-action="copy-sub"><span class="tm-row-icon">▤</span>' +
      '<span class="tm-row-copy"><strong>Скопировать ссылку</strong></span><span class="tm-arrow">›</span></button>' +
      '<p class="tm-step-note center">Открой ссылку на Apple-устройстве<br>— ' + client.name + " запустится сам</p>" +
      '<div class="tm-dashed"></div>' +
      '<button class="tm-button tm-button-white" data-action="confirm-connected">Готово, VPN работает</button>'
    );
  }

  function manualLinkScreen() {
    const client = CLIENTS.happ;
    const url = state.connection && state.connection.subscription_url;
    return page("Подключение",
      '<div class="tm-install-logo"><img src="' + client.logo + '" alt=""></div>' +
      "<h2 class=\"tm-big-heading\">Happ не открылся сам.<br>Подключим <em>вручную</em>:</h2>" +
      '<h2 class="tm-steps-title">1. Установи Happ <img src="' + client.logo + '" alt=""></h2>' +
      '<p class="tm-step-note">Уже установил? Переходи ко второму шагу.</p>' +
      '<a class="tm-button tm-button-gradient" href="' + esc(client.download.windows) + '" target="_blank" rel="noopener">⬇ Скачать Happ</a>' +
      '<div class="tm-dashed"></div>' +
      '<h2 class="tm-steps-title">2. Добавь подписку</h2>' +
      '<p class="tm-step-note">Happ откроется и добавит VPN сам.</p>' +
      '<a class="tm-button tm-button-white" href="' + esc(state.connection && state.connection.happ_link || "#") + '">Открыть в Happ</a>' +
      '<div class="tm-divider-dash">— Или ссылкой —</div>' +
      '<button class="tm-button tm-button-gradient" data-action="copy-sub">▤ Скопировать ссылку</button>' +
      '<p class="tm-step-note center">Открой Happ, нажми «+» и вставь ссылку.</p>' +
      '<p class="tm-help-link">Нужна помощь?</p>'
    );
  }

  function connectionScreen() {
    const client = CLIENTS[state.selectedClient] || CLIENTS.happ;
    const url = state.connection && state.connection.subscription_url;
    return page("Подключение",
      "<h2 class=\"tm-big-heading\">Последний шаг — <em>подключение.</em></h2>" +
      "<p class=\"tm-lead\">Нажми кнопку снизу — " + client.name + " откроется и добавит VPN автоматически.</p>" +
      "<p class=\"tm-lead\">Тебе останется только нажать большую кнопку включения и дать все разрешения.</p>" +
      '<button class="tm-button tm-button-white" data-action="open-client">Подключиться</button>' +
      '<button class="tm-button tm-button-glass tm-section-gap" data-action="confirm-connected">Готово, всё работает</button>' +
      '<div class="tm-dashed"></div>' +
      linkField(url) +
      '<p class="tm-center-note">Или нажми на поле, чтобы скопировать ссылку подписки</p>' +
      '<a class="tm-help-link" href="' + SUPPORT + '" target="_blank" rel="noopener">Нужна помощь?</a>'
    );
  }

  function connectedScreen() {
    return page("Готово",
      '<div class="tm-success"><div class="tm-success-icon">✓</div>' +
      "<h2>Устройство<br><em>подключено.</em></h2>" +
      "<p>Включи VPN на новом устройстве — теперь подписка добавлена.</p>" +
      '<button class="tm-button tm-button-white" data-action="home">Готово</button>' +
      "</div>"
    );
  }

  // ---------------------------------------------------------------- gifts

  function giftScreen() {
    const catalog = state.giftCatalog;
    const plans = catalog ? planOrder((catalog.plans || []).filter(p => Number(p.devices) === 2)) : [];
    const cards = ["12m", "6m", "3m", "1m"].map(code => {
      const plan = plans.find(p => planPeriod(p) === code);
      if (!plan) return "";
      const bonus = planBonus(plan);
      const selected = state.giftPeriod === code;
      return '<button class="tm-plan-card tm-gift-card' + (selected ? " selected" : "") + '" data-action="gift-period" data-period="' + code + '">' +
        '<span class="tm-plan-radio' + (selected ? " checked" : "") + '"></span>' +
        '<span class="tm-plan-period">' + esc(PLAN_LABELS[code]) + "</span>" +
        (bonus > 0 ? '<span class="tm-plan-badge">+' + bonus + " мес</span>" : "") +
        '<span class="tm-plan-price"><span class="tm-plan-total">' + money(plan.price_rub, "RUB") + "</span>" +
        '<span class="tm-plan-month">разовый платёж</span></span></button>';
    }).join("");
    const selectedPlan = plans.find(p => planPeriod(p) === state.giftPeriod);
    return shell(
      '<section class="tm-page tm-plans-page">' +
      '<h1 class="tm-plan-headline">Выбери период<br><em>подарка.</em></h1>' +
      '<p class="tm-small-lead">Все тарифы = 2 устройства.</p>' +
      '<div class="tm-plan-list">' + (cards || '<div class="tm-loading"><span class="tm-spinner"></span></div>') + "</div>" +
      '<div class="tm-dashed"></div>' +
      '<div class="tm-gift-how"><h3>Как это работает</h3><ol>' +
      "<li>Выбери период и оплати</li><li>Получи ссылку</li><li>Отправь другу в Telegram</li>" +
      "<li>Билеты — после оплаты. Ещё столько же — после активации подарка.</li></ol></div>" +
      (selectedPlan
        ? '<button class="tm-button tm-button-white" data-action="gift-checkout">Подарить за ' + money(selectedPlan.price_rub, "RUB") + "</button>"
        : '<button class="tm-button tm-button-white" disabled>Выбери период</button>') +
      '<p class="tm-plan-note">разовый платёж • без автопродления</p>' +
      "</section>"
    );
  }

  function giftPaidScreen() {
    const order = state.giftOrder || {};
    const code = state.giftCode || order.code || "";
    const shareText = "Подарок ByMeVPN — подписка на " + (order.days || "") + " дней. Активируй по коду " + code;
    return shell(
      '<section class="tm-page">' +
      '<div class="tm-success"><div class="tm-success-icon">🎁</div>' +
      "<h2>Подарок<br><em>оплачен.</em></h2>" +
      "<p>Отправь код другу в Telegram — он активирует подписку в своём аккаунте.</p></div>" +
      '<div class="tm-gift-code" data-action="copy-gift">' + esc(code) + "</div>" +
      '<button class="tm-button tm-button-white" data-action="share-gift">Отправить в Telegram</button>' +
      '<button class="tm-button tm-button-glass tm-section-gap" data-action="copy-gift">Скопировать код</button>' +
      '<p class="tm-center-note">' + esc(shareText) + "</p>" +
      "</section>"
    );
  }

  function giftRedeemScreen() {
    return page("Подарок",
      '<div class="tm-reserve"><div class="tm-reserve-icon">🎁</div>' +
      "<h2>Активируй<br><em>подарок</em></h2>" +
      "<p>Введи код, который прислал тебе друг.</p>" +
      '<input class="tm-input" id="gift-code" placeholder="XXXXX-XXXXX" autocapitalize="characters" autocomplete="off">' +
      '<button class="tm-button tm-button-white" data-action="gift-redeem-submit">Активировать подарок</button>' +
      "</div>"
    );
  }

  // -------------------------------------------------------------- history

  function historyScreen() {
    const items = state.payments.map(p =>
      '<div class="tm-history-item"><strong>' + esc(date(p.created)) + "</strong>" +
      "<span>" + esc(p.tariff || ((p.days || 0) + " дней VPN")) + " — " + money(p.amount, p.currency) + "</span>" +
      "<small>" + esc(p.method || "Оплата") + " · " + (p.status === "success" ? "Успешно" : esc(p.status || "В обработке")) + "</small></div>").join("");
    return page("Покупки",
      '<h2 class="tm-history-title">История</h2>' +
      '<div class="tm-history-label">Платежи</div>' +
      '<div class="tm-dashed" style="margin-top:8px"></div>' +
      (items || '<p class="tm-muted">Покупок пока нет.</p>')
    );
  }

  function bonusScreen() {
    const g = state.giveaway;
    if (!g) {
      return page("Мои билеты",
        '<div class="tm-reserve"><div class="tm-reserve-icon">✦</div>' +
        "<h2>Сейчас нет<br><em>активного розыгрыша</em></h2>" +
        "<p>Когда начнётся новый розыгрыш, информация и билеты появятся здесь.</p></div>"
      );
    }
    return page("Мои билеты",
      '<div class="tm-reserve"><div class="tm-reserve-icon">✦</div>' +
      "<h2>" + esc(g.title || "Розыгрыш") + "</h2>" +
      "<p>" + esc(g.description || "Участвуй в розыгрыше ByMeVPN.") + "</p>" +
      '<div class="tm-notice-card"><strong>' + esc(g.referral_count || 0) + "</strong> приглашено · " +
      "<strong>" + esc(g.participants || 0) + "</strong> участников · " +
      "<strong>" + esc(g.prize_days || 0) + "</strong> дней приз</div>" +
      (g.joined
        ? '<div class="tm-notice-card">Ты участвуешь в розыгрыше.</div>'
        : '<button class="tm-button tm-button-white" data-action="join-giveaway" data-id="' + esc(g.id) + '">Участвовать</button>') +
      '<button class="tm-button tm-button-glass tm-section-gap" data-action="share-giveaway">Пригласить друзей</button>' +
      "</div>"
    );
  }

  // --------------------------------------------------------------- backup

  function backupScreen() {
    const email = state.user && state.user.email || "";
    if (email) {
      return page("Резервный вход",
        '<div class="tm-reserve"><div class="tm-reserve-icon">🔑</div>' +
        "<h2><em>Резервный</em> вход</h2>" +
        "<p>Привязанный email</p>" +
        '<div class="tm-gift-code" style="font-size:18px;letter-spacing:0.02em">' + esc(email) + "</div>" +
        '<p class="tm-muted">Сможешь входить и оплачивать на сайте, даже когда Telegram недоступен.</p>' +
        '<button class="tm-button tm-button-glass" data-action="backup">Изменить email</button>' +
        "</div>"
      );
    }
    if (state.emailPending) {
      return page("Подтверждение email",
        '<div class="tm-reserve"><div class="tm-reserve-icon">✉</div>' +
        "<h2>Проверь<br><em>почту</em></h2>" +
        "<p>Мы отправили шестизначный код на <em>" + esc(state.emailCandidate) + "</em></p>" +
        '<input class="tm-input" id="backup-code" inputmode="numeric" autocomplete="one-time-code" maxlength="6" placeholder="000000">' +
        '<button class="tm-button tm-button-white" data-action="email-verify">Получить доступ</button>' +
        '<button class="tm-text-link" data-action="email-back">Изменить адрес</button>' +
        "</div>"
      );
    }
    return page("Резервный вход",
      '<div class="tm-reserve"><div class="tm-reserve-icon">🔑</div>' +
      "<h2><em>Резервный</em> вход</h2>" +
      "<p>Привяжи email — сможешь входить и оплачивать на сайте, даже когда Telegram недоступен.</p>" +
      '<input class="tm-input" id="backup-email" type="email" autocomplete="email" placeholder="Введи свой E-mail">' +
      '<button class="tm-button tm-button-white tm-reserve-submit" data-action="email-request">Получить код</button>' +
      '<button class="tm-text-link" data-action="skip-backup">Пропустить</button>' +
      "</div>"
    );
  }

  function loginScreen() {
    return shell(
      '<section class="tm-page"><div class="tm-brandline">BYMEVPN</div>' +
      '<div class="tm-reserve"><div class="tm-reserve-icon">🔑</div>' +
      "<h2><em>Резервный</em> вход</h2>" +
      "<p>Привяжи email — сможешь входить и оплачивать на сайте, даже когда Telegram недоступен.</p>" +
      (state.emailLoginPending
        ? '<input class="tm-input" id="login-code" inputmode="numeric" autocomplete="one-time-code" maxlength="6" placeholder="Введи код из письма">' +
          '<button class="tm-button tm-button-white" data-action="email-login-verify">Войти</button>' +
          '<button class="tm-text-link" data-action="email-login-back">Изменить email</button>'
        : '<input class="tm-input" id="login-email" type="email" autocomplete="email" placeholder="Введи свой E-mail">' +
          '<button class="tm-button tm-button-white" data-action="email-login-request">Получить код</button>') +
      "</div></section>"
    );
  }

  function supportScreen() {
    const device = state.selectedDevice;
    return page("Поддержка",
      '<div class="tm-reserve"><div class="tm-reserve-icon">?</div>' +
      "<h2>Нужна<br><em>помощь?</em></h2>" +
      "<p>Напиши в поддержку ByMeVPN — поможем с подключением и аккаунтом.</p>" +
      (device
        ? '<p class="tm-muted">Устройство: ' + esc(device.name) + " · ID " + esc(device.id) + "</p>" +
          '<button class="tm-button tm-button-glass" data-action="copy-device-id">Скопировать ID устройства</button>'
        : "") +
      '<a class="tm-button tm-button-white tm-section-gap" href="' + SUPPORT + '" target="_blank" rel="noopener">Написать в поддержку</a>' +
      "</div>"
    );
  }

  // --------------------------------------------------------------- router

  function screenContent() {
    switch (state.screen) {
      case "login": return loginScreen();
      case "home": return homeScreen();
      case "plans": return plansScreen();
      case "change-plan": return changePlanScreen();
      case "payment-pending": return paymentPendingScreen();
      case "activated": return activatedScreen();
      case "subscription": return subscriptionScreen();
      case "tiktok-iphone": return tiktokIphoneScreen();
      case "devices": return devicesScreen();
      case "device-detail": return deviceDetailScreen();
      case "connect": return connectScreen();
      case "client-choice": return clientChoiceScreen();
      case "happ-installed": return happInstalledScreen();
      case "install-guide": return installGuideScreen();
      case "guide-android": return androidGuideScreen();
      case "guide-ios": return iosGuideScreen();
      case "manual-link": return manualLinkScreen();
      case "connection": return connectionScreen();
      case "connected": return connectedScreen();
      case "history": return historyScreen();
      case "bonus": return bonusScreen();
      case "gift": return giftScreen();
      case "gift-paid": return giftPaidScreen();
      case "gift-pending": return giftPendingScreen();
      case "gift-redeem": return giftRedeemScreen();
      case "backup": return backupScreen();
      case "support": return supportScreen();
      default: return homeScreen();
    }
  }

  function render() {
    root.innerHTML = screenContent();
    root.querySelectorAll("[data-action]").forEach(el => el.addEventListener("click", onAction));
    const showBack = !["home", "login", "plans"].includes(state.screen);
    if (tg && tg.BackButton) {
      if (showBack) tg.BackButton.show(); else tg.BackButton.hide();
    }
  }

  function go(screen) {
    state.previous = state.screen;
    state.screen = screen;
    render();
    if (tg && tg.HapticFeedback) tg.HapticFeedback.selectionChanged();
    window.scrollTo(0, 0);
  }

  function goBack() {
    const map = {
      "tiktok-iphone": "subscription",
      "device-detail": "devices",
      "client-choice": "connect",
      "happ-installed": "connect",
      "install-guide": "client-choice",
      "guide-android": "connect",
      "guide-ios": "connect",
      "manual-link": "connect",
      "connection": "install-guide",
      "payment-pending": "plans",
      "activated": "home",
      "connected": "home",
      "gift-paid": "gift",
      "change-plan": "subscription",
    };
    go(map[state.screen] || state.previous || "home");
  }

  async function refreshData() {
    await loadBootstrap();
    render();
  }

  async function copyText(value, message) {
    if (!value) { toast("Ссылка пока недоступна", "error"); return false; }
    try {
      await navigator.clipboard.writeText(value);
      toast(message || "Скопировано");
      return true;
    } catch (_) {
      const input = document.createElement("textarea");
      input.value = value;
      input.style.position = "fixed";
      input.style.opacity = "0";
      document.body.appendChild(input);
      input.select();
      const ok = document.execCommand("copy");
      input.remove();
      toast(ok ? (message || "Скопировано") : "Не удалось скопировать", ok ? "success" : "error");
      return ok;
    }
  }

  function copySheet(value) {
    openSheet(
      '<div class="tm-grabber"></div>' +
      '<div class="tm-success-icon" style="margin:0 auto 16px">🔗</div>' +
      "<h2>Ссылка подписки скопирована<br>в буфер обмена</h2>" +
      "<p>Вставь ссылку подписки в VPN-приложение для подключения</p>" +
      '<p class="tm-legal">Каждое VPN-приложение занимает одно устройство из лимита подписки.</p>'
    );
  }

  function shareUrl(url, text) {
    const share = "https://t.me/share/url?url=" + encodeURIComponent(url) +
      (text ? "&text=" + encodeURIComponent(text) : "");
    if (tg && tg.openTelegramLink) tg.openTelegramLink(share);
    else if (navigator.share) navigator.share({ url, text: text || "" }).catch(() => copyText(url, "Ссылка скопирована"));
    else copyText(url, "Ссылка скопирована");
  }

  async function startPayment(provider) {
    if (!state.selectedPlan || !state.planCatalog || !state.planCatalog.purchase_enabled) {
      toast("Оплата в Mini App пока недоступна", "error");
      return;
    }
    if (!state.paymentRequestId || state.paymentProvider !== provider) {
      state.paymentRequestId = "miniapp_" + Date.now() + "_" + Math.random().toString(36).slice(2, 12);
    }
    const requestId = state.paymentRequestId;
    state.paymentProvider = provider;
    state.paymentBusy = true;
    render();
    try {
      const order = await api("/mobile/v2/payment/create", {
        method: "POST",
        body: JSON.stringify({ plan_code: state.selectedPlan.code, request_id: requestId, provider }),
      });
      state.paymentBusy = false;
      state.paymentRequestId = null;
      state.paymentOrder = order;
      closeSheet();
      go("payment-pending");
      if (tg && tg.openLink) tg.openLink(order.payment_url);
      else window.location.href = order.payment_url;
    } catch (error) {
      state.paymentBusy = false;
      render();
      toast(error.message || "Не удалось создать платёж", "error");
    }
  }

  async function checkGiftPayment() {
    const invoice = state.giftOrder && state.giftOrder.invoice_id;
    if (!invoice) return;
    const result = await api("/miniapp/gift/check", {
      method: "POST",
      body: JSON.stringify({ invoice_id: invoice }),
    });
    if (result.status === "paid") {
      state.giftCode = result.code || state.giftCode;
      clearPending();
      go("gift-paid");
      toast("Подарок оплачен");
    } else if (result.status === "failed") {
      toast("Платёж не завершён", "error");
    } else {
      toast("Платёж ещё обрабатывается", "error");
    }
  }

  async function checkCardPayment() {
    if (!state.cardCheckInvoice) return;
    const result = await api("/miniapp/payment-method/link/check", {
      method: "POST",
      body: JSON.stringify({ invoice_id: state.cardCheckInvoice }),
    });
    if (result.status === "linked") {
      state.paymentMethodData = await api("/miniapp/payment-method");
      clearPending();
      go("subscription");
      toast("Новая карта привязана");
    } else if (result.status === "failed") {
      toast("Платёж не завершён", "error");
    } else {
      toast("Платёж ещё обрабатывается", "error");
    }
  }

  async function onAction(event) {
    const el = event.currentTarget;
    const action = el.dataset.action;
    if (!action) return;
    if (state.busy && ["cancel-renewal", "enable-renewal", "remove-device-confirm",
      "block-device", "join-giveaway", "logout", "gift-redeem-submit", "card-link"].includes(action)) return;
    try {
      switch (action) {
        case "home":
          state.screen = "home";
          await refreshData();
          break;
        case "back":
          goBack();
          break;
        case "subscription":
          go("subscription");
          if (active(state.subscription) && !state.connectionLoaded) loadConnection();
          api("/miniapp/payment-method").then(data => {
            state.paymentMethodData = data;
            if (state.screen === "subscription") render();
          }).catch(() => {});
          break;
        case "plans":
          state.devicesTier = Number((state.subscription && state.subscription.max_devices) || state.deviceLimit || 2);
          go("plans");
          state.planCatalog = null;
          state.selectedPlan = null;
          render();
          try {
            state.planCatalog = await api("/mobile/v2/plans?devices=" + state.devicesTier);
            render();
          } catch (error) {
            toast(error.message || "Не удалось загрузить тарифы", "error");
          }
          break;
        case "plan-select": {
          const code = el.dataset.code;
          state.selectedPlan = (state.planCatalog && state.planCatalog.plans || []).find(p => p.code === code) || null;
          if (!state.selectedPlan) { toast("Тариф недоступен", "error"); return; }
          render();
          break;
        }
        case "plan-continue":
          if (!state.selectedPlan) { toast("Сначала выбери тариф", "error"); return; }
          paymentSheet();
          break;
        case "pay":
          await startPayment(el.dataset.provider || "yookassa");
          break;
        case "check-payment": {
          if (!state.paymentOrder) return;
          const query = "?invoice_id=" + encodeURIComponent(state.paymentOrder.invoice_id) +
            "&provider=" + encodeURIComponent(state.paymentProvider);
          const result = await api("/mobile/v2/payment/check" + query);
          if (result.status === "succeeded" || result.is_active) {
            state.purchaseCompleted = true;
            await refreshData();
            go("activated");
            toast("Оплата подтверждена");
          } else {
            toast("Платёж ещё обрабатывается", "error");
          }
          break;
        }
        case "paid-trial-bot":
          if (tg && tg.openTelegramLink) tg.openTelegramLink(BOT);
          else window.location.href = BOT;
          break;
        case "change-plan":
          go("change-plan");
          state.planCatalog = null;
          render();
          try {
            state.planCatalog = await api("/mobile/v2/plans?devices=" + state.devicesTier);
            render();
          } catch (error) {
            toast(error.message || "Не удалось загрузить тарифы", "error");
          }
          break;
        case "plan-save":
          if (!state.selectedPlan) { toast("Сначала выбери тариф", "error"); return; }
          go("subscription");
          toast("Тариф сохранён");
          break;
        case "devices":
          go("devices");
          await loadDevices();
          break;
        case "device-detail":
          state.selectedDevice = state.devices.find(d => String(d.id) === String(el.dataset.id)) || null;
          go("device-detail");
          break;
        case "remove-device":
          removeDeviceSheet();
          break;
        case "remove-device-confirm": {
          if (!state.selectedDevice) return;
          state.busy = true;
          await api("/devices/" + encodeURIComponent(state.selectedDevice.id), { method: "DELETE" });
          state.busy = false;
          closeSheet();
          toast("Устройство отключено");
          await refreshData();
          go("devices");
          break;
        }
        case "block-device": {
          if (!state.selectedDevice) return;
          const confirmed = await confirmSheet({
            title: "Блокировка устройства",
            body: '<div class="tm-notice-card"><strong>Заблокировать ' + esc(state.selectedDevice.name || "устройство") + "?</strong>" +
              "Устройство больше не сможет получить конфигурацию подписки. Все остальные устройства потребуется переподключить заново.</div>",
            confirm: "Заблокировать",
          });
          if (!confirmed) return;
          state.busy = true;
          const result = await api("/miniapp/devices/block", {
            method: "POST",
            body: JSON.stringify({ device_id: String(state.selectedDevice.id) }),
          });
          state.busy = false;
          closeSheet();
          toast(result && result.subscription_rotated
            ? "Устройство заблокировано, подписка обновлена"
            : "Устройство заблокировано");
          await refreshData();
          go("devices");
          break;
        }
        case "connect":
          go("connect");
          if (!state.connection) loadConnection();
          break;
        case "tiktok-iphone":
          go("tiktok-iphone");
          break;
        case "back-subscription":
          go("subscription");
          break;
        case "connection-reload":
          await loadConnection();
          break;
        case "connection-platform":
          state.selectedPlatform = el.dataset.platform;
          if (!["ios", "android"].includes(state.selectedPlatform)) state.selectedClient = "happ";
          render();
          break;
        case "connection-client":
          state.selectedClient = el.dataset.client === "incy" ? "incy" : "happ";
          render();
          break;
        case "connection-guide":
          if (state.selectedPlatform === "windows") go("manual-link");
          else if (state.selectedPlatform === "tv") go("install-guide");
          else if (state.selectedPlatform === "android" && state.selectedClient === "happ") go("guide-android");
          else if (state.selectedPlatform === "ios" && state.selectedClient === "incy") go("guide-ios");
          else go("connection");
          break;
        case "platform":
          state.selectedPlatform = el.dataset.platform;
          if (state.selectedPlatform === "windows") {
            go("manual-link");
            loadConnection();
          } else if (state.selectedPlatform === "tv") {
            state.selectedClient = "happ";
            go("install-guide");
          } else if (state.selectedPlatform === "android") {
            state.selectedClient = "happ";
            go("happ-installed");
          } else {
            state.selectedClient = "happ";
            go("client-choice");
          }
          break;
        case "client":
          state.selectedClient = el.dataset.client;
          state.connection = null;
          if (state.selectedClient === "incy") {
            go("guide-ios");
            loadConnection();
          } else {
            go("install-guide");
          }
          break;
        case "install-guide":
          state.connection = null;
          go("install-guide");
          break;
        case "happ-installed":
          if (state.selectedPlatform === "android") {
            go("guide-android");
            loadConnection();
          } else {
            go("connection");
            loadConnection();
          }
          break;
        case "open-client":
          if (!state.connection) { await loadConnection(); }
          const link = state.connection
            ? (state.selectedClient === "incy" ? state.connection.incy_link : state.connection.happ_link)
            : "";
          if (!link) { toast("Ссылка приложения недоступна", "error"); return; }
          window.location.href = link;
          break;
        case "copy-sub":
          if (!state.connection) await loadConnection();
          await copyText(state.connection && state.connection.subscription_url, "Ссылка подписки скопирована");
          copySheet(state.connection && state.connection.subscription_url);
          break;
        case "share-connection":
          if (!state.connection) await loadConnection();
          shareUrl((state.connection && state.connection.connect_page_url) || (state.connection && state.connection.subscription_url) || "");
          break;
        case "confirm-connected":
          go("connected");
          break;
        case "reconnect":
          await loadConnection();
          go("connection");
          break;
        case "history":
          go("history");
          if (!state.historyLoaded) await loadHistory();
          break;
        case "bonus":
          go("bonus");
          break;
        case "join-giveaway":
          state.busy = true;
          await api("/miniapp/giveaway/join", {
            method: "POST",
            body: JSON.stringify({ giveaway_id: Number(el.dataset.id) }),
          });
          state.busy = false;
          const campaign = await api("/miniapp/giveaway");
          state.giveaway = campaign && campaign.active ? campaign.campaign : null;
          go("bonus");
          toast("Ты участвуешь в розыгрыше");
          break;
        case "share-giveaway":
          if (state.giveaway && state.giveaway.share_url) shareUrl(state.giveaway.share_url);
          break;
        case "share-bot":
          shareUrl(BOT);
          break;
        case "gift":
          go("gift");
          state.giftCatalog = null;
          state.giftPeriod = "6m";
          render();
          api("/mobile/v2/plans?devices=2").then(data => {
            state.giftCatalog = data;
            if (state.screen === "gift") render();
          }).catch(() => {});
          break;
        case "gift-period":
          state.giftPeriod = el.dataset.period;
          render();
          break;
        case "gift-checkout": {
          const plans = (state.giftCatalog && state.giftCatalog.plans || []).filter(p => Number(p.devices) === 2);
          const plan = plans.find(p => planPeriod(p) === state.giftPeriod);
          if (!plan) { toast("Выбери период подарка", "error"); return; }
          state.busy = true;
          const order = await api("/miniapp/gift/checkout", {
            method: "POST",
            body: JSON.stringify({ plan_code: planPeriod(plan) }),
          });
          state.busy = false;
          state.giftOrder = order;
          state.giftCode = order.code;
          savePending({ kind: "gift", invoice_id: order.invoice_id, code: order.code, days: order.days });
          go("gift-pending");
          if (tg && tg.openLink) tg.openLink(order.payment_url);
          else window.location.href = order.payment_url;
          break;
        }
        case "gift-check":
          await checkGiftPayment();
          break;
        case "copy-gift":
          await copyText(state.giftCode, "Код подарка скопирован");
          break;
        case "share-gift":
          shareUrl(BOT, "Подарок ByMeVPN — подписка на " + ((state.giftOrder && state.giftOrder.days) || "") +
            " дней. Активируй по коду " + state.giftCode);
          break;
        case "gift-redeem":
          go("gift-redeem");
          break;
        case "gift-redeem-submit": {
          const input = document.getElementById("gift-code");
          const code = (input && input.value || "").trim();
          if (!code) { toast("Введи код подарка", "error"); return; }
          state.busy = true;
          const result = await api("/miniapp/gift/redeem", {
            method: "POST",
            body: JSON.stringify({ code }),
          });
          state.busy = false;
          await refreshData();
          go("connected");
          toast("Подарок активирован: " + result.days + " дней");
          break;
        }
        case "payment-method":
          state.paymentMethodData = await api("/miniapp/payment-method");
          cardSheet();
          break;
        case "card-link": {
          state.busy = true;
          const requestId = "card_" + Date.now() + "_" + Math.random().toString(36).slice(2, 10);
          const order = await api("/miniapp/payment-method/link", {
            method: "POST",
            body: JSON.stringify({ request_id: requestId }),
          });
          state.busy = false;
          state.cardLinkRequestId = requestId;
          state.cardCheckInvoice = order.invoice_id;
          savePending({ kind: "card", invoice_id: order.invoice_id, request_id: requestId });
          closeSheet();
          if (tg && tg.openLink) tg.openLink(order.payment_url);
          else window.location.href = order.payment_url;
          break;
        }
        case "card-check":
          await checkCardPayment();
          break;
        case "cancel-renewal":
          state.busy = true;
          await api("/mobile/v2/renewal/cancel", { method: "POST", body: JSON.stringify({ confirm: true }) });
          state.busy = false;
          await refreshData();
          go("subscription");
          toast("Автопродление отключено");
          break;
        case "enable-renewal":
          state.busy = true;
          await api("/mobile/v2/renewal/enable", { method: "POST", body: JSON.stringify({ confirm: true }) });
          state.busy = false;
          await refreshData();
          go("subscription");
          toast("Автопродление включено");
          break;
        case "backup":
          go("backup");
          break;
        case "skip-backup":
          go("home");
          break;
        case "email-request": {
          const input = document.getElementById("backup-email");
          const email = (input && input.value || "").trim();
          if (!email) { toast("Введите email", "error"); return; }
          state.busy = true;
          await api("/miniapp/email/request", { method: "POST", body: JSON.stringify({ email }) });
          state.busy = false;
          state.emailPending = true;
          state.emailCandidate = email.toLowerCase();
          render();
          toast("Код отправлен на email");
          break;
        }
        case "email-verify": {
          const input = document.getElementById("backup-code");
          const code = (input && input.value || "").trim();
          if (!/^\d{6}$/.test(code)) { toast("Введите шестизначный код", "error"); return; }
          state.busy = true;
          const result = await api("/miniapp/email/verify", {
            method: "POST",
            body: JSON.stringify({ email: state.emailCandidate, code }),
          });
          state.busy = false;
          state.emailPending = false;
          state.emailCandidate = "";
          state.user.email = result.email;
          render();
          toast("Email привязан");
          break;
        }
        case "email-back":
          state.emailPending = false;
          state.emailCandidate = "";
          render();
          break;
        case "email-login-request": {
          const input = document.getElementById("login-email");
          const email = (input && input.value || "").trim();
          if (!email) { toast("Введите email", "error"); return; }
          state.busy = true;
          await api("/miniapp/email/login/request", { method: "POST", body: JSON.stringify({ email }) });
          state.busy = false;
          state.emailLoginPending = true;
          state.emailLoginCandidate = email.toLowerCase();
          render();
          toast("Если аккаунт найден, код отправлен");
          break;
        }
        case "email-login-verify": {
          const input = document.getElementById("login-code");
          const code = (input && input.value || "").trim();
          if (!/^\d{6}$/.test(code)) { toast("Введите шестизначный код", "error"); return; }
          state.busy = true;
          const result = await api("/miniapp/email/login/verify", {
            method: "POST",
            body: JSON.stringify({ email: state.emailLoginCandidate, code }),
          });
          state.busy = false;
          state.access = result.access_token || "";
          state.refresh = result.refresh_token || "";
          state.user = result.user || {};
          saveSession();
          state.emailLoginPending = false;
          state.emailLoginCandidate = "";
          await loadBootstrap();
          state.screen = "home";
          render();
          toast("Вход выполнен");
          break;
        }
        case "email-login-back":
          state.emailLoginPending = false;
          state.emailLoginCandidate = "";
          render();
          break;
        case "support":
          go("support");
          break;
        case "copy-device-id":
          await copyText(state.selectedDevice && state.selectedDevice.id, "ID устройства скопирован");
          break;
        default:
          break;
      }
    } catch (error) {
      state.busy = false;
      toast(error.message || "Не удалось выполнить действие", "error");
    }
  }

  function giftPendingScreen() {
    return page("Подарок",
      '<div class="tm-success"><div class="tm-success-icon">🎁</div>' +
      "<h2>Оплати<br><em>подарок</em></h2>" +
      "<p>Оплата проходит на странице провайдера. После подтверждения ты получишь код подарка.</p>" +
      '<button class="tm-button tm-button-white" data-action="gift-check">Проверить оплату</button>' +
      '<button class="tm-button tm-button-glass tm-section-gap" data-action="back">Назад</button>' +
      "</div>"
    );
  }

  async function start() {
    root.innerHTML = '<div class="tm-loading-screen"><img src="' + ASSETS + '/bymevpn-logo.png" alt="">' +
      "<strong>ByMeVPN</strong><span class=\"tm-spinner\"></span></div>";
    if (tg) {
      tg.ready();
      tg.expand();
      if (tg.setHeaderColor) tg.setHeaderColor("#000717");
      if (tg.setBackgroundColor) tg.setBackgroundColor("#000717");
    }
    readSession();
    try {
      const authenticated = await authenticate();
      if (!authenticated) {
        state.screen = "login";
        render();
        return;
      }
      await loadBootstrap();
      const params = new URLSearchParams(window.location.search);
      const pending = readPending();
      const giftParam = params.get("gift");
      if (giftParam && giftParam !== "PAID") {
        state.giftCode = giftParam;
        go("gift-redeem");
        return;
      }
      if (giftParam === "PAID" && pending.kind === "gift" && pending.invoice_id) {
        state.giftOrder = { invoice_id: pending.invoice_id, code: pending.code, days: pending.days };
        state.giftCode = pending.code || "";
        go("gift-pending");
        await checkGiftPayment();
        return;
      }
      if (params.get("card") && pending.kind === "card" && pending.invoice_id) {
        state.cardCheckInvoice = pending.invoice_id;
        state.cardLinkRequestId = pending.request_id || "";
        go("subscription");
        await checkCardPayment();
        return;
      }
      state.screen = active(state.subscription) ? "home" : "plans";
      if (state.screen === "plans") {
        state.devicesTier = Number((state.subscription && state.subscription.max_devices) || state.deviceLimit || 2);
        render();
        try {
          state.planCatalog = await api("/mobile/v2/plans?devices=" + state.devicesTier);
          render();
        } catch (_) {}
      } else {
        render();
      }
    } catch (error) {
      root.innerHTML = '<div class="tm-loading-screen"><h1>Не удалось открыть аккаунт</h1><p>' +
        esc(error.message) + '</p><button class="tm-button tm-button-white" id="tm-retry">Повторить</button></div>';
      const retry = document.getElementById("tm-retry");
      if (retry) retry.addEventListener("click", start);
    }
  }

  if (tg && tg.BackButton) tg.BackButton.onClick(goBack);
  start();
})();
