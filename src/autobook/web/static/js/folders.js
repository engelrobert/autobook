// "Where are the photos now?": choose the folder the photos of a book were moved to.

import { api, bookApi, enc, poll } from "./api.js";
import { el, icon } from "./dom.js";
import { num, t } from "./i18n.js";

// Resolves with the answer {found, gone} once the photos were found again, or null when closed.
export function findFolder(book, was) {
  return new Promise(resolve => {
    document.querySelector(".modal-back")?.remove();
    let here = null, busy = false;
    const list = el("div", { class: "folder-rows" });
    const place = el("span", { class: "loc-chip" });
    const up = el("button", { class: "btn small ghost", onclick: () => go(here.parent !== here.path ? here.parent : null) },
      icon("left", 18), t("new.back"));
    const msg = el("p", { class: "key-msg", role: "status" });
    const take = el("button", { class: "btn primary", onclick: () => look(here.path) }, icon("check", 20), t("move.take"));
    const close = answer => {
      if (busy) return;
      document.removeEventListener("keydown", keys);
      back.remove();
      resolve(answer || null);
    };
    const keys = e => { if (e.key === "Escape") close(); };
    const back = el("div", { class: "modal-back", onclick: e => { if (e.target === back) close(); } },
      el("div", { class: "modal card wide-modal", role: "dialog", "aria-modal": "true", "aria-label": t("move.title") },
        el("h2", {}, t("move.title")), el("p", {}, t("move.lead")),
        el("div", { class: "row tight" }, up, place), list, msg,
        el("div", { class: "row between" }, el("button", { class: "btn ghost", onclick: () => close() }, t("key.close")), take)));

    async function go(path) {
      try {
        here = await api("GET", "/api/fs" + (path ? `?path=${enc(path)}` : ""));
      } catch {
        if (path) return go(null);  // the folder is gone: start at the beginning
        throw new Error("no folders");
      }
      const dirs = here.path ? here.dirs : here.roots.map(r => ({ path: r.path, label: r.path }));
      msg.className = "key-msg";
      msg.textContent = "";
      place.replaceChildren(icon("folder", 20, { width: 1.8 }), here.path || t("new.start"));
      up.disabled = !here.path;
      take.disabled = !here.path;
      list.replaceChildren(...dirs.map(d => el("button", { class: "folder-row", onclick: () => go(d.path) },
        icon("folder", 22, { width: 1.7 }), el("span", { class: "grow" }, d.label || d.name),
        d.photos ? el("span", { class: "muted small" }, t(d.more ? "new.photosMore" : "new.photos", { n: d.photos, nf: num(d.photos) })) : "",
        icon("right", 18))));
      if (!dirs.length) list.append(el("p", { class: "muted" }, t(here.photos_here ? "new.onlyPhotosHere" : "new.emptyFolder")));
    }

    async function look(folder) {
      busy = take.disabled = up.disabled = true;
      msg.className = "key-msg";
      msg.textContent = t("new.scanning");
      let r = null;
      try {
        const { job } = await api("POST", bookApi(book, "move"), { folder });
        r = await poll(job, j => { if (j.total) msg.textContent = t("move.looking", { done: num(j.done), total: num(j.total) }); });
      } catch (e) {
        msg.textContent = t("err.short", { msg: e.message });
        msg.classList.add("error");
      }
      busy = take.disabled = up.disabled = false;
      if (r?.ok) return close(r);
      if (r) {
        msg.textContent = t(r.found || r.gone === 1 ? "move.wrong" : "move.none", { n: r.gone, found: num(r.found), gone: num(r.gone) });
        msg.classList.add("error");
      }
    }

    document.addEventListener("keydown", keys);
    document.body.append(back);
    take.focus();
    go(was ? was.replace(/[\\/][^\\/]+[\\/]*$/, "") || null : null).catch(() => close());
  });
}
