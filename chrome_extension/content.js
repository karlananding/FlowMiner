// FlowMiner Local Bridge - content script.
// Captures what the user interacts with (never what they type):
//   * click targets: button / a / input / [role] -> label + role
//   * copy events: selected text (never from password fields)
//   * form submits: field NAMES only, no values
// Everything is relayed to background.js, which posts to 127.0.0.1:18923.
(() => {
  const CLICKABLE = "button, a, input, select, textarea, summary, label, [role=button], [role=link], [role=tab], [role=menuitem], [role=checkbox], [role=option]";
  const MAX_TEXT = 4000;

  function send(event) {
    try {
      chrome.runtime.sendMessage({ __flowminer: true, ...event });
    } catch (_e) {
      // Extension reloaded; ignore.
    }
  }

  function clean(s, n = 160) {
    return (s || "").replace(/\s+/g, " ").trim().slice(0, n);
  }

  function labelFor(el) {
    if (!el) return "";
    const aria = el.getAttribute("aria-label");
    if (aria) return clean(aria);
    const labelledby = el.getAttribute("aria-labelledby");
    if (labelledby) {
      const ref = document.getElementById(labelledby.split(" ")[0]);
      if (ref) return clean(ref.innerText);
    }
    if (el.id) {
      const lab = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (lab) return clean(lab.innerText);
    }
    if (el.tagName === "INPUT") {
      const t = (el.type || "").toLowerCase();
      if (["button", "submit", "reset"].includes(t)) return clean(el.value);
      return clean(el.placeholder || el.name || el.title);
    }
    return clean(el.innerText || el.title || el.alt || el.name);
  }

  function isPassword(el) {
    return !!el && el.tagName === "INPUT" && (el.type || "").toLowerCase() === "password";
  }

  document.addEventListener(
    "click",
    (e) => {
      const el = e.target && e.target.closest ? e.target.closest(CLICKABLE) : null;
      if (!el) return;
      const tag = el.tagName.toLowerCase();
      const role = el.getAttribute("role") || tag;
      send({
        event_type: "CHROME_CLICK",
        element_name: isPassword(el) ? "" : labelFor(el),
        control_type: role,
        tag,
        role,
        input_type: tag === "input" ? (el.type || "text").toLowerCase() : undefined,
        is_password: isPassword(el),
        text: tag === "a" && el.href ? clean(el.href, 300) : undefined,
      });
    },
    { capture: true, passive: true }
  );

  document.addEventListener(
    "copy",
    () => {
      const active = document.activeElement;
      if (isPassword(active)) {
        send({ event_type: "CHROME_COPY", is_password: true, input_type: "password", text: "" });
        return;
      }
      let text = "";
      if (active && (active.tagName === "TEXTAREA" || active.tagName === "INPUT")) {
        text = active.value.substring(active.selectionStart || 0, active.selectionEnd || 0);
      } else {
        text = String(window.getSelection() || "");
      }
      if (!text) return;
      send({ event_type: "CHROME_COPY", text: text.slice(0, MAX_TEXT), element_name: labelFor(active) });
    },
    { capture: true, passive: true }
  );

  document.addEventListener(
    "submit",
    (e) => {
      const form = e.target;
      if (!form || !form.elements) return;
      const fields = [];
      let hasPassword = false;
      for (const f of form.elements) {
        if (isPassword(f)) hasPassword = true;
        const name = f.name || f.id || f.getAttribute("aria-label");
        if (name && f.type !== "hidden") fields.push(name);
      }
      send({
        event_type: "CHROME_FORM_SUBMIT",
        element_name: labelFor(form) || clean(form.getAttribute("action") || "", 120),
        text: fields.slice(0, 30).join(", "),
        form_fields: fields.slice(0, 30),
        is_password: hasPassword,
      });
    },
    { capture: true, passive: true }
  );
})();
