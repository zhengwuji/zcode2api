/**
 * zcode2api 常驻无痕验证求解 Worker (Node.js + jsdom)
 *
 * 优势：
 * 1. 常驻进程，省去每次请求的 Node 启动与 jsdom 模块加载开销；
 * 2. 内存缓存阿里云 AliyunCaptcha.js SDK 源码（TTL 30 分钟），避免每次求解重复下载；
 * 3. 通过 stdin/stdout JSON Lines 协议与 Python 通信，单次求解后销毁独立 JSDOM 防止内存泄漏。
 */

const readline = require('readline');
const https = require('https');
const { JSDOM, VirtualConsole } = require('jsdom');

const SDK_URL = 'https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js';
const SDK_CACHE_TTL_MS = 30 * 60 * 1000;

let sdkCacheText = '';
let sdkCacheAt = 0;

function fetchText(url, timeoutMs = 10000) {
  return new Promise((resolve, reject) => {
    const req = https.get(url, { timeout: timeoutMs }, (res) => {
      if (res.statusCode >= 300 && res.statusCode < 400 && res.headers.location) {
        res.resume();
        fetchText(res.headers.location, timeoutMs).then(resolve, reject);
        return;
      }
      if (res.statusCode !== 200) {
        res.resume();
        reject(new Error(`HTTP ${res.statusCode}`));
        return;
      }
      let data = '';
      res.setEncoding('utf8');
      res.on('data', (chunk) => { data += chunk; });
      res.on('end', () => resolve(data));
    });
    req.on('error', reject);
    req.on('timeout', () => { req.destroy(new Error('SDK fetch timeout')); });
  });
}

async function getSdkSource() {
  const now = Date.now();
  if (sdkCacheText && (now - sdkCacheAt) < SDK_CACHE_TTL_MS) {
    return sdkCacheText;
  }
  try {
    const text = await fetchText(SDK_URL, 10000);
    if (text && text.length > 1000) {
      sdkCacheText = text;
      sdkCacheAt = now;
      return sdkCacheText;
    }
  } catch (_) {
    if (sdkCacheText) return sdkCacheText;
  }
  return '';
}

function waitFor(cond, timeoutMs = 12000) {
  return new Promise((resolve, reject) => {
    const start = Date.now();
    const timer = setInterval(() => {
      let ok = false;
      try { ok = Boolean(cond()); } catch (_) {}
      if (ok) {
        clearInterval(timer);
        resolve();
      } else if (Date.now() - start > timeoutMs) {
        clearInterval(timer);
        reject(new Error('wait_init_timeout'));
      }
    }, 60);
  });
}

