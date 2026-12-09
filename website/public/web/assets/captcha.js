"use strict";
(() => {
  const states = new Map();
  let loading;
  let configuration;
  const message = (action, text) => {
    const node = document.getElementById(`captcha-${action}-status`);
    if (node) node.textContent = text;
  };

  async function load() {
    if (window.turnstile && configuration) return configuration;
    if (loading) return loading;
    loading = (async () => {
      const response = await fetch('/v1/site/captcha', {cache: 'no-store', credentials: 'same-origin'});
      if (!response.ok) throw new Error('Проверка защиты временно недоступна.');
      const config = await response.json();
      if (!config.enabled || !config.sitekey) throw new Error('Защита от спама временно недоступна. Попробуйте позже.');
      configuration = config;
      if (!window.turnstile) {
        await new Promise((resolve, reject) => {
          const script = document.createElement('script');
          script.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
          script.async = true;
          script.onload = resolve;
          script.onerror = () => { script.remove(); reject(new Error('Не удалось загрузить проверку Cloudflare. Проверьте соединение и нажмите «Обновить проверку».')); };
          document.head.append(script);
        });
      }
      return config;
    })();
    try { return await loading; }
    catch (error) { loading = undefined; throw error; }
  }

  async function ensure(action) {
    if (!['signup', 'login', 'pair'].includes(action)) return;
    const state = states.get(action) || {token: '', widget: null, pending: null};
    states.set(action, state);
    if (state.widget !== null) return;
    if (state.pending) return state.pending;
    message(action, 'Загружаем проверку от спама…');
    state.pending = (async () => {
      try {
        const config = await load();
        message(action, 'Подтвердите проверку Cloudflare ниже, затем отправьте форму.');
        state.widget = window.turnstile.render(`#captcha-${action}`, {
          sitekey: config.sitekey, action, theme: 'dark', language: 'ru', size: 'flexible',
          callback: token => { state.token = token; message(action, 'Проверка пройдена. Можно отправить форму.'); },
          'expired-callback': () => { state.token = ''; message(action, 'Проверка истекла. Обновите её перед отправкой.'); },
          'error-callback': () => { state.token = ''; message(action, 'Не удалось пройти проверку. Нажмите «Обновить проверку».'); },
        });
      } catch (error) { message(action, error.message || 'Проверка временно недоступна.'); }
      finally { state.pending = null; }
    })();
    return state.pending;
  }

  function reset(action) {
    const state = states.get(action);
    if (!state) return void ensure(action);
    state.token = '';
    message(action, 'Подтвердите проверку перед отправкой формы.');
    if (state.widget !== null && window.turnstile) window.turnstile.reset(state.widget);
    else void ensure(action);
  }

  window.cloudStorageCaptcha = {
    ensure,
    reset,
    async token(action) {
      await ensure(action);
      const token = states.get(action)?.token;
      if (!token) throw new Error('Пройдите проверку Cloudflare в форме, затем повторите отправку.');
      return token;
    },
  };
  for (const action of ['signup', 'login', 'pair']) {
    document.getElementById(`captcha-${action}-retry`)?.addEventListener('click', () => reset(action));
  }
})();
