let worker;
let nextId = 0;
const pending = new Map();

function dataFile(path) {
  return new URL(`./data/${path}`, import.meta.url);
}

function getWorker() {
  if (worker) return worker;
  worker = new Worker(new URL('./public-worker.js', import.meta.url), { type: 'module' });
  worker.onmessage = ({ data }) => {
    const request = pending.get(data.id);
    if (!request) return;
    request.finish();
    request.resolve(Response.json(data.payload, { status: data.status }));
  };
  worker.onerror = () => {
    for (const request of pending.values()) {
      request.finish();
      request.reject(new Error('公开版数据计算暂不可用'));
    }
    worker.terminate();
    worker = undefined;
  };
  return worker;
}

export function publicFetch(path, { signal, cache } = {}) {
  const url = new URL(path, location.href);
  const company = /^\/api\/sky\/companies\/(\d+)$/.exec(url.pathname);
  if (company) return fetch(dataFile(`companies/${company[1]}.json`), { signal, cache });
  if (url.pathname === '/api/capital/coverage') return fetch(dataFile('coverage.json'), { signal, cache });
  const route = { '/api/sky': 'graph', '/api/capital': 'analysis' }[url.pathname];
  if (!route) return Promise.resolve(Response.json({ detail: '页面不可用' }, { status: 404 }));
  return new Promise((resolve, reject) => {
    signal?.throwIfAborted();
    const active = getWorker();
    const id = ++nextId;
    const onAbort = () => {
      finish();
      reject(signal.reason);
    };
    function finish() {
      pending.delete(id);
      signal?.removeEventListener('abort', onAbort);
    }
    pending.set(id, { resolve, reject, finish });
    signal?.addEventListener('abort', onAbort, { once: true });
    active.postMessage({ id, route, params: Object.fromEntries(url.searchParams) });
  });
}
