import { loadPyodide } from './runtime/pyodide.mjs';

const modules = ['sky_data', 'capital_analysis', 'capital_amounts', 'capital_fx', 'capital_coverage', 'public_query'];
const loaded = new Map();
let runtime;

async function read(url) {
  const response = await fetch(new URL(url, import.meta.url));
  if (!response.ok) throw new Error('公开版数据暂不可读');
  return new Uint8Array(await response.arrayBuffer());
}

function pythonRuntime() {
  runtime ??= (async () => {
    const indexURL = new URL('./runtime/', import.meta.url).href;
    const [python, ...sources] = await Promise.all([
      loadPyodide({ indexURL }), ...modules.map(name => read(`./python/${name}.py`)),
    ]);
    modules.forEach((name, index) => python.FS.writeFile(`/home/pyodide/${name}.py`, sources[index]));
    python.runPython('from public_query import query');
    return python;
  })().catch(error => {
    runtime = undefined;
    throw error;
  });
  return runtime;
}

function loadData(route, python) {
  if (!loaded.has(route)) {
    loaded.set(route, read(`./data/${route}.json`).then(bytes => {
      python.FS.writeFile(`/home/pyodide/${route}.json`, bytes);
    }).catch(error => {
      loaded.delete(route);
      throw error;
    }));
  }
  return loaded.get(route);
}

self.onmessage = async ({ data: { id, route, params } }) => {
  try {
    const python = await pythonRuntime();
    await loadData(route, python);
    const query = python.globals.get('query');
    try {
      self.postMessage({ id, ...JSON.parse(query(route, JSON.stringify(params))) });
    } finally {
      query.destroy();
    }
  } catch (error) {
    console.error(error);
    self.postMessage({ id, status: 503, payload: { detail: '公开版数据暂不可用，请重试' } });
  }
};
