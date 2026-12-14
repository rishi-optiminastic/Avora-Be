// The page side: what an element IS, and how to act on one.
//
// Injected into every page the agent's tab group visits. It does two jobs
// and deliberately no others: describe the page as a list of things that can
// be acted on, and act on one of them by reference.
//
// Refs, never coordinates. A coordinate cannot be checked by a policy engine
// - there is nothing to classify about "click 840, 212" - and it breaks on
// every layout change. A ref is a stable handle the server can reason about,
// and a stale one fails loudly instead of hitting whatever moved into that
// position.

(function () {
  if (window.__avoraAgentLoaded) return;
  window.__avoraAgentLoaded = true;

  // WeakRef so holding a ref never keeps a detached node alive; the page is
  // the employee's and the agent is a guest in it.
  let counter = 0;
  const byRef = new Map(); // ref -> WeakRef<Element>
  const byElement = new WeakMap(); // Element -> ref

  function refFor(element) {
    const existing = byElement.get(element);
    if (existing && byRef.get(existing)?.deref() === element) return existing;
    const ref = `e${++counter}`;
    byRef.set(ref, new WeakRef(element));
    byElement.set(element, ref);
    return ref;
  }

  function resolve(ref) {
    const held = byRef.get(ref);
    const element = held?.deref();
    if (!element || !element.isConnected) {
      // Loudly, not silently. Falling through to whatever now occupies that
      // position is how an agent clicks the wrong thing after a re-render.
      byRef.delete(ref);
      return null;
    }
    return element;
  }

  const ROLES = {
    a: "link",
    button: "button",
    input: "textbox",
    textarea: "textbox",
    select: "combobox",
    summary: "button",
    option: "option",
  };

  const INTERACTIVE = new Set([
    "link",
    "button",
    "textbox",
    "combobox",
    "checkbox",
    "radio",
    "menuitem",
    "tab",
  ]);

  function roleOf(element) {
    const explicit = element.getAttribute("role");
    if (explicit) return explicit;
    const tag = element.tagName.toLowerCase();
    if (tag === "input") {
      const type = (element.getAttribute("type") || "text").toLowerCase();
      if (type === "checkbox" || type === "radio") return type;
      if (type === "submit" || type === "button") return "button";
      return "textbox";
    }
    return ROLES[tag] || tag;
  }

  // The label a person would use, in the order a person would read it.
  function labelOf(element) {
    const aria = element.getAttribute("aria-label");
    if (aria) return aria.trim();
    const labelledBy = element.getAttribute("aria-labelledby");
    if (labelledBy) {
      const target = document.getElementById(labelledBy);
      if (target) return (target.textContent || "").trim();
    }
    if (element.labels?.length) return (element.labels[0].textContent || "").trim();
    const text = (element.innerText || element.value || "").trim();
    if (text) return text.slice(0, 200);
    return (element.getAttribute("placeholder") || element.getAttribute("title") || "").trim();
  }

  function visible(element) {
    const style = getComputedStyle(element);
    if (style.visibility === "hidden" || style.display === "none" || style.opacity === "0") {
      return false;
    }
    const box = element.getBoundingClientRect();
    return box.width > 0 && box.height > 0;
  }

  function isPassword(element) {
    return (
      element.tagName === "INPUT" &&
      (element.getAttribute("type") || "").toLowerCase() === "password"
    );
  }

  function submits(element) {
    if (element.tagName === "BUTTON" && (element.type || "submit") === "submit") {
      return Boolean(element.form);
    }
    return element.tagName === "INPUT" && (element.getAttribute("type") || "") === "submit";
  }

  // A page that takes a card. Reported as a SIGNAL, never as a decision: the
  // server refuses payment pages, and this only tells it what it is looking
  // at. A signal can make the answer stricter and never looser.
  function looksLikePayment() {
    if (document.querySelector('input[autocomplete*="cc-number"], input[name*="cardnumber" i]')) {
      return true;
    }
    return [...document.querySelectorAll("iframe")].some((frame) =>
      /checkout|payment|stripe|razorpay|paypal|adyen/i.test(frame.src || ""),
    );
  }

  function describe(element) {
    return {
      ref: refFor(element),
      role: roleOf(element),
      label: labelOf(element),
      password: isPassword(element),
      submits: submits(element),
      disabled: Boolean(element.disabled),
    };
  }

  function collect({ filter, ref_id, limit = 300 }) {
    const root = ref_id ? resolve(ref_id) : document.body;
    if (!root) return null;
    const out = [];
    for (const element of root.querySelectorAll("*")) {
      if (out.length >= limit) break;
      const described = describe(element);
      if (!described.label) continue;
      if (filter === "interactive" && !INTERACTIVE.has(described.role)) continue;
      if (!visible(element)) continue;
      out.push(described);
    }
    return out;
  }

  function page(target) {
    return {
      url: location.href,
      is_payment_page: looksLikePayment(),
      targets_password_field: target ? isPassword(target) : false,
      submits_form: target ? submits(target) : false,
      target_label: target ? labelOf(target) : "",
      target_role: target ? roleOf(target) : "",
    };
  }

  // Typing character by character, not by assignment: a React or Vue field
  // bound to an input event ignores a value set directly, and the agent
  // would report success on a field that stayed empty.
  function setValue(element, value) {
    const setter = Object.getOwnPropertyDescriptor(
      element.tagName === "TEXTAREA"
        ? HTMLTextAreaElement.prototype
        : HTMLInputElement.prototype,
      "value",
    )?.set;
    setter ? setter.call(element, value) : (element.value = value);
    element.dispatchEvent(new Event("input", { bubbles: true }));
    element.dispatchEvent(new Event("change", { bubbles: true }));
  }

  const ACTIONS = {
    read_page: ({ filter, ref_id }) => {
      const elements = collect({ filter, ref_id });
      if (elements === null) return { ok: false, error: "That element is no longer on the page." };
      return { ok: true, data: { url: location.href, title: document.title, elements } };
    },

    find: ({ query }) => {
      const needle = String(query || "").toLowerCase();
      const all = collect({ filter: "interactive" }) || [];
      const hit = all.filter((e) => e.label.toLowerCase().includes(needle));
      return { ok: true, data: { url: location.href, elements: hit.slice(0, 20) } };
    },

    click: ({ ref }) => {
      const element = resolve(ref);
      if (!element) return { ok: false, error: `${ref} is no longer on the page. Read it again.` };
      element.scrollIntoView({ block: "center" });
      element.click();
      return { ok: true, data: { clicked: labelOf(element) }, target: element };
    },

    type: ({ ref, text }) => {
      const element = resolve(ref);
      if (!element) return { ok: false, error: `${ref} is no longer on the page. Read it again.` };
      if (isPassword(element)) {
        // Refused HERE as well as on the server. The server cannot be sure
        // what an element is until the page says so, and by then the keys
        // would already have been typed.
        return { ok: false, refused: true, error: "The agent does not type into password fields." };
      }
      setValue(element, String(text ?? ""));
      return { ok: true, data: { typed_into: labelOf(element) }, target: element };
    },

    fill_form: ({ fields }) => {
      const done = [];
      for (const { ref, value } of fields || []) {
        const element = resolve(ref);
        if (!element) return { ok: false, error: `${ref} is no longer on the page.` };
        if (isPassword(element)) {
          return { ok: false, refused: true, error: "The agent does not type into password fields." };
        }
        setValue(element, String(value ?? ""));
        done.push(labelOf(element));
      }
      return { ok: true, data: { filled: done } };
    },
  };

  // A marker Avora can see, so the Browsers screen can say "installed"
  // instead of asking somebody to work it out. A dataset attribute rather
  // than a message: it needs no extension id, which an unpacked install does
  // not have a stable one of.
  try {
    const version = chrome.runtime.getManifest().version;
    document.documentElement.dataset.avoraAgent = version;
  } catch {
    // Not fatal: the marker is a convenience, the socket is the truth.
  }

  chrome.runtime.onMessage.addListener((message, _sender, reply) => {
    const action = ACTIONS[message?.tool];
    if (!action) {
      reply({ ok: false, error: `${message?.tool} is not something this page can do.` });
      return true;
    }
    try {
      const result = action(message.arguments || {});
      const { target, ...rest } = result;
      reply({ ...rest, page: page(target) });
    } catch (error) {
      reply({ ok: false, error: String(error?.message || error), page: page(null) });
    }
    return true;
  });
})();
