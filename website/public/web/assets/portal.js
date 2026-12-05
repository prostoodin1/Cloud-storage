"use strict";
let portalServer=null;
const oldLoginView=loginView;
loginView=function(){oldLoginView();$("home").hidden=false;$("server-access").hidden=true;$("login").hidden=true;$("signup").hidden=true;$("account-panel").hidden=true;$("account-open").hidden=true;$("files-open").hidden=true;if(location.hash==="#register")void showSignup();else if(location.hash==="#login")void showLogin();else if(location.hash==="#server")void showAccess();};
function showPortalPanel(id){for(const name of ["home","server-access","login","signup","workspace","account-panel"])$(name).hidden=name!==id;}
function registrationHelp(row){
 if(!row.online)return "Сервер сейчас не отвечает. Попробуйте позже или свяжитесь с владельцем.";
 if(row.registration==="upgrade-required")return "Вход в существующий аккаунт доступен. Для создания новых аккаунтов владельцу нужно обновить сервер до b14.";
 if(row.registration!=="open")return "Это закрытый сервер. Если аккаунт уже есть — войдите. Для нового доступа попросите владельца выдать аккаунт или код подключения.";
 if(row.storage_ready===false)return "Регистрация открыта, но запись файлов пока недоступна. Владельцу нужно проверить хранилище.";
 return "Можно создать аккаунт на этом сервере."+(row.quota_gib==null?"":" Ваш лимит: "+row.quota_gib+" ГиБ.");
}
function renderAccess(){
 if(!portalServer)return;
 $("access-name").textContent=portalServer.name;$("access-address").textContent=portalServer.url;
 $("access-state").textContent=portalServer.online?"● Сервер в сети · "+(portalServer.registration==="open"?"Открытая регистрация":"Вход для участников"):"○ Сервер не отвечает";
 $("access-help").textContent=registrationHelp(portalServer);
 $("access-login").disabled=!portalServer.online;
 $("access-register").hidden=portalServer.registration!=="open";
 $("access-register").disabled=!portalServer.online||portalServer.storage_ready===false;
 $("access-invite").hidden=!portalServer.online||portalServer.registration!=="invitation";
 $("login-register").hidden=portalServer.registration!=="open"||portalServer.storage_ready===false;
 $("login-server").textContent=portalServer.name+" · "+portalServer.url;
 $("login-button").disabled=!portalServer.online;
 $("signup-server").textContent=portalServer.name+" · "+portalServer.url;
 $("signup-submit").disabled=!portalServer.online||portalServer.registration!=="open"||portalServer.storage_ready===false;
}
async function ensureSelected(){
 if(!portalServer){const data=await(await api("/v1/site/servers")).json();portalServer=data.servers.find(row=>new URL(row.url).origin===location.origin);}
 if(!portalServer)throw Error("Сначала выберите сервер в списке.");
 renderAccess();
}
async function showAccess(){try{await ensureSelected();showPortalPanel("server-access");history.replaceState(null,"",location.pathname+"#server");status("");}catch(e){showPortalPanel("home");status(e.message,true);}}
async function showLogin(){
 try{await ensureSelected();if(!portalServer.online)return showAccess();showPortalPanel("login");history.replaceState(null,"",location.pathname+"#login");void window.cloudStorageCaptcha.ensure("login");$("username").focus();}catch(e){showPortalPanel("home");status(e.message,true);}
}
async function showSignup(){
 $("signup-submit").disabled=true;
 try{await ensureSelected();if(!portalServer.online||portalServer.registration!=="open"||portalServer.storage_ready===false)return showAccess();showPortalPanel("signup");history.replaceState(null,"",location.pathname+"#register");void window.cloudStorageCaptcha.ensure("signup");$("signup-username").focus();}catch(e){showPortalPanel("home");status(e.message,true);}
}
let serverRefreshPending=false;
async function portalServers(){
 if(serverRefreshPending)return;serverRefreshPending=true;
 try{
 const response=await(await api("/v1/site/servers")).json();
 const host=$("public-servers");host.replaceChildren();
 if(portalServer){const latest=response.servers.find(row=>row.url===portalServer.url);if(latest){portalServer=latest;renderAccess();}}
 const ready=row=>row.online&&row.registration==="open"&&row.storage_ready===true;
 $("servers-advice").textContent="Выберите сервер. На следующем экране — вход или регистрация.";
 $("servers-freshness").textContent="Обновлено: "+new Date(response.checked_at||Date.now()).toLocaleTimeString()+" · проверяем каждые 20 секунд";
 for(const row of response.servers){
 const card=document.createElement("div");card.className="server-row";card.setAttribute("role","listitem");
 const name=document.createElement("strong");name.textContent=row.name+(ready(row)?" · Готов к регистрации":"");
 const info=document.createElement("small");
 const online=row.online?"● В сети":"○ Не в сети / нет ответа";
 const registration={open:"Регистрация открыта",invitation:"Регистрация по приглашению","upgrade-required":"Регистрация требует обновления сервера до b14",unavailable:"Регистрация недоступна"}[row.registration]||"Регистрация закрыта";
 info.textContent=online+" · "+registration+" · "+(row.quota_gib==null?"Лимит не сообщён":row.quota_gib+" ГиБ на аккаунт")+" · "+(row.storage_ready===true?"Хранилище готово":row.storage_ready===false?"Запись недоступна: владельцу нужно проверить диски":"Готовность записи не подтверждена")+" · "+(row.status_source==="heartbeat"?"Статус по последнему сигналу каталога":"Доступность проверена запросом к серверу");
 const address=document.createElement("small");address.textContent=row.url;
 const summary=document.createElement("small");summary.textContent=online+" · "+registration;
 const details=document.createElement("details"),label=document.createElement("summary");label.textContent="Объём и состояние хранилища";details.append(label,info);card.append(name,address,summary,details);
 const b=document.createElement("button");b.textContent="Выбрать сервер";b.className="primary";
 b.onclick=()=>void run(async()=>{const destination=new URL(row.url);if((destination.protocol!=="https:"&&destination.origin!==location.origin)||destination.username||destination.password)throw Error("Некорректный адрес сервера");if(destination.origin===location.origin){portalServer=row;await showAccess();}else{destination.hash="server";location.assign(destination.href);}});card.append(b);
 host.append(card);

 }
 }catch(e){$("servers-freshness").textContent="Не удалось обновить статус. Данные ниже могут быть устаревшими.";for(const b of $("public-servers").querySelectorAll("button"))b.disabled=true;if(portalServer){portalServer={...portalServer,online:false};renderAccess();}}
 finally{serverRefreshPending=false;}
}
setInterval(()=>{if(!document.hidden)void portalServers();},20000);
document.addEventListener("visibilitychange",()=>{if(!document.hidden)void portalServers();});
$("files-open").onclick=()=>void run(loadSpaces);$("menu-home").onclick=()=>showPortalPanel("home");$("login-back").onclick=()=>void showAccess();$("signup-back").onclick=()=>void showAccess();$("reload-servers").onclick=()=>void run(portalServers);
$("access-back").onclick=()=>{showPortalPanel("home");history.replaceState(null,"",location.pathname+"#servers");$("servers").scrollIntoView();};
$("access-login").onclick=()=>void showLogin();$("access-register").onclick=()=>void showSignup();
$("login-register").onclick=()=>void showSignup();$("signup-login").onclick=()=>void showLogin();
$("access-invite").onclick=async()=>{await showLogin();$("pair-form").closest("details").open=true;$("code").focus();};
$("signup-form").onsubmit=event=>{event.preventDefault();void run(async()=>{if($("signup-password").value!==$("signup-repeat").value)throw Error("Пароли не совпадают");$("signup-submit").disabled=true;try{const result=await(await json("/v1/web/signup","POST",{username:$("signup-username").value.trim(),password:$("signup-password").value})).json();history.replaceState(null,"",location.pathname+"#login");$("username").value=result.username;$("signup-password").value=$("signup-repeat").value="";await showLogin();status("Аккаунт создан. Введите пароль, чтобы открыть свои файлы.");}finally{$("signup-submit").disabled=false;}});};
const originalLoadSpaces=loadSpaces;loadSpaces=async function(){await originalLoadSpaces();$("home").hidden=$("server-access").hidden=$("signup").hidden=$("account-panel").hidden=true;$("account-open").hidden=false;$("files-open").hidden=false;};
$("account-open").onclick=()=>void run(async()=>{const data=await(await api("/v1/web/account")).json();$("account-login").value=data.username;$("account-summary").textContent="@"+data.username+" · личное пространство "+(data.quota_bytes==null?"лимит пока недоступен":bytes(data.quota_bytes));$("account-servers").replaceChildren();for(const server of data.servers){const row=document.createElement("p");row.textContent=server.name+" · доступ есть";$("account-servers").append(row);}showPortalPanel("account-panel");});
$("account-back").onclick=()=>showPortalPanel("workspace");
$("account-form").onsubmit=event=>{event.preventDefault();void run(async()=>{const next=$("account-next").value;if(next!==$("account-repeat").value)throw Error("Пароли не совпадают");const body={username:$("account-login").value.trim(),password:$("account-current").value};if(next)body.new_password=next;const result=await(await json("/v1/web/account","PATCH",body)).json();$("account-current").value=$("account-next").value=$("account-repeat").value="";$("username").value=result.username;history.replaceState(null,"",location.pathname+"#login");loginView();showLogin();status("Данные изменены. Войдите с новым логином и паролем.");});};
window.addEventListener("pageshow",()=>{void run(portalServers);if(location.hash==="#register")void showSignup();else if(location.hash==="#login")void showLogin();else if(location.hash==="#server")void showAccess();});

$("pair-form").closest("details").addEventListener("toggle",event=>{if(event.target.open)void window.cloudStorageCaptcha.ensure("pair");});
