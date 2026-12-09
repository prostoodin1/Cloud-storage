// Private service-binding gateway. No public workers.dev URL or file relay.
export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (!url.pathname.startsWith('/v2/')) return new Response('Not found', {status:404});
    const target = new URL(url.pathname + url.search, 'http://127.0.0.1:8775');
    const headers = new Headers();
    for (const name of ['authorization','origin','cookie','content-type','x-csrf-token']) {
      if (request.headers.has(name)) headers.set(name,request.headers.get(name));
    }
    try {
      return await env.AUTHORITY.fetch(new Request(target,{method:request.method,headers,
        body:['GET','HEAD'].includes(request.method)?undefined:request.body,redirect:'manual',duplex:'half'}));
    } catch {
      return Response.json({detail:'Служба аккаунтов временно недоступна. Ваши файлы остаются на сервере.'},{status:503,headers:{'Cache-Control':'no-store'}});
    }
  },
};
