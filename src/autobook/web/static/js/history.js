// The Undo and Redo buttons (head of Selection and Book) and their keys.

import { el, icon } from "./dom.js";
import { t } from "./i18n.js";
import * as P from "./plan.js";

let off = null;

export function historyButtons() {
  if (off) off();
  const make = (name, key, fn) => {
    const b = el("button", { class: "icon-btn history-btn", onclick: fn }, icon(name, 22));
    b.setState = label => {
      const text = label === null ? t(`${key}.none`) : label ? t(`${key}.what`, { what: label }) : t(key);
      b.disabled = label === null;
      b.title = text;
      b.setAttribute("aria-label", text);
    };
    return b;
  };
  const back = make("undo", "undo", P.undoLast), forth = make("redo", "redo", P.redoLast);
  off = P.onHistory(s => { back.setState(s.undo); forth.setState(s.redo); });
  return el("span", { class: "history-btns", role: "group", "aria-label": t("undo.group") }, back, forth);
}

// Ctrl+Z, Ctrl+Shift+Z, Ctrl+Y (⌘ on a Mac), in Selection and Book
document.addEventListener("keydown", e => {
  if (!(e.ctrlKey || e.metaKey) || e.altKey) return;
  const key = e.key.toLowerCase();
  if (key !== "z" && key !== "y") return;
  if (!/\/(selection|book)$/.test(location.hash)) return;
  if (["INPUT", "SELECT", "TEXTAREA"].includes(e.target.tagName) && e.target.type !== "range" && e.target.type !== "checkbox") return;
  if (!document.getElementById("overlay").hidden || document.querySelector(".crop-edit, .modal-back")) return;
  e.preventDefault();
  if (key === "y" || e.shiftKey) P.redoLast();
  else P.undoLast();
});
