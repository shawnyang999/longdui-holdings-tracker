/*!
 * toy-adapter.js —— B站 Toy 平台开发适配小工具（无依赖、可独立引入）
 *
 * 用法：在引入 Toy SDK 之后、业务脚本之前引入本文件：
 *   <script src="//s1.hdslb.com/bfs/seed/toy/app/sdk/toy-sdk.js"></script>
 *   <script src="./toy-adapter.js"></script>
 *   <script>
 *     ToyAdapter.initSafeArea({ target: document.documentElement })
 *     // 之后布局直接用 CSS 变量：var(--toy-safe-top) / --toy-safe-right / --toy-safe-bottom / --toy-safe-left
 *   </script>
 *
 * 说明：
 * - 普通浏览器（没有 window.toy）下所有方法安全降级，不抛错。
 * - initSafeArea 会把安全区写到目标元素的四个 CSS 变量上：
 *     --toy-safe-top / --toy-safe-right / --toy-safe-bottom / --toy-safe-left
 *   Web 端没有 Toy 容器时回落到 env(safe-area-inset-*)（桌面为 0px）。
 * - 云存储封装带 307044（请求过于频繁）指数退避；业务层仍应在「结算 / 过关 / 页面隐藏」等关键节点才写。
 */
(function (global) {
  'use strict';

  var TOY_SDK_SRC = '//s1.hdslb.com/bfs/seed/toy/app/sdk/toy-sdk.js';
  var RATE_LIMIT_CODE = 307044;

  function getToy() {
    return (global && global.toy) || null;
  }

  function hasToy() {
    return !!getToy();
  }

  /** 判断当前环境是否支持某项 Toy 能力；无 SDK / 不支持 / 抛错都返回 false。 */
  function supports(ability) {
    var toy = getToy();
    if (!toy || typeof toy.isSupport !== 'function') return Promise.resolve(false);
    return Promise.resolve()
      .then(function () { return toy.isSupport(ability); })
      .then(function (ok) { return !!ok; })
      .catch(function () { return false; });
  }

  /** 某些 HTML 里没写 SDK <script> 时，可动态补加载（幂等）。 */
  function loadToySDK() {
    if (getToy()) return Promise.resolve(getToy());
    return new Promise(function (resolve) {
      if (typeof document === 'undefined') return resolve(null);
      var existing = document.querySelector('script[src*="toy-sdk.js"]');
      if (existing) {
        existing.addEventListener('load', function () { resolve(getToy()); });
        existing.addEventListener('error', function () { resolve(null); });
        return;
      }
      var s = document.createElement('script');
      s.src = TOY_SDK_SRC;
      s.onload = function () { resolve(getToy()); };
      s.onerror = function () { resolve(null); };
      document.head.appendChild(s);
    });
  }

  // ---------- 安全区 ----------

  function readCssEnvInsets() {
    var zero = { top: 0, right: 0, bottom: 0, left: 0 };
    if (typeof document === 'undefined' || !document.body) return zero;
    try {
      var probe = document.createElement('div');
      probe.style.cssText =
        'position:fixed;top:0;left:0;width:0;height:0;visibility:hidden;pointer-events:none;' +
        'padding:env(safe-area-inset-top) env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left);';
      document.body.appendChild(probe);
      var cs = global.getComputedStyle(probe);
      var out = {
        top: parseFloat(cs.paddingTop) || 0,
        right: parseFloat(cs.paddingRight) || 0,
        bottom: parseFloat(cs.paddingBottom) || 0,
        left: parseFloat(cs.paddingLeft) || 0
      };
      document.body.removeChild(probe);
      return out;
    } catch (e) {
      return zero;
    }
  }

  function applyInsets(target, insets) {
    if (!target || !target.style || !insets) return;
    var px = function (v) { return (Math.max(0, Number(v) || 0)) + 'px'; };
    target.style.setProperty('--toy-safe-top', px(insets.top));
    target.style.setProperty('--toy-safe-right', px(insets.right));
    target.style.setProperty('--toy-safe-bottom', px(insets.bottom));
    target.style.setProperty('--toy-safe-left', px(insets.left));
  }

  /**
   * 启动安全区同步：先读一次 getContainerState，之后跟随 onContainerChange 更新。
   * @param {{target?: HTMLElement, onChange?: function}} [options]
   * @returns {function} 取消监听函数
   */
  function initSafeArea(options) {
    options = options || {};
    var target = options.target || (typeof document !== 'undefined' ? document.documentElement : null);
    var toy = getToy();

    // 1) 浏览器回落值（env(safe-area-inset-*)）
    applyInsets(target, readCssEnvInsets());

    if (!toy) return function () {};

    // 2) App 内：直接读 SDK 返回的 safeArea（不要自己估）
    var off = function () {};
    if (typeof toy.onContainerChange === 'function') {
      try {
        off = toy.onContainerChange(function (state) {
          if (state && state.safeArea) applyInsets(target, state.safeArea);
          if (typeof options.onChange === 'function') {
            try { options.onChange(state); } catch (e) { /* 忽略业务回调异常 */ }
          }
        }) || function () {};
      } catch (e) { /* Web 端不支持容器能力，忽略 */ }
    } else if (typeof toy.getContainerState === 'function') {
      Promise.resolve()
        .then(function () { return toy.getContainerState(); })
        .then(function (state) { if (state && state.safeArea) applyInsets(target, state.safeArea); })
        .catch(function () {});
    }

    return typeof off === 'function' ? off : function () {};
  }

  // ---------- 限流退避 ----------

  function isRateLimited(err) {
    if (!err) return false;
    if (Number(err.code) === RATE_LIMIT_CODE) return true;
    return err.type === 'http_error' && Number(err.code) === RATE_LIMIT_CODE;
  }

  function sleep(ms) {
    return new Promise(function (resolve) { setTimeout(resolve, ms); });
  }

  /** 对命中 307044 的失败做指数退避重试；其他错误直接抛出。 */
  function withBackoff(fn, options) {
    options = options || {};
    var maxRetries = options.maxRetries == null ? 3 : options.maxRetries;
    var baseDelay = options.baseDelay == null ? 800 : options.baseDelay;
    var factor = options.factor == null ? 2 : options.factor;
    var onRetry = options.onRetry;
    var attempt = 0;

    function run() {
      return Promise.resolve()
        .then(fn)
        .catch(function (err) {
          if (!isRateLimited(err) || attempt >= maxRetries) throw err;
          var delay = baseDelay * Math.pow(factor, attempt);
          attempt += 1;
          if (typeof onRetry === 'function') {
            try { onRetry(attempt, delay, err); } catch (e) { /* ignore */ }
          }
          return sleep(delay).then(run);
        });
    }
    return run();
  }

  // ---------- 云存储（按需，关键节点才写） ----------

  function requireToy() {
    var toy = getToy();
    if (!toy) throw new Error('[ToyAdapter] window.toy 不存在：请确认已引入 toy-sdk.js 并在 Toy 环境 / 预览页运行');
    return toy;
  }

  function loadCloud(keys, options) {
    var toy = requireToy();
    return withBackoff(function () { return toy.getCloudStorage(keys); }, options);
  }

  function saveCloud(items, options) {
    var toy = requireToy();
    return withBackoff(function () { return toy.setCloudStorage(items); }, options);
  }

  function removeCloud(keys, options) {
    var toy = requireToy();
    return withBackoff(function () { return toy.removeCloudStorage(keys); }, options);
  }

  /** 读取 JSON 存档；不存在或解析失败返回 fallback。 */
  function loadJson(key, fallback) {
    return loadCloud([key]).then(function (res) {
      var raw = res && res[key];
      if (raw == null) return fallback;
      try { return JSON.parse(raw); } catch (e) { return fallback; }
    });
  }

  /** 写入 JSON 存档（value ≤1024 字节，超了会被服务端拒绝）。 */
  function saveJson(key, value, options) {
    var items = {};
    items[key] = JSON.stringify(value);
    return saveCloud(items, options);
  }

  var api = {
    TOY_SDK_SRC: TOY_SDK_SRC,
    RATE_LIMIT_CODE: RATE_LIMIT_CODE,
    getToy: getToy,
    hasToy: hasToy,
    supports: supports,
    loadToySDK: loadToySDK,
    readCssEnvInsets: readCssEnvInsets,
    applyInsets: applyInsets,
    initSafeArea: initSafeArea,
    isRateLimited: isRateLimited,
    withBackoff: withBackoff,
    loadCloud: loadCloud,
    saveCloud: saveCloud,
    removeCloud: removeCloud,
    loadJson: loadJson,
    saveJson: saveJson
  };

  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  global.ToyAdapter = api;
})(typeof window !== 'undefined' ? window : this);