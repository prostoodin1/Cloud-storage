"use strict";
let portalServer=null;
const oldLoginView=loginView;
loginView=function(){oldLoginView();$("home").hidden=false;$("login").hidden=true;$("signup").hidden=true;$("account-panel").hidden=true;$("account-open").hidden=true;$("files-open").hidden=true;if(location.hash==="#register")void showSignup();else if(location.hash==="#login")showLogin();};
function showPortalPanel(id){for(const name of ["home","login","signup","workspace","account-panel"])$(name).hidden=name!==id;}
function showLogin(){showPortalPanel("login");void window.cloudStorageCaptcha.ensure("login");$("username").focus();}
async function showSignup(){showPortalPanel("signup");void window.cloudStorageCaptcha.ensure("signup");try{portalServer=await(await api("/v1/portal/server")).json();$("signup-server").textContent=portalServer.name+" · лимит "+(portalServer.quota_gib==null?"доступна после обновления сервера":portalServer.quota_gib+" ГБ");$("signup-submit").disabled=portalServer.registration!=="open"||portalServer.storage_ready===false;if(portalServer.registration!=="open")status(portalServer.registration==="upgrade-required"?"Сайт готов. Для создания аккаунта владелец должен установить Server b14.":"Регистрация закрыта. Попросите приглашение владельца.",true);}catch(e){status(e.message,true);}}
let serverRefreshPending=false;
async function portalServers(){
 if(serverRefreshPending)return;serverRefreshPending=true;
 try{
 const response=await(await api("/v1/site/servers")).json();
 const host=$("public-servers");host.replaceChildren();
 const ready=row=>row.online&&row.registration==="open"&&row.storage_ready===true;
 $("servers-advice").textContent=response.servers.some(ready)?"Готовые серверы отмечены ниже. Перед регистрацией проверьте владельца и адрес.":"Сейчас нет сервера с подтверждённой готовностью к регистрации и записи. В существующий аккаунт можно войти на доступном сервере.";
 $("servers-freshness").textContent="Обновлено: "+new Date(response.checked_at||Date.now()).toLocaleTimeString()+" · проверяем каждые 20 секунд";
 for(const row of response.servers){
 const card=document.createElement("div");card.className="server-row";card.setAttribute("role","listitem");
 const name=document.createElement("strong");name.textContent=row.name+(ready(row)?" · Готов к регистрации":"");
 const info=document.createElement("small");
 const online=row.online?"● В сети":"○ Не в сети / нет ответа";
 const registration={open:"Регистрация открыта",invitation:"Регистрация по приглашению","upgrade-required":"Регистрация требует обновления сервера до b14",unavailable:"Регистрация недоступна"}[row.registration]||"Регистрация закрыта";
 info.textContent=online+" · "+registration+" · "+(row.quota_gib==null?"Лимит не сообщён":row.quota_gib+" ГиБ на аккаунт")+" · "+(row.storage_ready===true?"Хранилище готово":row.storage_ready===false?"Запись недоступна: владельцу нужно проверить диски":"Готовность записи не подтверждена")+" · "+(row.status_source==="heartbeat"?"Статус по последнему сигналу каталога":"Доступность проверена запросом к серверу");
 const address=document.createElement("small");address.textContent=row.url;card.append(name,address,info);
 for(const [label,hash] of [["Войти","login"],["Создать аккаунт","register"]]){
 const b=document.createElement("button");b.textContent=label;b.disabled=!row.online||(hash==="register"&&(row.registration!=="open"||row.storage_ready===false));
 b.onclick=()=>{const destination=new URL(row.url);if(destination.protocol!=="https:"||destination.username||destination.password)throw Error("Некорректный адрес сервера");if(destination.origin===location.origin){if(hash==="login")showLogin();else void showSignup();}else{destination.hash=hash;location.assign(destination.href);}};card.append(b);
 }host.append(card);
 }
 }catch(e){$("servers-freshness").textContent="Не удалось обновить статус. Данные ниже могут быть устаревшими.";for(const b of $("public-servers").querySelectorAll("button"))b.disabled=true;}
 finally{serverRefreshPending=false;}
}
setInterval(()=>{if(!document.hidden)void portalServers();},20000);
document.addEventListener("visibilitychange",()=>{if(!document.hidden)void portalServers();});
$("files-open").onclick=()=>void run(loadSpaces);$("menu-home").onclick=()=>showPortalPanel("home");$("login-back").onclick=()=>showPortalPanel("home");$("signup-back").onclick=()=>showPortalPanel("home");$("home-login").onclick=showLogin;$("home-register").onclick=()=>void showSignup();$("reload-servers").onclick=()=>void run(portalServers);
$("signup-form").onsubmit=event=>{event.preventDefault();void run(async()=>{if($("signup-password").value!==$("signup-repeat").value)throw Error("Пароли не совпадают");$("signup-submit").disabled=true;try{const result=await(await json("/v1/web/signup","POST",{username:$("signup-username").value.trim(),password:$("signup-password").value})).json();history.replaceState(null,"",location.pathname+"#login");$("username").value=result.username;$("signup-password").value=$("signup-repeat").value="";showLogin();status(result.message);}finally{$("signup-submit").disabled=false;}});};
const originalLoadSpaces=loadSpaces;loadSpaces=async function(){await originalLoadSpaces();$("home").hidden=$("signup").hidden=$("account-panel").hidden=true;$("account-open").hidden=false;$("files-open").hidden=false;};
$("account-open").onclick=()=>void run(async()=>{const data=await(await api("/v1/web/account")).json();$("account-login").value=data.username;$("account-summary").textContent="@"+data.username+" · личное пространство "+(data.quota_bytes==null?"лимит пока недоступен":bytes(data.quota_bytes));$("account-servers").replaceChildren();for(const server of data.servers){const row=document.createElement("p");row.textContent=server.name+" · доступ есть";$("account-servers").append(row);}showPortalPanel("account-panel");});
$("account-back").onclick=()=>showPortalPanel("workspace");
$("account-form").onsubmit=event=>{event.preventDefault();void run(async()=>{const next=$("account-next").value;if(next!==$("account-repeat").value)throw Error("Пароли не совпадают");const body={username:$("account-login").value.trim(),password:$("account-current").value};if(next)body.new_password=next;const result=await(await json("/v1/web/account","PATCH",body)).json();$("account-current").value=$("account-next").value=$("account-repeat").value="";$("username").value=result.username;history.replaceState(null,"",location.pathname+"#login");loginView();showLogin();status("Данные изменены. Войдите с новым логином и паролем.");});};
window.addEventListener("pageshow",()=>{void run(portalServers);if(location.hash==="#register")void showSignup();else if(location.hash==="#login")showLogin();});

$("pair-form").closest("details").addEventListener("toggle",event=>{if(event.target.open)void window.cloudStorageCaptcha.ensure("pair");});
