// What can be done with a whole book on the shelf: another name, a copy, delete it, bring it back.

import { G, Stopped, api, bookApi, bookUrl, poll, shownName } from "./api.js";
import { el, icon, popup, toast } from "./dom.js";
import { date, num, t } from "./i18n.js";
import { stopButton } from "./stop.js";

const redraw = () => window.dispatchEvent(new HashChangeEvent("hashchange"));

// The ⋯ button of a book
export function shelfMenu(b) {
  const btn = el("button", { class: "icon-btn quiet book-more", "aria-label": t("shelf.more", { name: shownName(b) }),
    "aria-haspopup": "menu", onclick: e => {
      e.stopPropagation();
      popup(btn, b.job ? [{ note: t("shelf.busy") }] : [
        ["planned", "exported", "printed"].includes(b.state) && { icon: "plus", label: t("add.menu"), href: bookUrl(b.name, "add") },
        b.state !== "damaged" && { icon: "pencil", label: t("rename.menu"), onclick: () => renameDialog(b) },
        !["damaged", "new"].includes(b.state) && { icon: "copy", label: t("copy.menu"), onclick: () => copyDialog(b) },
        { icon: "trash", label: t("delete.menu"), danger: true, onclick: () => deleteDialog(b) },
      ]);
    } }, icon("more", 22));
  return btn;
}

// A dialog with a main button. go(say, stop) does the work and answers true when the dialog can close;
// while it runs nothing can be pressed but "Cancel", if a job is given that button (stop). Without go there is
// only "Close".
function dialog({ title, body, button, danger = false, cls = "", go }) {
  document.querySelector(".modal-back")?.remove();
  let busy = false;
  const from = document.activeElement;
  const msg = el("p", { class: "key-msg", role: "status" });
  const close = () => {
    if (busy) return;
    document.removeEventListener("keydown", keys);
    back.remove();
    if (from?.isConnected) from.focus();
  };
  const keys = e => { if (e.key === "Escape") close(); };
  const say = (text, error = false) => { msg.textContent = text; msg.classList.toggle("error", error); };
  const cancel = el("button", { class: "btn ghost", type: "button", onclick: close }, t(go ? "dialog.cancel" : "key.close"));
  const main = go ? el("button", { class: "btn primary" }, danger ? icon("trash", 20) : null, button) : null;
  const form = el("form", { class: `modal card ${cls}`, role: "dialog", "aria-modal": "true", "aria-label": title,
    onsubmit: async e => {
      e.preventDefault();
      if (busy || !go) return;
      const off = on => form.querySelectorAll("button, input").forEach(x => { x.disabled = on; });
      busy = true;
      off(true);
      say("");
      let done = false;
      const stop = stopButton();
      cancel.replaceWith(stop);
      try {
        done = await go(say, stop);
      } catch (err) {
        if (err instanceof Stopped) say(t("stop.done"));
        else say(why(err), true);
      }
      stop.replaceWith(cancel);
      busy = false;
      off(false);
      if (done) close();
    } },
    el("h2", {}, title), body, msg, el("div", { class: "row end" }, cancel, main));
  const back = el("div", { class: "modal-back", onmousedown: e => { if (e.target === back) close(); } }, form);
  document.addEventListener("keydown", keys);
  document.body.append(back);
  const first = form.querySelector("input[type=text]");
  if (first) first.select();
  (first || (danger ? cancel : main) || cancel).focus();
  return { close, say };
}

function why(e) {
  if (e.status === 404) return t("shelf.gone");
  if (e.data?.busy) return t("shelf.busy");
  if (e.data?.open) return t("delete.open");
  if (e.data?.photos) return t("delete.photosInside", { folder: e.data.photos });
  return t("err.short", { msg: e.message });
}

const field = (label, value) => {
  const input = el("input", { type: "text", class: "key-input", value, maxlength: "120", required: true });
  return { input, node: el("label", { class: "col" }, el("span", { class: "muted small" }, label), input) };
};

function renameDialog(b) {
  const f = field(t("rename.label"), shownName(b));
  const cover = b.title ? el("input", { type: "checkbox" }) : null;
  dialog({ title: t("rename.title"), button: t("rename.go"), body: [f.node,
    cover ? el("label", { class: "check-row" }, cover, el("span", {}, t("rename.cover"))) : null],
    go: async () => {
      await api("POST", bookApi(b.name, `rename?label=${encodeURIComponent(t("rename.step"))}`),
        { name: f.input.value, cover: !!cover?.checked });
      toast(t("rename.done"));
      redraw();
      return true;
    } });
}