async function solveOnce(scene, region, prefix) {
  const t0 = Date.now();
  const sdkSource = await getSdkSource();
  const vc = new VirtualConsole();

  const html = sdkSource
    ? `<!DOCTYPE html><html><head></head><body><div id="cap"></div><button id="btn"></button></body></html>`
    : `<!DOCTYPE html><html><head></head><body><div id="cap"></div><button id="btn"></button><script src="${SDK_URL}"></script></body></html>`;

  const dom = new JSDOM(html, {
    url: 'https://zcode.z.ai/',
    runScripts: 'dangerously',
    resources: 'usable',
    pretendToBeVisual: true,
    virtualConsole: vc,
    beforeParse(window) {
      window.matchMedia = () => ({
        matches: false, media: '', onchange: null,
        addListener() {}, removeListener() {},
        addEventListener() {}, removeEventListener() {},
        dispatchEvent() { return false; },
      });
      const proto = window.HTMLCanvasElement.prototype;
      proto.getContext = function (type) {
        if (/webgl/i.test(type)) {
          return {
            canvas: this,
            getParameter: () => 'Intel',
            getExtension: () => null,
            getSupportedExtensions: () => ['WEBGL_debug_renderer_info'],
            getContextAttributes: () => ({}),
            getShaderPrecisionFormat: () => ({ precision: 23, rangeMin: 127, rangeMax: 127 }),
          };
        }
        return {
          canvas: this,
          fillRect() {}, clearRect() {},
          getImageData: (x, y, w = 1, h = 1) => ({ data: new Uint8ClampedArray(w * h * 4) }),
          putImageData() {},
          createImageData: (w = 1, h = 1) => ({ data: new Uint8ClampedArray(w * h * 4) }),
          setTransform() {}, transform() {}, drawImage() {}, save() {}, restore() {},
          beginPath() {}, moveTo() {}, lineTo() {}, bezierCurveTo() {}, quadraticCurveTo() {},
          closePath() {}, clip() {}, stroke() {}, fill() {}, arc() {}, rect() {}, ellipse() {},
          translate() {}, scale() {}, rotate() {}, fillText() {}, strokeText() {},
          measureText: (t) => ({ width: ('' + t).length * 8 }),
          createLinearGradient: () => ({ addColorStop() {} }),
          createRadialGradient: () => ({ addColorStop() {} }),
          createPattern: () => ({}),
          isPointInPath: () => false,
          font: '10px sans-serif', textBaseline: 'alphabetic', textAlign: 'start',
          fillStyle: '#000', strokeStyle: '#000', globalAlpha: 1, lineWidth: 1,
          shadowBlur: 0, shadowColor: '',
        };
      };
      proto.toDataURL = () => 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==';
      proto.toBlob = (cb) => cb && cb(null);
      window.Worker = class {
        constructor() {}
        postMessage() {}
        terminate() {}
        addEventListener() {}
        removeEventListener() {}
        onmessage = null;
        onerror = null;
      };
      window.OffscreenCanvas = window.OffscreenCanvas || class {
        constructor(w, h) { this.width = w; this.height = h; }
        getContext() { return proto.getContext.call(this); }
      };
    },
  });

  try {
    const { window } = dom;
    if (sdkSource) {
      window.eval(sdkSource);
    }
    await waitFor(() => typeof window.initAliyunCaptcha === 'function', 12000);

    const param = await new Promise((resolve, reject) => {
      let settled = false;
      const timer = setTimeout(() => {
        if (!settled) {
          settled = true;
          reject(new Error('solve_timeout'));
        }
      }, 24000);

      const finish = (err, val) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        if (err) reject(err);
        else resolve(val);
      };

      try {
        window.initAliyunCaptcha({
          SceneId: scene,
          mode: 'popup',
          region,
          prefix,
          element: '#cap',
          button: '#btn',
          captchaLogoImg: '',
          showErrorTip: false,
          getInstance: (inst) => {
            try {
              (inst.startTracelessVerification || inst.show).call(inst);
            } catch (e) {
              finish(new Error('start_failed: ' + e.message));
            }
          },
          success: (p) => finish(null, p),
          fail: () => finish(new Error('captcha_fail')),
          onError: () => finish(new Error('captcha_error')),
        });
      } catch (e) {
        finish(e);
      }
    });

    return { ok: true, param, ms: Date.now() - t0 };
  } finally {
    try { dom.window.close(); } catch (_) {}
  }
}

function send(obj) {
  process.stdout.write(JSON.stringify(obj) + '\n');
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });

rl.on('line', async (line) => {
  const trimmed = (line || '').trim();
  if (!trimmed) return;
  let req;
  try {
    req = JSON.parse(trimmed);
  } catch (e) {
    return;
  }
  const id = req.id || '';
  if (req.cmd === 'ping') {
    send({ id, ok: true, pong: true, sdk_cached: Boolean(sdkCacheText) });
    return;
  }
  if (req.cmd === 'shutdown') {
    send({ id, ok: true });
    process.exit(0);
    return;
  }
  try {
    const res = await solveOnce(
      req.scene || '11xygtvd',
      req.region || 'sgp',
      req.prefix || 'no8xfe',
    );
    send({ id, ...res });
  } catch (err) {
    send({ id, ok: false, error: String(err && err.message ? err.message : err) });
  }
});

// 预加载 SDK 缓存（不阻塞就绪信号）
getSdkSource().catch(() => {});
send({ ready: true });
