(() => {
  "use strict";
  const tg = window.Telegram && window.Telegram.WebApp;
  const root = document.getElementById("app");
  const API = "/api/v1";
  const cacheKey = "bymevpn-miniapp-session-v1";
  const state = {
    access: "", refresh: "", user: null, subscription: null, devices: [], payments: [],
    giveaway: null, renewal: null, paymentMethodData: null, screen: "home", previous: "home", selectedDevices: 2, planCatalog: null, selectedPlan: null, giftCatalog: null, purchaseCompleted: false, paymentOrder: null, paymentRequestId: null, paymentProvider: "yookassa",
    selectedPlatform: "android", selectedClient: "happ", selectedDevice: null,
    connection: null, busy: false, error: "", notice: "", confirmDevice: null, emailPending: false, emailCandidate: "", emailLoginPending: false, emailLoginCandidate: "", giftPeriod: "1m"
  };
  const platforms = {
    android: {name:"Android", icon:"android", clients:["happ","incy"], download:"https://github.com/Happ-proxy/happ-android/releases/latest"},
    ios: {name:"iPhone / iPad", icon:"apple", clients:["happ","incy"], download:"https://apps.apple.com/us/app/happ-proxy-utility/id6504287215"},
    windows: {name:"Windows", icon:"windows", clients:["happ"], download:"https://github.com/Happ-proxy/happ-desktop/releases/latest/download/setup-Happ.x64.exe"},
    macos: {name:"macOS", icon:"apple", clients:["happ"], download:"https://github.com/Happ-proxy/happ-desktop/releases/latest/download/Happ.macOS.universal.dmg"},
    linux: {name:"Linux", icon:"linux", clients:["happ"], download:"https://github.com/Happ-proxy/happ-desktop/releases/latest"},
    appletv: {name:"Apple TV", icon:"apple", clients:["happ"], download:"https://apps.apple.com/us/app/happ-proxy-utility/id6504287215"},
    androidtv: {name:"Android TV", icon:"android", clients:["happ"], download:"https://github.com/Happ-proxy/happ-android/releases/latest"}
  };
  const clientNames = {happ:"HAPP",incy:"INCY"};
  function clientDownload(platform,client){
    if(client==="incy"&&platform==="android")return "https://play.google.com/store/apps/details?id=llc.itdev.incy";
    if(client==="incy"&&platform==="ios")return "https://apps.apple.com/us/app/incy/id6756943388";
    return (platforms[platform]||platforms.android).download;
  }
  const esc = value => String(value == null ? "" : value).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const money = (value,currency) => new Intl.NumberFormat("ru-RU").format(Number(value)||0) + " " + (currency==="RUB"?"₽":esc(currency||""));
  const date = value => {
    const n=Number(value)||0;
    if(!n)return "—";
    return new Intl.DateTimeFormat("ru-RU",{day:"numeric",month:"long",year:"numeric"}).format(new Date(n*1000));
  };
  const daysLeft = sub => {
    if (Number.isFinite(Number(sub && sub.seconds_remaining))) return Math.max(0,Math.ceil(Number(sub.seconds_remaining)/86400));
    if (sub && sub.expires_at_unix) return Math.max(0,Math.ceil((Number(sub.expires_at_unix)-Date.now()/1000)/86400));
    return null;
  };
  const active = sub => !!sub && ["active","trial","grace"].includes(sub.status);
  const icon = name => {
    const glyph={home:"⌂",devices:"▣",history:"◷",profile:"○",back:"‹",arrow:"›",shield:"◇",gift:"✧",ticket:"♧",help:"?",copy:"▢",check:"✓",trash:"×",refresh:"↻",card:"▤",mail:"✉"};
    return glyph[name]||"•";
  };
  function readSession(){
    try{
      const saved=JSON.parse(sessionStorage.getItem(cacheKey)||"{}");
      state.access=saved.access||"";state.refresh=saved.refresh||"";
    }catch(_){}
  }
  function saveSession(){
    try{sessionStorage.setItem(cacheKey,JSON.stringify({access:state.access,refresh:state.refresh}));}catch(_){}
  }
  async function rawApi(path,options){
    const opts=options||{},headers={"Accept":"application/json","Content-Type":"application/json",...(opts.headers||{})};
    if(state.access)headers.Authorization="Bearer "+state.access;
    const response=await fetch(API+path,{...opts,headers,cache:"no-store"});
    const body=await response.json().catch(()=>({}));
    if(!response.ok){const error=new Error(body.detail||"Не удалось выполнить запрос");error.status=response.status;throw error;}
    return body;
  }
  async function api(path,options,retried){
    try{return await rawApi(path,options);}
    catch(error){
      if(error.status===401&&!retried&&state.refresh&&path!=="/auth/refresh"){
        const refreshed=await fetch(API+"/auth/refresh",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({refresh:state.refresh}),cache:"no-store"});
        const data=await refreshed.json().catch(()=>({}));
        if(refreshed.ok&&data.access&&data.refresh){state.access=data.access;state.refresh=data.refresh;saveSession();return api(path,options,true);}
        state.access="";state.refresh="";saveSession();
      }
      throw error;
    }
  }
  async function authenticate(){
    if(state.access&&state.refresh){
      try{await api("/me");return true;}catch(_){}
    }
    const initData=tg&&tg.initData;
    if(!initData)return false;
    const result=await rawApi("/auth/telegram/webapp",{method:"POST",body:JSON.stringify({init_data:initData})});
    state.access=result.access_token;state.refresh=result.refresh_token;state.user=result.user;
    const tgUser=tg&&tg.initDataUnsafe&&tg.initDataUnsafe.user;
    if(tgUser&&!state.user.name)state.user.name=[tgUser.first_name,tgUser.last_name].filter(Boolean).join(" ");
    saveSession();
    return true;
  }
  async function loadBootstrap(){
    const data=await api("/miniapp/bootstrap");
    state.user=data.user&&data.user.name&&!data.user.name.startsWith("Пользователь ")?data.user:(state.user||data.user);
    state.subscription=data.subscription||{};
    state.devices=[];state.devicesLoaded=false;
    state.deviceLimit=data.device_limit||state.subscription.max_devices||0;
    state.payments=[];state.historyLoaded=false;
    state.giveaway=null;state.renewal=null;
    api("/devices").then(data=>{
      state.devices=(data.devices||data.items||[]).map(d=>({id:d.id,name:d.name||d.device_model||d.model||"Устройство",platform:d.platform||d.os||"Неизвестная система",last_seen:d.last_seen||d.last_active||"",is_current:!!d.is_current}));
      state.deviceLimit=data.device_limit||state.deviceLimit;state.devicesLoaded=true;
      if(state.screen==="home")render();
    }).catch(()=>{});
    api("/miniapp/giveaway").then(giveaway=>{
      state.giveaway=giveaway.active?giveaway.campaign:null;
      if(["home","bonus"].includes(state.screen))render();
    }).catch(()=>{});
    api("/mobile/v2/renewal").then(renewal=>{
      state.renewal=renewal;
      if(state.screen==="subscription")render();
    }).catch(()=>{});
  }
  function toast(message,type){
    let el=document.getElementById("toast");
    if(!el){el=document.createElement("div");el.id="toast";el.className="toast";el.setAttribute("role","status");document.body.appendChild(el);}
    el.textContent=message;el.dataset.type=type||"success";el.classList.add("visible");
    clearTimeout(toast.timer);toast.timer=setTimeout(()=>el.classList.remove("visible"),2600);
  }
  function askConfirm(message){
    return new Promise(resolve=>{
      if(tg&&typeof tg.showConfirm==="function")tg.showConfirm(message,confirmed=>resolve(!!confirmed));
      else resolve(window.confirm(message));
    });
  }
  function shell(content){
    const name=state.user&&state.user.name||"Аккаунт";
    return '<header class="topbar"><button class="brand" data-action="home" aria-label="ByMeVPN — главная"><img src="/app/assets/bymevpn-logo.png" alt="" width="38" height="38"><span>ByMe<span>VPN</span></span></button><button class="avatar" data-action="profile" aria-label="Профиль">'+esc((name.trim()[0]||"B").toUpperCase())+'</button></header>'+
      '<main class="content">'+content+'</main><footer class="app-footer">@ByMeVPNbot</footer>';
  }
  function page(title,body){
    return shell('<div class="page-head"><button class="back" data-action="back" aria-label="Назад">‹</button><div><h1>'+title+'</h1></div></div>'+body);
  }
  function menuItem(symbol,title,description,action,tail){
    return '<button class="menu-row" data-action="'+action+'"><span class="menu-icon">'+symbol+'</span><span class="menu-text"><strong>'+title+'</strong><small>'+description+'</small></span><span class="arrow">'+(tail||"›")+'</span></button>';
  }
  function loginScreen(){
    return '<div class="login-shell"><div class="login-brand"><img src="/app/assets/bymevpn-logo.png" alt="" width="54" height="54"><strong>ByMe<span>VPN</span></strong></div>'+
      (state.emailLoginPending?'<section class="card login-card"><span class="eyebrow">ПОДТВЕРЖДЕНИЕ EMAIL</span><h1>Проверь почту</h1><p class="muted">Если аккаунт с адресом '+esc(state.emailLoginCandidate)+' существует, на него отправлен шестизначный код.</p><input class="text-input" id="login-code" inputmode="numeric" autocomplete="one-time-code" maxlength="6" placeholder="000000"><button class="button primary full section-block" data-action="email-login-verify">Войти</button><button class="text-button full section-block" data-action="email-login-back">Изменить email</button></section>':'<section class="card login-card"><span class="eyebrow">РЕЗЕРВНЫЙ ВХОД</span><h1>Войти по email</h1><p class="muted">Введи email, который привязан к аккаунту ByMeVPN. Мы отправим код для входа.</p><input class="text-input" id="login-email" type="email" autocomplete="email" placeholder="name@example.com"><button class="button primary full section-block" data-action="email-login-request">Получить код</button></section>')+
      '<p class="login-footnote">Доступ по Telegram остаётся доступен при открытии Mini App из бота.</p></div>';
  }
  function subscriptionCard(){
    const sub=state.subscription||{},isActive=active(sub),days=daysLeft(sub);
    const status=isActive?(sub.status==="trial"?"Пробный период":"Подписка активна"):"Подписка не активна";
    return '<section class="subscription-card '+(isActive?"is-active":"")+'"><div class="card-top"><span class="status '+(isActive?"good":"off")+'"><i></i>'+status+'</span><span class="brand-mini">BYMEVPN</span></div>'+
      '<div class="subscription-title">'+(isActive?esc(sub.plan_name||"Защита включена"):"Подключи ByMeVPN")+'</div>'+
      '<div class="subscription-meta">'+(isActive?(days!==null?"Осталось "+days+" дн.":"Доступ активен")+" · до "+esc(date(sub.expires_at_unix)):"Для начала работы нужна активная подписка")+'</div>'+
      '<div class="card-actions"><button class="button primary" data-action="'+(isActive?"connect":(sub.trial_available?"trial":"plans"))+'">'+(isActive?"Подключить устройство":(sub.trial_available?"Активировать пробный период":"Выбрать тариф"))+'</button><button class="button secondary" data-action="subscription">Подписка</button></div></section>';
  }
  function home(){
    const sub=state.subscription||{};
    const deviceCount=state.devices.length;
    return shell('<div class="intro"><span class="eyebrow">ЛИЧНЫЙ КАБИНЕТ</span><h1>Твой VPN.<br>Под твоим контролем.</h1><p>Скорость. Анонимность. Честность.</p></div>'+
      subscriptionCard()+
      '<section class="section-block"><div class="section-heading"><h2>Быстрый доступ</h2></div><div class="menu-list">'+
      menuItem("▣","Мои устройства",state.devicesLoaded?deviceCount+" из "+(state.deviceLimit||"—")+" подключено":"Управление подключениями","devices")+
      menuItem("◷","История покупок","Все платежи и операции","history")+
      menuItem("♧","Мои билеты",state.giveaway?"Участие в розыгрыше":"Бонусы и приглашения","bonus")+
      menuItem("✧","Подарить подписку","Подарок для близкого человека","gift")+
      menuItem("?","Помощь и поддержка","Ответим на вопросы","support")+
      '</div></section><button class="gift-banner section-block" data-action="gift"><span><strong>Подарить VPN</strong><small>Пусть близкие будут на связи</small></span><b>✧</b></button><div class="card-actions"><button class="button secondary" data-action="support">Поддержка</button><button class="button secondary" data-action="share-bot">Поделиться</button></div><section class="section-block"><div class="section-heading"><h2>Аккаунт</h2></div><div class="menu-list">'+
      menuItem("▤","Управление подпиской","Текущий план и автопродление","subscription")+
      menuItem("✉","Резервный вход","Доступ к аккаунту по email","backup")+
      '</div></section>');
  }
  function subscription(){
    const sub=state.subscription||{},isActive=active(sub),days=daysLeft(sub);
    const activeDevices=state.devicesLoaded?state.devices.length:(sub.active_devices??"—");
    const renewal=state.renewal;
    return page("Подписка",'<section class="card"><span class="eyebrow">ТЕКУЩИЙ ПЛАН</span><h2 class="card-title">'+esc(sub.plan_name||"Нет активной подписки")+'</h2><p class="muted">'+(isActive?"Действует до "+esc(date(sub.expires_at_unix)):"Подписка не активна")+'</p><div class="info-grid"><div><small>Статус</small><strong>'+(isActive?"Активна":"Не активна")+'</strong></div><div><small>Осталось</small><strong>'+(days===null?"—":days+" дней")+'</strong></div><div><small>Устройства</small><strong>'+esc(activeDevices)+' / '+esc(sub.max_devices??state.deviceLimit??"—")+'</strong></div></div></section>'+
      '<div class="menu-list section-block">'+menuItem("↗","Сменить план","Выбор тарифа появится позже","plans")+menuItem("▤","Способ оплаты","Настройки платежей","payment-method")+'</div>'+
      '<section class="card section-block"><div class="row-between"><div><h3>Автопродление</h3><p class="muted">Управление сохранённым способом оплаты</p></div><span class="switch-label">'+(renewal&&renewal.auto_renew?"Включено":"Выключено")+'</span></div>'+
      (renewal&&renewal.auto_renew?'<button class="button danger full" data-action="cancel-renewal">Отменить подписку</button>':renewal&&renewal.can_enable?'<button class="button secondary full" data-action="enable-renewal">Включить автопродление</button>':'<p class="muted small">Нет сохранённого способа оплаты с действующим согласием на автопродление.</p>')+
      '</section><p class="muted small legal-note">Отключение автопродления не отменяет уже оплаченный период доступа.</p>');
  }
  function planPlaceholder(){
    return page("Сменить план",'<div class="empty-state"><div class="empty-symbol">↗</div><h2>Тарифы появятся здесь позже</h2><p>Текущие цены и условия в боте не меняются. Мы добавим выбор плана в Mini App отдельным обновлением.</p></div>');
  }
  function devices(){
    const rows=state.devices.map(d=>'<button class="device-row" data-action="device-detail" data-id="'+esc(d.id)+'"><span class="device-icon">▣</span><span class="device-main"><strong>'+esc(d.name||"Устройство")+'</strong><small>'+esc(d.platform||"")+' · '+esc(d.last_seen||"")+'</small></span><span class="arrow">›</span></button>').join("");
    return page("Мои устройства",'<div class="device-summary"><strong>'+state.devices.length+' / '+(state.deviceLimit||"—")+'</strong><span>устройств подключено</span></div>'+
      (state.devices.length?'<div class="device-list">'+rows+'</div>':'<div class="empty-state"><div class="empty-symbol">▣</div><h2>Пока нет устройств</h2><p>Подключи первое устройство, чтобы начать пользоваться ByMeVPN.</p><button class="button primary" data-action="connect">Подключить устройство</button></div>')+
      '<p class="muted small legal-note">Удаление устройства освободит место в лимите. Если устройство потеряно или передано другому человеку, используй блокировку через поддержку.</p>');
  }
  function deviceDetail(){
    const d=state.selectedDevice||{};
    return page("Устройство",'<section class="card device-detail"><div class="device-icon large">▣</div><h2>'+esc(d.name||"Устройство")+'</h2><p class="muted">'+esc(d.platform||"")+'</p><p class="muted small">Последняя активность: '+esc(d.last_seen||"неизвестно")+'</p>'+(d.is_current?'<span class="status good"><i></i>Это устройство</span>':'')+'</section>'+
      '<div class="menu-list section-block">'+menuItem("↻","Переподключить","Заново добавить VPN в приложение","reconnect")+
      '<button class="menu-row danger-row" data-action="remove-device"><span class="menu-icon">×</span><span class="menu-text"><strong>Убрать устройство</strong><small>Отключить и освободить место</small></span><span class="arrow">›</span></button></div>'+
      '<p class="muted small legal-note">Удалённое устройство можно подключить повторно после обновления списка устройств.</p><button class="text-button full section-block" data-action="support">Устройство потеряно или у другого человека? Написать в поддержку</button>');
  }
  function connect(){
    const options=Object.entries(platforms).map(([id,p])=>'<button class="platform-row" data-action="platform" data-platform="'+id+'"><span class="platform-icon">'+(p.icon==="apple"?"●":p.icon==="windows"?"▦":p.icon==="linux"?"⌘":"▣")+'</span><span class="menu-text"><strong>'+p.name+'</strong><small>'+(id==="appletv"||id==="androidtv"?"Приложение HAPP":"Выбрать приложение и подключить")+'</small></span><span class="arrow">›</span></button>').join("");
    return page("Выбери устройство",'<p class="muted page-intro">На каком устройстве хочешь настроить VPN?</p><div class="platform-list">'+options+'</div><div class="section-block"><button class="button secondary full" data-action="copy-picker">Скопировать ссылку подписки</button><button class="text-button full section-block" data-action="support">Другое устройство? Напиши в поддержку</button></div>');
  }
  function clientChoice(){
    const p=platforms[state.selectedPlatform]||platforms.android;
    const options=p.clients.map(id=>'<button class="choice-card" data-action="client" data-client="'+id+'"><span class="client-logo"><img src="/app/assets/'+id+'.png" alt="'+clientNames[id]+'"></span><span class="menu-text"><strong>'+clientNames[id]+'</strong><small>'+(id==="happ"?"Рекомендуем для ByMeVPN":"Альтернативный клиент")+'</small></span><span class="arrow">›</span></button>').join("");
    return page("Какое приложение установлено?",'<p class="muted page-intro">Проверь, есть ли '+p.name+' приложение на устройстве.</p><div class="choice-list">'+options+'</div><button class="button secondary full section-block" data-action="install-guide">Нет этих приложений</button>');
  }
  function installGuide(){
    const p=platforms[state.selectedPlatform]||platforms.android;
    const client=clientNames[state.selectedClient]||"HAPP";
    const tv=state.selectedPlatform==="appletv"||state.selectedPlatform==="androidtv";
    const download=clientDownload(state.selectedPlatform,state.selectedClient);
    const qr=state.connection?(state.selectedClient==="incy"?state.connection.qr_incy_svg:state.connection.qr_svg):"";
    const instructions=tv
      ? (state.selectedPlatform==="appletv"?"На Apple TV открой App Store, найди HAPP и установи приложение.":"На Android TV открой Google Play, найди HAPP и установи приложение.")
      : "Открой магазин приложений или страницу загрузки, установи "+client+" и вернись сюда.";
    const downloadButton=tv?"":'<a class="button primary full" href="'+esc(download)+'" target="_blank" rel="noopener">Скачать '+esc(client)+'</a>';
    return page("Установка "+client,'<section class="card"><div class="client-heading"><span class="client-logo"><img src="/app/assets/'+state.selectedClient+'.png" alt="'+esc(client)+'"></span><div><h2>'+esc(client)+'</h2><p class="muted">'+esc(p.name)+'</p></div></div><ol class="steps"><li>'+esc(instructions)+'</li><li>Вернись сюда после установки.</li><li>Отсканируй QR-код камерой телефона — '+esc(client)+' импортирует подписку.</li></ol>'+downloadButton+'</section>'+
      (qr?'<section class="card qr-card section-block"><span class="eyebrow">ДОБАВЬ ПОДПИСКУ</span><div class="qr-wrap">'+qr+'</div><p class="muted small">Отсканируй QR-код камерой телефона — '+esc(client)+' откроется и импортирует подписку.</p>'+(tv?"":'<button class="button primary full" data-action="open-client">Открыть '+esc(client)+'</button>')+'<button class="button secondary full section-block" data-action="copy-sub">Скопировать ссылку</button><button class="button secondary full section-block" data-action="share-connection">Поделиться в Telegram</button><button class="text-button full section-block" data-action="confirm-connected">Готово, VPN работает</button></section>':'<button class="button secondary full section-block" data-action="show-qr">Получить QR-код подключения</button>'));
  }
    function connectionSetup(){
    const data=state.connection||{};
    const tv=state.selectedPlatform==="appletv"||state.selectedPlatform==="androidtv";
    return page("Подключи VPN",'<section class="card qr-card"><span class="eyebrow">'+(tv?"ОТСКАНИРУЙ QR-КОД":"ДОБАВЛЕНИЕ ПОДПИСКИ")+'</span><h2 class="card-title">'+(tv?"Сканируй камерой телефона":"Открой "+esc(clientNames[state.selectedClient]||"HAPP")+" и добавь подписку")+'</h2>'+
      ((state.selectedClient==="incy"?data.qr_incy_svg:data.qr_svg)?'<div class="qr-wrap">'+(state.selectedClient==="incy"?data.qr_incy_svg:data.qr_svg)+'</div>':'<div class="qr-placeholder"><span class="spinner"></span></div>')+
      '<p class="muted small">'+(tv?"Открой камеру телефона, наведи на QR-код и выбери открыть в HAPP.":"Нажми кнопку ниже — "+esc(clientNames[state.selectedClient]||"HAPP")+" откроется и импортирует подписку.")+'</p>'+
      (tv?"":'<button class="button primary full" data-action="open-client">Открыть '+esc(clientNames[state.selectedClient]||"HAPP")+'</button>')+
      '<button class="button secondary full section-block" data-action="share-connection">Поделиться в Telegram</button>'+
      '<button class="button secondary full section-block" data-action="copy-sub">Скопировать ссылку вручную</button>'+
      '<button class="text-button full section-block" data-action="confirm-connected">Готово, VPN работает</button></section>'+
      '<p class="muted small legal-note">После импорта включи VPN в HAPP. Приложение не может автоматически проверить, включён ли туннель.</p>');
  }
  function success(){
    return page("Устройство подключено",'<div class="success-panel"><div class="success-mark">✓</div><h2>Настройка завершена</h2><p>Подписка добавлена. Включи VPN в '+esc(clientNames[state.selectedClient]||"HAPP")+', если ещё не сделал этого.</p><button class="button primary full" data-action="home">Готово</button></div>');
  }
  function history(){
    const items=state.payments.map(p=>'<div class="history-row"><div><strong>'+esc(p.tariff||((p.days||0)+" дней VPN"))+'</strong><small>'+esc(date(p.created))+' · '+esc(p.method||"Оплата")+'</small></div><div class="history-amount"><strong>'+money(p.amount,p.currency)+'</strong><small class="'+(p.status==="success"?"text-good":"muted")+'">'+(p.status==="success"?"Успешно":esc(p.status||"В обработке"))+'</small></div></div>').join("");
    return page("История покупок",items?'<div class="history-list">'+items+'</div>':'<div class="empty-state"><div class="empty-symbol">◷</div><h2>Покупок пока нет</h2><p>Здесь появятся операции по подписке ByMeVPN.</p></div>');
  }
  function bonus(){
    const g=state.giveaway;
    if(!g)return page("Мои билеты",'<div class="empty-state"><div class="empty-symbol">♧</div><h2>Сейчас нет активного розыгрыша</h2><p>Когда начнётся новый розыгрыш, информация и билеты появятся здесь.</p></div>');
    return page("Мои билеты",'<section class="card bonus-card"><span class="eyebrow">АКТИВНЫЙ РОЗЫГРЫШ</span><h2 class="card-title">'+esc(g.title)+'</h2><p class="muted">'+esc(g.description||"Приглашай друзей и участвуй в розыгрыше.")+'</p><div class="ticket-stats"><div><strong>'+esc(g.referral_count)+'</strong><small>приглашено</small></div><div><strong>'+esc(g.participants)+'</strong><small>участников</small></div><div><strong>'+esc(g.prize_days)+'</strong><small>дней VPN приз</small></div></div><p class="muted small">Завершение: '+esc(date(g.end_date))+'</p>'+
      (g.joined?'<div class="notice success-notice">Ты участвуешь в розыгрыше.</div>':'<button class="button primary full" data-action="join-giveaway" data-id="'+esc(g.id)+'">Участвовать</button>')+
      '<button class="button secondary full section-block" data-action="share-giveaway">Пригласить друзей</button></section>');
  }
  function gift(){
    const periods=[["1m","1 месяц"],["3m","3 месяца"],["6m","6 месяцев"],["12m","12 месяцев"]];
    return page("Подарить подписку",'<p class="muted page-intro">Выбери срок подарочной подписки. Стоимость и оформление добавим позже — текущие цены в боте не меняются.</p><div class="choice-list">'+periods.map(([code,label])=>'<button class="choice-card '+(state.giftPeriod===code?"selected":"")+'" data-action="gift-period" data-period="'+code+'"><span class="menu-text"><strong>'+label+'</strong><small>Подарочная подписка ByMeVPN</small></span><span class="arrow">'+(state.giftPeriod===code?"●":"○")+'</span></button>').join("")+'</div><button class="button primary full section-block" disabled>Перейти к оплате — скоро</button>');
  }
  function paymentMethod(){
    const method=state.paymentMethodData||{};
    const label=method.payment_method_title||"Карта не привязана";
    return page("Способ оплаты",'<section class="card"><div class="client-heading"><span class="device-icon">▤</span><div><h2>'+esc(label)+'</h2><p class="muted">'+(method.has_payment_method?"Сохранённый способ оплаты":"Нет сохранённого способа оплаты")+'</p></div></div><p class="muted small">Действующий способ оплаты и его токен защищены. Смена карты в Mini App будет добавлена вместе с каталогом тарифов. Текущие способы оплаты в боте продолжают работать без изменений.</p><button class="button secondary full section-block" disabled>Изменить карту — скоро</button></section>');
  }
    function profile(){
    return page("Мой аккаунт",'<section class="card profile-card"><div class="profile-avatar">'+esc(((state.user&&state.user.name)||"B")[0].toUpperCase())+'</div><h2>'+esc(state.user&&state.user.name||"Пользователь ByMeVPN")+'</h2><p class="muted">'+esc(state.user&&state.user.email||"Telegram-аккаунт")+'</p></section>'+
      '<div class="menu-list section-block">'+menuItem("✉","Резервный вход","Восстановление доступа по email","backup")+menuItem("?","Поддержка","Связаться с командой ByMeVPN","support")+'</div>'+
      '<button class="button danger full section-block" data-action="logout">Выйти из аккаунта</button>');
  }
  function backup(){
    const email=state.user&&state.user.email||"";
    if(email)return page("Резервный вход",'<section class="card"><span class="eyebrow">EMAIL ПРИВЯЗАН</span><h2 class="card-title">'+esc(email)+'</h2><p class="muted small">Email сохранён для резервного доступа к аккаунту.</p></section><p class="muted small legal-note">Если адрес нужно изменить, обратись в поддержку ByMeVPN.</p>');
    if(state.emailPending)return page("Подтверди email",'<section class="card"><p class="muted small">Мы отправили шестизначный код на <strong>'+esc(state.emailCandidate)+'</strong>. Код действует 5 минут.</p><input class="text-input" id="backup-code" inputmode="numeric" autocomplete="one-time-code" maxlength="6" placeholder="000000"><button class="button primary full section-block" data-action="email-verify">Подтвердить email</button><button class="text-button full section-block" data-action="email-back">Изменить адрес</button></section>');
    return page("Резервный вход",'<div class="empty-state"><div class="empty-symbol">✉</div><h2>Привяжи email</h2><p>Сможешь восстановить доступ к аккаунту, даже если Telegram временно недоступен.</p><input class="text-input" id="backup-email" type="email" autocomplete="email" placeholder="name@example.com"><button class="button primary full section-block" data-action="email-request">Получить код</button><button class="text-button full section-block" data-action="skip-backup">Пропустить</button></div>');
  }
    function support(){
    const device=state.selectedDevice;
    return page("Поддержка",'<div class="empty-state"><div class="empty-symbol">?</div><h2>Нужна помощь?</h2><p>Напиши в поддержку ByMeVPN. Приложи описание проблемы и устройство, на котором она возникла.</p>'+(device?'<p class="muted small">Устройство: '+esc(device.name)+' · ID '+esc(device.id)+'</p><button class="button secondary full" data-action="copy-device-id">Скопировать ID устройства</button>':'')+'<a class="button primary full section-block" href="https://t.me/ByMeVPNSupportBot" target="_blank" rel="noopener">Написать в поддержку</a></div>');
  }

  // Tamaev VPN reference recreation: presentation layer only; existing ByMeVPN APIs remain authoritative.
  function shell(content){
    return '<main class="tm-main">'+content+'</main><footer class="tm-footer">@ByMeVPNbot</footer>';
  }
  function page(title,body){
    const back=tg?'':'<button class="tm-back" data-action="back" aria-label="Назад">‹</button>';
    return shell('<section class="tm-page"><div class="tm-page-head">'+back+'<h1>'+title+'</h1></div>'+body+'</section>');
  }
  function tmPlural(value,one,few,many){
    const n=Math.abs(Number(value)||0)%100,unit=n%10;
    if(n>10&&n<20)return many;
    if(unit>1&&unit<5)return few;
    if(unit===1)return one;
    return many;
  }
  function menuItem(symbol,title,description,action){
    return '<button class="tm-row" data-action="'+action+'"><span class="tm-row-icon">'+symbol+'</span><span class="tm-row-copy"><strong>'+title+'</strong><small>'+description+'</small></span><span class="tm-arrow">›</span></button>';
  }
  function askConfirm(message){
    return new Promise(resolve=>{
      const old=document.getElementById("tm-confirm");if(old)old.remove();
      const wrap=document.createElement("div");wrap.id="tm-confirm";wrap.className="tm-overlay";
      wrap.innerHTML='<div class="tm-sheet"><div class="tm-grabber"></div><div class="tm-sheet-title">ПОДТВЕРЖДЕНИЕ</div><div class="tm-confirm-copy">'+esc(message)+'</div><button class="tm-button tm-button-white" data-choice="yes">Подтвердить</button><button class="tm-button tm-button-glass" data-choice="no">Отмена</button></div>';
      wrap.addEventListener("click",event=>{
        const choice=event.target.closest("[data-choice]");if(!choice&&event.target===wrap){wrap.remove();resolve(false);return;}
        if(choice){const yes=choice.dataset.choice==="yes";wrap.remove();resolve(yes);}
      });
      document.body.appendChild(wrap);
    });
  }
  function home(){
    const sub=state.subscription||{},isActive=active(sub),days=daysLeft(sub);
    const renewal=state.renewal||{};
    const status=isActive?(sub.status==="trial"?"Пробная версия":"Подписка активна"):"Подписка не активна";
    const expires=date(sub.expires_at_unix);
    const devices=state.devicesLoaded?state.devices:[];
    const deviceRows=devices.slice(0,2).map(d=>'<button class="tm-device-line" data-action="device-detail" data-id="'+esc(d.id)+'"><span>'+esc(d.name||"Устройство")+'</span><b>›</b></button>').join("");
    const devicePanel='<section class="tm-devices-panel"><div class="tm-device-caption">Устройств подключено '+(state.devicesLoaded?devices.length:"—")+' из '+esc(state.deviceLimit||sub.max_devices||"—")+'</div>'+(deviceRows||'<div class="tm-device-empty">'+(state.devicesLoaded?"Пока нет подключённых устройств":"Загружаем устройства…")+'</div>')+'<button class="tm-device-manage" data-action="devices">Все устройства <span>›</span></button></section>';
    const raffle=state.giveaway?'<button class="tm-raffle" data-action="bonus"><span class="tm-raffle-icon">✦</span><span><strong>'+esc(state.giveaway.title||"Розыгрыш")+'</strong><small>Мои билеты · '+esc(state.giveaway.referral_count||0)+'<br>Открыть розыгрыш</small></span><b>›</b></button>':'';
    return shell('<section class="tm-home">'+
      '<div class="tm-brandline">BYMEVPN</div>'+
      '<div class="tm-home-title-row"><h1 class="tm-home-title">Мой аккаунт</h1><button class="tm-refresh" data-action="home" aria-label="Обновить">⟳</button></div>'+
      '<div class="tm-account-stats"><div><strong>'+esc(status)+'</strong><small>'+(isActive?(days===null?"Доступ активен":"Осталось "+days+" "+tmPlural(days,"день","дня","дней")):"Нужна подписка")+'</small></div><i></i><div><strong>Продление</strong><small>'+(isActive?esc(expires):"Не активировано")+'</small></div></div>'+
      '<button class="tm-manage-sub" data-action="subscription"><span>♙</span> Управлять подпиской <b>›</b></button>'+
      (!isActive?(sub.trial_available?'<button class="tm-button tm-button-white" data-action="trial">Активировать пробный период</button>':'<button class="tm-button tm-button-white" data-action="plans">Выбрать тариф</button>'):'')+
      devicePanel+raffle+
      '<button class="tm-gift-banner" data-action="gift"><span>ПОДАРИТЬ<br>VPN</span><b>✧</b></button>'+
      '<div class="tm-home-actions"><button data-action="support">ⓘ Поддержка <b>›</b></button><button data-action="share-bot">↗ Поделиться <b>›</b></button></div>'+
      '<div class="tm-home-bottom">'+menuItem("✉","Резервный вход","Восстановление доступа по email","backup")+'</div>'+
    '</section>');
  }
  function subscription(){
    const sub=state.subscription||{},isActive=active(sub),days=daysLeft(sub),renewal=state.renewal||{};
    const method=state.paymentMethodData||{};
    return page("ПОДПИСКА",
      '<section class="tm-sub-section"><h2>Текущий план</h2><strong class="tm-current-plan">'+esc(sub.plan_name||(isActive?"Активная подписка":"Нет активной подписки"))+'</strong><p>'+(isActive?esc(days===null?"Доступ активен":"Осталось "+days+" "+tmPlural(days,"день","дня","дней")):"Подписка не активна")+'</p><button class="tm-glass-row" data-action="plans">◉ Сменить план <b>›</b></button></section>'+
      '<section class="tm-sub-section"><h2>Способ оплаты</h2><div class="tm-payment-method">▰ &nbsp; '+esc(method.payment_method_title||"Способ оплаты не привязан")+'</div><button class="tm-glass-row" data-action="payment-method">✎ Изменить карту <b>›</b></button></section>'+
      '<section class="tm-sub-section"><h2>Резервный вход</h2><button class="tm-glass-row" data-action="backup">⚿ Резервный вход <b>›</b></button></section>'+
      '<section class="tm-sub-section tm-sub-cancel">'+(renewal.auto_renew?'<button class="tm-glass-row tm-cancel" data-action="cancel-renewal">Отменить автопродление</button>':renewal.can_enable?'<button class="tm-glass-row" data-action="enable-renewal">Включить автопродление</button>':'<p class="tm-sub-note">Автопродление не подключено.</p>')+'</section>');
  }
  function planPlaceholder(){
    const catalog=state.planCatalog;
    const headline='<h1 class="tm-plan-headline"><em>VPN,</em> который<br>не придётся<br>менять.</h1>';
    if(!catalog)return shell('<section class="tm-page tm-plans-page">'+headline+'<p class="tm-small-lead">Все тарифы = '+state.selectedDevices+' '+tmPlural(state.selectedDevices,"устройство","устройства","устройств")+'.</p><div class="tm-loading">Загружаем актуальные тарифы…</div></section>');
    const periods=[["12m","12 месяцев"],["6m","6 месяцев"],["1m","1 месяц"]];
    const cards=periods.map(([prefix,label])=>{
      const p=(catalog.plans||[]).find(x=>String(x.code||"").startsWith(prefix+"_d"+state.selectedDevices));
      if(!p)return "";
      const months=Number(prefix.replace("m",""))||1;
      const duration=Math.max(months,Math.round(Number(p.days||months*30)/30));
      const bonus=Math.max(0,duration-months);
      return '<button class="tm-plan-card '+(state.selectedPlan&&state.selectedPlan.code===p.code?"selected":"")+'" data-action="plan-select" data-code="'+esc(p.code)+'"><span class="tm-plan-period">'+label+'</span>'+(bonus?'<span class="tm-plan-bonus">+'+bonus+' мес.</span>':'')+'<span class="tm-plan-total">'+money(p.price_rub,"RUB")+'</span><span class="tm-plan-month">'+Math.round(Number(p.price_rub||0)/duration)+' ₽ / месяц</span><span class="tm-plan-days">'+esc(p.days)+' дней доступа</span></button>';
    }).join("");
    return shell('<section class="tm-page tm-plans-page">'+headline+'<p class="tm-small-lead">Все тарифы = '+state.selectedDevices+' '+tmPlural(state.selectedDevices,"устройство","устройства","устройств")+'.</p><div class="tm-plans-brand"><span class="tm-brand-mark"><img src="/app/assets/bymevpn-logo.png" alt=""></span></div><div class="tm-device-tiers">'+[2,5,10].map(n=>'<button class="'+(state.selectedDevices===n?"active":"")+'" data-action="plan-device" data-devices="'+n+'">'+n+' '+tmPlural(n,"устройство","устройства","устройств")+'</button>').join("")+'</div><div class="tm-plan-list">'+cards+'</div><div class="tm-plan-note">Оплата за весь период. Цены загружаются из действующего каталога ByMeVPN.</div><button class="tm-button tm-button-white tm-plan-continue" data-action="plan-continue" '+(state.selectedPlan?"":"disabled")+'>'+(state.selectedPlan?"Продолжить за "+money(state.selectedPlan.price_rub,"RUB"):"Выбери период")+'</button></section>');
  }
  function payment(){
    const p=state.selectedPlan||{};
    const enabled=!!(state.planCatalog&&state.planCatalog.purchase_enabled);
    return page("ОПЛАТА",'<section class="tm-pay-sheet"><div class="tm-grabber"></div><div class="tm-pay-head"><strong>BYMEVPN</strong><span>RUB</span></div><div class="tm-pay-summary"><span>'+esc(p.name||"Подписка")+'</span><strong>'+money(p.price_rub,"RUB")+'</strong><small>'+esc(p.days||"")+' дней · '+esc(p.devices||"")+' устройств</small></div><button class="tm-pay-option" data-action="pay" data-provider="yookassa" '+(enabled&&!state.busy?"":"disabled")+'><span class="tm-pay-logo">Ю</span><span><strong>Банковская карта</strong><small>Оплата через ЮKassa</small></span><b>›</b></button><button class="tm-pay-option" data-action="pay" data-provider="crypto" '+(enabled&&!state.busy?"":"disabled")+'><span class="tm-pay-logo crypto">₿</span><span><strong>CryptoBot</strong><small>Оплата криптовалютой</small></span><b>›</b></button><p class="tm-pay-legal">Оплата в Mini App доступна только при включённом серверном разрешении. Цены и способы оплаты в боте не меняются.</p></section>');
  }
  function paymentPending(){
    const p=state.selectedPlan||{};
    return page("ОЖИДАНИЕ ОПЛАТЫ",'<div class="tm-success"><div class="tm-success-icon">◷</div><h2>Заверши оплату</h2><p>После подтверждения платежа подписка активируется автоматически.</p><button class="tm-button tm-button-white" data-action="check-payment">Проверить оплату</button><button class="tm-button tm-button-glass" data-action="back">Назад</button></div>');
  }
  function devices(){
    const rows=state.devices.map(d=>'<button class="tm-device-item" data-action="device-detail" data-id="'+esc(d.id)+'"><span class="tm-device-symbol">▣</span><span><strong>'+esc(d.name||"Устройство")+'</strong><small>'+esc(d.platform||"")+' · '+esc(d.last_seen||"")+'</small></span><b>›</b></button>').join("");
    return page("Устройства",'<div class="tm-device-count">'+state.devices.length+' <small>из '+esc(state.deviceLimit||"—")+' устройств</small></div>'+(rows?'<div class="tm-device-list">'+rows+'</div>':'<div class="tm-empty">Пока нет подключённых устройств.</div>')+'<button class="tm-button tm-button-white" data-action="connect">Подключить устройство</button>');
  }
  function deviceDetail(){
    const d=state.selectedDevice||{};
    return page("УСТРОЙСТВО",'<div class="tm-device-hero"><div class="tm-device-large">▱</div><h2>'+esc(d.name||"Устройство")+'</h2><p>Подключено '+esc(d.last_seen||"недавно")+'</p></div><button class="tm-button tm-button-white" data-action="reconnect">Переподключить</button><p class="tm-center-note">Заново добавит VPN в приложение</p><div class="tm-detail-separator"></div><button class="tm-button tm-button-remove" data-action="remove-device">Убрать устройство</button><p class="tm-center-note">VPN отключится — сможешь подключить другое устройство.</p><p class="tm-block-note">Устройство потеряно или у другого человека? <a href="https://t.me/ByMeVPNSupportBot" target="_blank" rel="noopener">Написать в поддержку</a></p>');
  }
  function connect(){
    const options=[
      ["ios","●","Apple","iPhone, iPad, Mac"],
      ["android","◈","Android","Телефоны, планшеты"],
      ["windows","▦","Windows","ПК, ноутбуки"]
    ];
    const rows=options.map(([id,ico,name,desc])=>'<button class="tm-platform" data-action="platform" data-platform="'+id+'"><span>'+ico+'</span><div><strong>'+name+'</strong><small>'+desc+'</small></div><b>›</b></button>').join("");
    return page("Выбери устройство",'<div class="tm-platform-list">'+rows+'<button class="tm-platform" data-action="tv-platforms"><span>▰</span><div><strong>ТВ</strong><small>Apple TV, Android TV</small></div><b>›</b></button></div><div class="tm-sub-link" data-action="copy-picker">'+(state.connection&&state.connection.subscription_url?esc(state.connection.subscription_url):"Скопировать ссылку подписки")+'　▢</div><p class="tm-center-note">Другое устройство — <a href="https://t.me/ByMeVPNSupportBot">напиши в поддержку →</a></p>');
  }
  function tvPlatforms(){
    return page("Выбери ТВ",'<div class="tm-platform-list"><button class="tm-platform" data-action="platform" data-platform="appletv"><span>●</span><div><strong>Apple TV</strong><small>HAPP для tvOS</small></div><b>›</b></button><button class="tm-platform" data-action="platform" data-platform="androidtv"><span>◈</span><div><strong>Android TV</strong><small>HAPP для Android TV</small></div><b>›</b></button></div>');
  }
  function clientChoice(){
    const p=platforms[state.selectedPlatform]||platforms.android;
    const options=p.clients.map(id=>'<button class="tm-choice" data-action="client" data-client="'+id+'"><span class="tm-client-logo"><img src="/app/assets/'+id+'.png" alt="'+clientNames[id]+'"></span><strong>Да, установлен '+clientNames[id]+'</strong></button>').join("");
    return page("Какое приложение установлено?",'<div class="tm-client-heading"><div class="tm-client-mark">H</div><h2>У тебя установлен<br><em>HAPP или INCY?</em></h2><p>Проверь, есть ли одно из этих приложений на устройстве.</p></div><div class="tm-choice-list">'+options+'<button class="tm-button tm-button-glass" data-action="install-guide">Нет этих приложений</button></div>');
  }
  function installGuide(){
    const p=platforms[state.selectedPlatform]||platforms.android;
    const client=clientNames[state.selectedClient]||"HAPP";
    const download=clientDownload(state.selectedPlatform,state.selectedClient);
    const tv=state.selectedPlatform==="appletv"||state.selectedPlatform==="androidtv";
    return page("Установка "+client,'<div class="tm-install-logo"><img src="/app/assets/'+state.selectedClient+'.png" alt="'+client+'"></div><h2 class="tm-big-heading">ByMeVPN работает через приложение <em>'+client+'.</em></h2><p class="tm-lead">Установи его по кнопке внизу и вернись сюда, чтобы завершить настройку.</p>'+(tv?'<p class="tm-lead">Установи HAPP на телевизор через магазин приложений.</p>':'')+'<a class="tm-button tm-button-white" href="'+esc(download)+'" target="_blank" rel="noopener">Скачать '+client+'</a><button class="tm-button tm-button-glass tm-installed" data-action="app-installed">Уже установил '+client+'</button>');
  }
  function connectionSetup(){
    const data=state.connection||{};
    const qr=state.selectedClient==="incy"?data.qr_incy_svg:data.qr_svg;
    const client=clientNames[state.selectedClient]||"HAPP";
    const tv=state.selectedPlatform==="appletv"||state.selectedPlatform==="androidtv";
    return page("Последний шаг — подключение.",'<p class="tm-lead">Нажми кнопку снизу — '+client+' откроется и добавит VPN автоматически.</p><p class="tm-lead">Тебе останется только включить VPN и дать все разрешения.</p>'+(qr?'<div class="tm-qr">'+qr+'</div>':'<div class="tm-qr tm-qr-loading">Готовим QR-код…</div>')+'<button class="tm-button tm-button-white" data-action="open-client">Подключиться</button><button class="tm-button tm-button-glass" data-action="share-connection">Поделиться в Telegram</button><button class="tm-button tm-button-glass" data-action="copy-sub">Скопировать ссылку подписки　▢</button><button class="tm-button tm-button-glass" data-action="confirm-connected">Готово, всё работает</button><p class="tm-center-note">Или нажми на поле, чтобы скопировать ключ</p><a class="tm-help-link" href="https://t.me/ByMeVPNSupportBot" target="_blank" rel="noopener">Нужна помощь?</a>');
  }
  function success(){
    if(state.purchaseCompleted)return page("ГОТОВО",'<div class="tm-success"><div class="tm-success-icon">✓</div><h2>Подписка<br><em>активирована.</em></h2><p>Выбери устройство, на котором настроить VPN. Это нужно сделать один раз — дальше всё работает само.</p><button class="tm-button tm-button-white" data-action="connect">Настроить на этом устройстве</button><button class="tm-button tm-button-glass" data-action="home">Позже</button></div>');
    return page("ГОТОВО",'<div class="tm-success"><div class="tm-success-icon">✓</div><h2>Устройство<br><em>подключено.</em></h2><p>Включи VPN на новом устройстве — теперь подписка добавлена.</p><button class="tm-button tm-button-white" data-action="home">Готово</button></div>');
  }
  function history(){
    const items=state.payments.map(p=>'<div class="tm-history-item"><strong>'+esc(date(p.created))+'</strong><span>'+esc(p.tariff||((p.days||0)+" дней"))+' — '+money(p.amount,p.currency)+'</span><small>'+esc(p.method||"Оплата")+' · '+(p.status==="success"?"Успешно":esc(p.status||"В обработке"))+'</small></div>').join("");
    return page("ПОКУПКИ",'<h2 class="tm-history-title">История</h2><div class="tm-history-label">Платежи</div>'+(items||'<p class="tm-muted">Покупок пока нет.</p>'));
  }
  function bonus(){
    const g=state.giveaway;
    if(!g)return page("МОИ БИЛЕТЫ",'<div class="tm-empty">Сейчас нет активного розыгрыша.</div>');
    return page("МОИ БИЛЕТЫ",'<section class="tm-raffle-detail"><h2>'+esc(g.title)+'</h2><p>'+esc(g.description||"Участвуй в розыгрыше ByMeVPN.")+'</p><div><strong>'+esc(g.referral_count||0)+'</strong><small>приглашено</small><strong>'+esc(g.participants||0)+'</strong><small>участников</small></div>'+(g.joined?'<p>Ты участвуешь в розыгрыше.</p>':'<button class="tm-button tm-button-white" data-action="join-giveaway" data-id="'+esc(g.id)+'">Участвовать</button>')+'<button class="tm-button tm-button-glass" data-action="share-giveaway">Пригласить друзей</button></section>');
  }
  function gift(){
    const periods=[["12m","12 месяцев"],["6m","6 месяцев"],["1m","1 месяц"]];
    const catalog=state.giftCatalog;
    const cards=periods.map(([code,label])=>{
      const p=catalog&&(catalog.plans||[]).find(x=>String(x.code||"").startsWith(code+"_d2"));
      return '<button class="tm-plan-card '+(state.giftPeriod===code?"selected":"")+'" data-action="gift-period" data-period="'+code+'"><span class="tm-plan-period">'+label+'</span><span class="tm-plan-total">'+(p?money(p.price_rub,"RUB"):"—")+'</span><span class="tm-plan-month">'+(p?esc(p.days)+" дней":"Загружаем цену")+'</span></button>';
    }).join("");
    return shell('<section class="tm-page tm-gift-page"><h1 class="tm-plan-headline">Выбери период<br><em>подарка.</em></h1><p class="tm-small-lead">Все тарифы = 2 устройства.</p><div class="tm-plan-list">'+cards+'</div><div class="tm-gift-how"><h3>Как это работает</h3><p>1. Выбери период и оплати<br>2. Получи ссылку<br>3. Отправь другу в Telegram<br>4. Билеты начислятся после активации подарка.</p></div><button class="tm-button tm-button-white" disabled>Подарить — оформление пока не подключено</button></section>');
  }
  function paymentMethod(){
    const method=state.paymentMethodData||{};
    return page("Способ оплаты",'<section class="tm-sub-section"><h2>Способ оплаты</h2><div class="tm-payment-method">'+esc(method.payment_method_title||"Карта не привязана")+'</div><p class="tm-muted">'+(method.has_payment_method?"Сохранённый способ оплаты":"Способ оплаты не сохранён")+'</p><button class="tm-button tm-button-white" disabled>Изменить карту</button></section>');
  }
  function profile(){
    return page("Мой аккаунт",'<div class="tm-profile"><div class="tm-profile-avatar">'+esc(((state.user&&state.user.name)||"B")[0].toUpperCase())+'</div><h2>'+esc(state.user&&state.user.name||"Пользователь ByMeVPN")+'</h2><p>'+esc(state.user&&state.user.email||"Telegram-аккаунт")+'</p></div><button class="tm-glass-row" data-action="backup">Резервный вход <b>›</b></button><a class="tm-button tm-button-white" href="https://t.me/ByMeVPNSupportBot" target="_blank" rel="noopener">Поддержка</a><button class="tm-button tm-button-glass" data-action="logout">Выйти из аккаунта</button>');
  }
  function backup(){
    const email=state.user&&state.user.email||"";
    if(email)return page("РЕЗЕРВНЫЙ ВХОД",'<div class="tm-reserve"><div class="tm-reserve-icon">⚿</div><h2><em>Резервный</em> вход</h2><p>Привязанный email</p><div class="tm-email-value">'+esc(email)+'</div><p class="tm-muted">Сможешь входить в аккаунт, даже когда Telegram недоступен.</p></div>');
    if(state.emailPending)return page("ПОДТВЕРЖДЕНИЕ EMAIL",'<div class="tm-reserve"><h2>Введи код</h2><p>Мы отправили код на '+esc(state.emailCandidate)+'</p><input class="tm-input" id="backup-code" inputmode="numeric" autocomplete="one-time-code" maxlength="6" placeholder="000000"><button class="tm-button tm-button-white" data-action="email-verify">Получить доступ</button><button class="tm-button tm-button-glass" data-action="email-back">Назад</button></div>');
    return page("РЕЗЕРВНЫЙ ВХОД",'<div class="tm-reserve"><div class="tm-reserve-icon">⚿</div><h2><em>Резервный</em> вход</h2><p>Привяжи email — сможешь входить и оплачивать на сайте, даже когда Telegram недоступен.</p><input class="tm-input" id="backup-email" type="email" autocomplete="email" placeholder="Введи свой E-mail"><button class="tm-button tm-button-white tm-reserve-submit" data-action="email-request">Получить код</button><button class="tm-text-link" data-action="skip-backup">Пропустить</button></div>');
  }
  function support(){
    const device=state.selectedDevice;
    return page("ПОДДЕРЖКА",'<div class="tm-reserve"><div class="tm-reserve-icon">?</div><h2>Нужна помощь?</h2><p>Напиши в поддержку ByMeVPN. Поможем с подключением и аккаунтом.</p>'+(device?'<p class="tm-muted">Устройство: '+esc(device.name)+' · ID '+esc(device.id)+'</p><button class="tm-button tm-button-glass" data-action="copy-device-id">Скопировать ID</button>':'')+'<a class="tm-button tm-button-white" href="https://t.me/ByMeVPNSupportBot" target="_blank" rel="noopener">Написать в поддержку</a></div>');
  }
  function loginScreen(){
    return '<main class="tm-main"><section class="tm-page"><div class="tm-brandline">BYMEVPN</div><div class="tm-reserve"><div class="tm-reserve-icon">⚿</div><h2><em>Резервный</em> вход</h2><p>Привяжи email — сможешь входить в аккаунт, даже когда Telegram недоступен.</p>'+(state.emailLoginPending?'<input class="tm-input" id="login-code" inputmode="numeric" autocomplete="one-time-code" maxlength="6" placeholder="Введи код из письма"><button class="tm-button tm-button-white" data-action="email-login-verify">Войти</button><button class="tm-text-link" data-action="email-login-back">Изменить email</button>':'<input class="tm-input" id="login-email" type="email" autocomplete="email" placeholder="Введи свой E-mail"><button class="tm-button tm-button-white" data-action="email-login-request">Получить код</button>')+'</div></section></main><footer class="tm-footer">@ByMeVPNbot</footer>';
  }

  function screenContent(){
    switch(state.screen){
      case "login":return loginScreen();
      case "home":return home();
      case "subscription":return subscription();
      case "plans":return planPlaceholder();
      case "devices":return devices();
      case "device-detail":return deviceDetail();
      case "connect":return connect();
      case "client-choice":return clientChoice();
      case "install-guide":return installGuide();
      case "connection":return connectionSetup();
      case "success":return success();
      case "tv-platforms":return tvPlatforms();
      case "payment":return payment();
      case "payment-pending":return paymentPending();
      case "history":return history();
      case "bonus":return bonus();
      case "gift":return gift();
      case "payment-method":return paymentMethod();
      case "profile":return profile();
      case "backup":return backup();
      case "support":return support();
      default:return home();
    }
  }
  function render(){
    root.innerHTML=screenContent();
    root.querySelectorAll("[data-action]").forEach(el=>el.addEventListener("click",onAction));
    const showBack=!["home","login"].includes(state.screen);
    if(tg&&tg.BackButton){if(showBack){tg.BackButton.show();}else{tg.BackButton.hide();}}
  }
  function go(screen){
    state.previous=state.screen;state.screen=screen;state.error="";state.notice="";render();
    if(tg&&tg.HapticFeedback)tg.HapticFeedback.selectionChanged();
  }
  function goBack(){
    const map={"device-detail":"devices","client-choice":"connect","tv-platforms":"connect","install-guide":"client-choice","connection":"install-guide","payment":"plans","payment-pending":"payment","success":"devices"};
    go(map[state.screen]||state.previous||"home");
  }
  async function refreshData(){
    await loadBootstrap();render();
  }
  async function loadDevices(){
    const data=await api("/devices");
    state.devices=(data.devices||data.items||[]).map(d=>({id:d.id,name:d.name||d.device_model||d.model||"Устройство",platform:d.platform||d.os||"Неизвестная система",last_seen:d.last_seen||d.last_active||"",is_current:!!d.is_current}));state.deviceLimit=data.device_limit||state.deviceLimit;state.devicesLoaded=true;render();
  }
  async function loadHistory(){
    const data=await api("/miniapp/history?limit=50");
    state.payments=data.items||[];state.historyLoaded=true;render();
  }
  async function loadConnection(){
    state.connection=null;go("connection");
    try{state.connection=await api("/miniapp/connection");render();}
    catch(error){toast(error.message,"error");go("connect");}
  }
  async function copyText(value,message){
    if(!value){toast("Ссылка пока недоступна","error");return;}
    try{await navigator.clipboard.writeText(value);toast(message||"Скопировано");}
    catch(_){const input=document.createElement("textarea");input.value=value;input.style.position="fixed";input.style.opacity="0";document.body.appendChild(input);input.select();const ok=document.execCommand("copy");input.remove();toast(ok?(message||"Скопировано"):"Не удалось скопировать","error");}
  }
  async function onAction(event){
    const el=event.currentTarget,action=el.dataset.action;
    if(!action)return;
    if(state.busy&&action==="pay")return;
    if(state.busy&&["cancel-renewal","enable-renewal","remove-device","join-giveaway","logout","trial"].includes(action))return;
    try{
      switch(action){
        case "home":state.screen="home";await refreshData();break;
        case "back":goBack();break;
        case "subscription":go("subscription");api("/miniapp/payment-method").then(data=>{state.paymentMethodData=data;if(state.screen==="subscription")render();}).catch(()=>{});break;
        case "plans":{
          state.selectedDevices=Number(state.subscription&&state.subscription.max_devices||state.deviceLimit||state.selectedDevices||2);
          go("plans");state.planCatalog=null;state.selectedPlan=null;render();
          try{state.planCatalog=await api("/mobile/v2/plans?devices="+state.selectedDevices);render();}
          catch(error){toast(error.message||"Не удалось загрузить тарифы","error");}
          break;
        }
        case "tv-platforms":go("tv-platforms");break;
        case "app-installed":await loadConnection();break;
        case "plan-device":{
          state.selectedDevices=Number(el.dataset.devices)||2;state.planCatalog=null;state.selectedPlan=null;render();
          state.planCatalog=await api("/mobile/v2/plans?devices="+state.selectedDevices);render();break;
        }
        case "plan-select":{
          const code=el.dataset.code;state.selectedPlan=(state.planCatalog&&state.planCatalog.plans||[]).find(p=>p.code===code)||null;
          if(!state.selectedPlan){toast("Тариф недоступен","error");return;}
          render();break;
        }
        case "plan-continue":if(state.selectedPlan)go("payment");else toast("Сначала выбери тариф","error");break;
        case "pay":{
          if(!state.selectedPlan||!state.planCatalog||!state.planCatalog.purchase_enabled){toast("Оплата в Mini App пока недоступна","error");return;}
          const provider=el.dataset.provider||"yookassa";
          if(!state.paymentRequestId||state.paymentProvider!==provider)state.paymentRequestId="miniapp_"+Date.now()+"_"+Math.random().toString(36).slice(2,12);
          const requestId=state.paymentRequestId;state.paymentProvider=provider;
          state.busy=true;render();
          const order=await api("/mobile/v2/payment/create",{method:"POST",body:JSON.stringify({plan_code:state.selectedPlan.code,request_id:requestId,provider})});
          state.busy=false;state.paymentRequestId=null;state.paymentOrder=order;go("payment-pending");
          if(tg&&tg.openLink)tg.openLink(order.payment_url);else window.location.href=order.payment_url;
          break;
        }
        case "check-payment":{
          if(!state.paymentOrder)return;
          const query="?invoice_id="+encodeURIComponent(state.paymentOrder.invoice_id)+"&provider="+encodeURIComponent(state.paymentProvider);
          const result=await api("/mobile/v2/payment/check"+query);
          if(result.status==="succeeded"||result.is_active){state.purchaseCompleted=true;await refreshData();go("success");toast("Оплата подтверждена");}
          else toast("Платёж ещё обрабатывается","error");
          break;
        }
        case "devices":go("devices");await loadDevices();break;
        case "device-detail":state.selectedDevice=state.devices.find(d=>String(d.id)===String(el.dataset.id))||null;go("device-detail");break;
        case "history":go("history");if(!state.historyLoaded)await loadHistory();break;
        case "bonus":go("bonus");break;
        case "gift":go("gift");state.giftCatalog=null;api("/mobile/v2/plans?devices=2").then(data=>{state.giftCatalog=data;if(state.screen==="gift")render();}).catch(()=>{});break;
        case "gift-period":state.giftPeriod=el.dataset.period;render();break;
        case "profile":go("profile");break;
        case "email-login-request":{
          const input=document.getElementById("login-email");const email=(input&&input.value||"").trim();
          if(!email){toast("Введите email","error");return;}
          state.busy=true;await api("/miniapp/email/login/request",{method:"POST",body:JSON.stringify({email})});state.busy=false;state.emailLoginPending=true;state.emailLoginCandidate=email.toLowerCase();render();toast("Если аккаунт найден, код отправлен");break;
        }
        case "email-login-verify":{
          const input=document.getElementById("login-code");const code=(input&&input.value||"").trim();
          if(!/^\d{6}$/.test(code)){toast("Введите шестизначный код","error");return;}
          state.busy=true;const result=await api("/miniapp/email/login/verify",{method:"POST",body:JSON.stringify({email:state.emailLoginCandidate,code})});state.busy=false;
          state.access=result.access_token;state.refresh=result.refresh_token;state.user=result.user;saveSession();state.emailLoginPending=false;state.emailLoginCandidate="";
          await loadBootstrap();state.screen="home";render();toast("Вход выполнен");break;
        }
        case "email-login-back":state.emailLoginPending=false;state.emailLoginCandidate="";render();break;
                case "backup":go("backup");break;
        case "skip-backup":go("home");break;
        case "email-request":{
          const input=document.getElementById("backup-email");const email=(input&&input.value||"").trim();
          if(!email){toast("Введите email","error");return;}
          state.busy=true;await api("/miniapp/email/request",{method:"POST",body:JSON.stringify({email})});state.busy=false;state.emailPending=true;state.emailCandidate=email.toLowerCase();render();toast("Код отправлен на email");break;
        }
        case "email-verify":{
          const input=document.getElementById("backup-code");const code=(input&&input.value||"").trim();
          if(!/^\d{6}$/.test(code)){toast("Введите шестизначный код","error");return;}
          state.busy=true;const result=await api("/miniapp/email/verify",{method:"POST",body:JSON.stringify({email:state.emailCandidate,code})});state.busy=false;state.emailPending=false;state.emailCandidate="";state.user.email=result.email;render();toast("Email привязан");break;
        }
        case "email-back":state.emailPending=false;state.emailCandidate="";render();break;
        case "payment-method":go("payment-method");state.paymentMethodData=await api("/miniapp/payment-method");render();break;
        case "support":go("support");break;
        case "copy-device-id":await copyText(state.selectedDevice&&state.selectedDevice.id,"ID устройства скопирован");break;
        case "connect":state.purchaseCompleted=false;go("connect");break;
        case "platform":state.selectedPlatform=el.dataset.platform;state.selectedClient="happ";go("client-choice");break;
        case "client":state.selectedClient=el.dataset.client;state.connection=null;go("install-guide");break;
        case "install-guide":state.connection=null;go("install-guide");break;
        case "show-qr":await loadConnection();break;
        case "open-client":
          if(state.connection){const link=state.selectedClient==="incy"?state.connection.incy_link:state.connection.happ_link;if(link)window.location.href=link;else toast("Ссылка приложения недоступна","error");}else toast("Сначала обнови данные подключения","error");
          break;
        case "copy-sub":await copyText(state.connection&&state.connection.subscription_url,"Ссылка подписки скопирована");break;
        case "copy-picker":
          if(!state.connection)state.connection=await api("/miniapp/connection");
          await copyText(state.connection.subscription_url,"Ссылка подписки скопирована");break;
        case "share-connection":
          if(!state.connection)state.connection=await api("/miniapp/connection");
          shareUrl(state.connection.connect_page_url||state.connection.subscription_url);break;
        case "trial":
          if(!(await askConfirm("Активировать доступный пробный период?")))return;
          state.busy=true;await api("/subscription/trial",{method:"POST",body:JSON.stringify({})});state.busy=false;await refreshData();toast("Пробный период активирован");break;
        case "confirm-connected":go("success");break;
        case "reconnect":await loadConnection();break;
        case "remove-device":
          if(!state.selectedDevice)return;
          if(!(await askConfirm("Отключить устройство "+(state.selectedDevice.name||"")+"? Место освободится в лимите.")))return;
          state.busy=true;await api("/devices/"+encodeURIComponent(state.selectedDevice.id),{method:"DELETE"});state.busy=false;toast("Устройство отключено");await refreshData();go("devices");break;
        case "cancel-renewal":
          if(!(await askConfirm("Отключить автопродление? Уже оплаченный доступ сохранится.")))return;
          state.busy=true;await api("/mobile/v2/renewal/cancel",{method:"POST",body:JSON.stringify({confirm:true})});state.busy=false;await refreshData();go("subscription");toast("Автопродление отключено");break;
        case "enable-renewal":
          if(!(await askConfirm("Включить автопродление для сохранённой карты?")))return;
          state.busy=true;await api("/mobile/v2/renewal/enable",{method:"POST",body:JSON.stringify({confirm:true})});state.busy=false;await refreshData();go("subscription");toast("Автопродление включено");break;
        case "join-giveaway":
          state.busy=true;await api("/miniapp/giveaway/join",{method:"POST",body:JSON.stringify({giveaway_id:Number(el.dataset.id)})});state.busy=false;
          const campaign=await api("/miniapp/giveaway");state.giveaway=campaign.active?campaign.campaign:null;go("bonus");toast("Ты участвуешь в розыгрыше");break;
        case "share-giveaway":
          if(state.giveaway&&state.giveaway.share_url)shareUrl(state.giveaway.share_url);break;
        case "share-bot":shareUrl("https://t.me/ByMeVPNbot");break;
        case "logout":
          if(!(await askConfirm("Завершить текущую сессию?")))return;
          try{await api("/auth/logout",{method:"POST"});}catch(_){}
          state.access="";state.refresh="";saveSession();state.user=null;state.subscription=null;
          if(tg&&tg.close)tg.close();else location.reload();break;
      }
    }catch(error){state.busy=false;toast(error.message||"Не удалось выполнить действие","error");}
  }
  function shareUrl(url){
    const share="https://t.me/share/url?url="+encodeURIComponent(url);
    if(tg&&tg.openTelegramLink)tg.openTelegramLink(share);
    else if(navigator.share)navigator.share({url}).catch(()=>copyText(url,"Ссылка скопирована"));
    else copyText(url,"Ссылка скопирована");
  }
  async function start(){
    root.innerHTML='<div class="loading-screen"><img src="/app/assets/bymevpn-logo.png" width="48" height="48" alt=""><strong>ByMeVPN</strong><span class="spinner"></span></div>';
    if(tg){tg.ready();tg.expand();if(tg.setHeaderColor)tg.setHeaderColor("#020b1b");if(tg.setBackgroundColor)tg.setBackgroundColor("#020b1b");}
    readSession();
    try{const authenticated=await authenticate();if(!authenticated){state.screen="login";render();return;}await loadBootstrap();state.screen="home";render();}
    catch(error){
      root.innerHTML='<div class="error-screen"><img src="/app/assets/bymevpn-logo.png" width="48" height="48" alt=""><h1>Не удалось открыть аккаунт</h1><p>'+esc(error.message)+'</p><button class="button primary full" id="retry">Повторить</button></div>';
      document.getElementById("retry").addEventListener("click",start);
    }
  }
  if(tg&&tg.BackButton)tg.BackButton.onClick(goBack);
  start();
})();