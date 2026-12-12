(() => {
  if (window.__recordFlowVersion === 1) return;
  window.__recordFlowVersion = 1;
  window.__recordFlowQueue = [];
  window.__recordFlowSnapshot = true;
  const pendingKey = "__recordFlowPendingEventsV1";
  const pausedKey = "__recordFlowCapturePausedV1";
  window.__recordFlowPausedControls = new WeakSet();
  window.__recordFlowPaused = false;
  try {
    const pending = JSON.parse(sessionStorage.getItem(pendingKey) || "[]");
    if (Array.isArray(pending)) window.__recordFlowQueue.push(...pending.slice(-500));
    sessionStorage.removeItem(pendingKey);
    window.__recordFlowPaused = sessionStorage.getItem(pausedKey) === "1";
  } catch (_) {}
  let lastScroll = 0;
  const record = (type, element, detail = {}) => {
    const node = element instanceof Element ? element : null;
    const rect = node ? node.getBoundingClientRect() : null;
    const role = node?.getAttribute("role") || "";
    const label = node?.getAttribute("aria-label") || node?.getAttribute("title") ||
      ((node?.matches("button,a,[role=button],[role=link],label") && node.innerText) || "");
    const item = {
      type,
      pageTimeMs: Date.now(),
      tag: node?.tagName?.toLowerCase() || null,
      role: role.slice(0, 48) || null,
      id: node?.id?.slice(0, 64) || null,
      classes: typeof node?.className === "string" ? node.className.split(/\s+/).slice(0, 4) : [],
      label: String(label).trim().replace(/\s+/g, " ").slice(0, 100) || null,
      x: rect ? Math.round(rect.x) : null,
      y: rect ? Math.round(rect.y) : null,
      width: rect ? Math.round(rect.width) : null,
      height: rect ? Math.round(rect.height) : null,
      detail
    };
    window.__recordFlowQueue.push(item);
    if (window.__recordFlowQueue.length > 2000) {
      window.__recordFlowQueue.splice(0, 500);
      window.__recordFlowQueue.push({type: "collector-overflow", pageTimeMs: Date.now()});
    }
  };
  const actionTarget = (target) => {
    if (!(target instanceof Element)) return null;
    return target.closest("button,a,[role=button],[role=link],input[type=button],input[type=submit],input[type=checkbox],input[type=radio],select,[role=checkbox],[role=option]");
  };
  window.addEventListener("click", event => record("click", actionTarget(event.composedPath().find(x => x instanceof Element))), true);
  window.addEventListener("input", event => {
    if (window.__recordFlowPaused && event.target instanceof Element) {
      window.__recordFlowPausedControls.add(event.target);
    }
  }, true);
  window.addEventListener("change", event => {
    const target = actionTarget(event.target) || (event.target instanceof Element ? event.target : null);
    if (window.__recordFlowPaused ||
        (target && window.__recordFlowPausedControls.has(target))) {
      if (target) window.__recordFlowPausedControls.delete(target);
      return;
    }
    if (target) record("control-change", target, {
      checked: "checked" in target ? Boolean(target.checked) : null,
      selectedIndex: target instanceof HTMLSelectElement ? target.selectedIndex : null
    });
  }, true);
  window.addEventListener("submit", event => record("form-submit", actionTarget(event.target)), true);
  window.addEventListener("scrollend", () => {
    const now = Date.now();
    if (now - lastScroll > 250) {
      lastScroll = now;
      record("scroll", null, {x: Math.round(scrollX), y: Math.round(scrollY)});
    }
  }, {capture: true, passive: true});
  window.addEventListener("popstate", () => {
    window.__recordFlowSnapshot = true;
    record("route-change", null);
  });
  window.addEventListener("hashchange", () => {
    window.__recordFlowSnapshot = true;
    record("route-change", null);
  });
  window.addEventListener("DOMContentLoaded", () => {
    window.__recordFlowSnapshot = true;
    record("document-ready", null);
  }, {once: true});
  window.addEventListener("pagehide", () => {
    try {
      sessionStorage.setItem(pausedKey, window.__recordFlowPaused ? "1" : "0");
      if (window.__recordFlowQueue.length) {
        sessionStorage.setItem(
          pendingKey,
          JSON.stringify(window.__recordFlowQueue.slice(-500))
        );
      }
    } catch (_) {}
  }, {once: true});
  const observer = new MutationObserver(records => {
    if (records.some(item => item.type === "childList" || item.type === "attributes")) {
      const dialog = document.querySelector("dialog[open],[role=dialog],[aria-modal=true]");
      if (dialog && !dialog.__recordFlowSeen) {
        dialog.__recordFlowSeen = true;
        window.__recordFlowSnapshot = true;
        record("dialog-visible", dialog);
      }
    }
  });
  observer.observe(document.documentElement, {
    subtree: true, childList: true, attributes: true,
    attributeFilter: ["open", "aria-modal"]
  });
  window.__recordFlowDrain = () => {
    const result = {
      events: window.__recordFlowQueue.splice(0, 250),
      snapshot: Boolean(window.__recordFlowSnapshot),
      href: location.href,
      title: document.title
    };
    window.__recordFlowSnapshot = false;
    return result;
  };
  window.__recordFlowStructure = () => {
    const visible = element => {
      const rect = element.getBoundingClientRect();
      const style = getComputedStyle(element);
      return rect.width > 0 && rect.height > 0 && style.visibility !== "hidden" && style.display !== "none";
    };
    const nodes = Array.from(document.querySelectorAll(
      "button,a,input,select,textarea,[role=button],[role=link],[role=dialog],[aria-modal=true]"
    )).filter(visible).slice(0, 200).map(element => {
      const rect = element.getBoundingClientRect();
      const safeLabel = element.getAttribute("aria-label") || element.getAttribute("title") ||
        ((element.matches("button,a,[role=button],[role=link]") && element.innerText) || "");
      const inputType = element.matches("input,textarea") ? (element.getAttribute("type") || "text") : null;
      const isEditable = element.matches("input,textarea,[contenteditable=true]");
      const labelAllowed = !isEditable && !/password|code|token|secret/i.test(inputType || "");
      return {
        tag: element.tagName.toLowerCase(),
        role: element.getAttribute("role"),
        type: inputType,
        id: element.id || null,
        name: element.getAttribute("name"),
        classes: typeof element.className === "string" ? element.className.split(/\s+/).slice(0, 4) : [],
        label: labelAllowed ? String(safeLabel).trim().replace(/\s+/g, " ").slice(0, 100) || null : null,
        editable: isEditable,
        x: Math.round(rect.x), y: Math.round(rect.y),
        width: Math.round(rect.width), height: Math.round(rect.height)
      };
    });
    return {
      url: location.href,
      title: document.title,
      viewport: {width: innerWidth, height: innerHeight, scrollX, scrollY},
      elements: nodes,
      truncated: document.querySelectorAll(
        "button,a,input,select,textarea,[role=button],[role=link],[role=dialog],[aria-modal=true]"
      ).length > nodes.length
    };
  };
})();