function copyDialog(b) {
  const f = field(t("copy.label"), t("copy.name", { name: shownName(b) }));
  dialog({ title: t("copy.title"), button: t("copy.go"), body: [el("p", {}, t("copy.lead")), f.node],
    go: async (say, stop) => {
      say(t("copy.working"));
      const { job } = await api("POST", bookApi(b.name, "copy"), { name: f.input.value });
      const r = await poll(job, j => { if (j.total) say(t("copy.progress", { p: num(100 * j.done / j.total) })); }, { stop });
      if (!r.book) {
        say(t("copy.space", { size: size(r.space) }), true);
        return false;
      }
      toast(t("copy.done"), { action: t("copy.open"), onAction: () => { location.hash = bookUrl(r.book, ""); } });
      redraw();
      return true;
    } });
}

function deleteDialog(b) {
  const name = shownName(b);
  dialog({ title: t(b.outside ? "delete.titleOutside" : "delete.title", { name }), button: t(b.outside ? "delete.goOutside" : "delete.go"), danger: true,
    body: [el("p", {}, b.outside ? t("delete.outside", { folder: b.outside }) : t("delete.lead")),
      b.outside ? null : el("p", {}, t("delete.back", { n: G.keep_days }))],
    go: async () => {
      const { id } = await api("DELETE", `/api/books/${encodeURIComponent(b.name)}`);
      toast(t(b.outside ? "delete.doneOutside" : "delete.done", { name }), { action: t("undo"), onAction: () => bringBack(id, name) });
      redraw();
      return true;
    } });
}

async function bringBack(id, name) {
  try {
    await api("POST", `/api/trash/${id}/restore`);
    toast(t("trash.restored", { name }));
  } catch (e) {
    toast(why(e), { ms: 12000 });
  }
  redraw();
}

const size = bytes => (bytes >= 1e9 ? `${num(bytes / 1e9, 1)} GB` : `${num(Math.max(1, bytes / 1e6))} MB`);

// "Deleted books": bring one back, or remove it for good
export async function trashDialog() {
  let list;
  try {
    list = (await api("GET", "/api/trash")).books;
  } catch (e) {
    toast(why(e), { ms: 12000 });
    return;
  }
  const rows = el("div", { class: "trash-rows" });
  const box = dialog({ title: t("trash.title"), cls: "trash-modal", body: [el("p", {}, t("trash.lead", { n: G.keep_days })), rows] });
  const line = b => {
    const note = b.days == null ? t("trash.outside", { folder: b.folder })
      : [t("trash.when", { date: date(b.at) }), t("trash.days", { n: b.days }), size(b.bytes)].join(" · ");
    const row = el("div", { class: "trash-row" },
      el("div", { class: "grow" }, el("strong", {}, b.name), el("span", { class: "muted small" }, note)),
      el("div", { class: "row tight" },
        el("button", { class: "btn small", type: "button", onclick: () => { box.close(); bringBack(b.id, b.name); } },
          icon("undo", 18), t("trash.restore")),
        el("button", { class: "btn small ghost", type: "button", onclick: () => sure(b, row) },
          t(b.days == null ? "trash.forget" : "trash.remove"))));
    return row;
  };
  // asked in place of the row: this cannot be undone
  const sure = (b, row) => {
    if (b.days == null) return remove(b, row);
    const no = el("button", { class: "btn small ghost", type: "button", onclick: () => ask.replaceWith(row) }, t("dialog.cancel"));
    const ask = el("div", { class: "trash-row" }, el("div", { class: "grow" }, el("strong", {}, t("trash.sure", { name: b.name })),
      el("span", { class: "muted small" }, t("trash.sureNote"))),
      el("div", { class: "row tight" }, no, el("button", { class: "btn small primary", type: "button", onclick: e => {
        e.target.disabled = no.disabled = true;
        remove(b, ask);
      } }, t("trash.remove"))));
    row.replaceWith(ask);
    no.focus();
  };
  const remove = async (b, row) => {
    try {
      await api("DELETE", `/api/trash/${b.id}`);
    } catch (e) {
      if (e.status !== 404) return box.say(why(e), true);
    }
    row.remove();
    list = list.filter(x => x !== b);
    if (!list.length) box.close();
    redraw();
  };
  rows.append(...list.map(line));
}
