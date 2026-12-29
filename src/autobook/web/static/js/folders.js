// Choose a folder in a dialog: "Where are the photos now?" for a book whose photos were moved, and the
// folder new photos come from.

import { Stopped, api, bookApi, enc, poll } from "./api.js";
import { el, icon } from "./dom.js";
import { num, t } from "./i18n.js";
import { stopButton } from "./stop.js";

// Resolves with the answer {found, gone} once the photos were found again, or null when closed.
export function findFolder(book, was) {
  const parent = was ? was.replace(/[\\/][^\\/]+[\\/]*$/, "") || null : null;
  return folderDialog({ title: t("move.title"), lead: t("move.lead"), take: t("move.take"), start: parent, use: async (folder, say, stop) => {
    say(t("new.scanning"));
    const { job } = await api("POST", bookApi(book, "move"), { folder });
    const r = await poll(job, j => { if (j.total) say(t("move.looking", { done: num(j.done), total: num(j.total) })); }, { stop });
    if (r.ok) return r;
    say(t(r.found || r.gone === 1 ? "move.wrong" : "move.none", { n: r.gone, found: num(r.found), gone: num(r.gone) }), true);
    return null;
  } });
}

// Resolves with the chosen folder, or null when closed.
export const pickFolder = start => folderDialog({ title: t("add.folderTitle"), lead: t("add.folderLead"), take: t("add.folderTake"),
  start, use: folder => folder });

// use(folder, say, stop) does something with the chosen folder; what it answers is the result, and nothing keeps the
// dialog open. While it works nothing can be pressed but "Cancel", if a job is given that button (stop).
function folderDialog({ title, lead, take: takeLabel, start, use }) {
  return new Promise(resolve => {
    document.querySelector(".modal-back")?.remove();
    let here = null, busy = false;
    const list = el("div", { class: "folder-rows" });
    const place = el("span", { class: "loc-chip" });
    const up = el("button", { class: "btn small ghost", onclick: () => go(here.parent !== here.path ? here.parent : null) },
      icon("left", 18), t("new.back"));
    const msg = el("p", { class: "key-msg", role: "status" });
    const take = el("button", { class: "btn primary", onclick: () => choose(here.path) }, icon("check", 20), takeLabel);
    const close = answer => {
      if (busy) return;
      document.removeEventListener("keydown", keys);
      back.remove();
      resolve(answer || null);
    };
    const keys = e => { if (e.key === "Escape") close(); };
    const shut = el("button", { class: "btn ghost", onclick: () => close() }, t("key.close"));
    const back = el("div", { class: "modal-back", onclick: e => { if (e.target === back) close(); } },
      el("div", { class: "modal card wide-modal", role: "dialog", "aria-modal": "true", "aria-label": title },
        el("h2", {}, title), el("p", {}, lead),
        el("div", { class: "row tight" }, up, place), list, msg,
        el("div", { class: "row between" }, shut, take)));

    async function go(path) {
      try {
        here = await api("GET", "/api/fs" + (path ? `?path=${enc(path)}` : ""));
      } catch {
        if (path) return go(null);  // the folder is gone: start at the beginning
        throw new Error("no folders");
      }
      const dirs = here.path ? here.dirs : here.roots.map(r => ({ path: r.path, label: r.path }));
      say("");
      place.replaceChildren(icon("folder", 20, { width: 1.8 }), here.path || t("new.start"));
      up.disabled = !here.path;
      take.disabled = !here.path;
      list.replaceChildren(...dirs.map(d => el("button", { class: "folder-row", onclick: () => go(d.path) },
        icon("folder", 22, { width: 1.7 }), el("span", { class: "grow" }, d.label || d.name),
        d.photos ? el("span", { class: "muted small" }, t(d.more ? "new.photosMore" : "new.photos", { n: d.photos, nf: num(d.photos) })) : "",
        icon("right", 18))));
      if (!dirs.length) list.append(el("p", { class: "muted" }, t(here.photos_here ? "new.onlyPhotosHere" : "new.emptyFolder")));
    }

    const say = (text, error = false) => { msg.textContent = text; msg.className = "key-msg" + (error ? " error" : ""); };

    async function choose(folder) {
      busy = take.disabled = up.disabled = true;
      let answer = null;
      const stop = stopButton();
      shut.replaceWith(stop);
      try {
        answer = await use(folder, say, stop);
      } catch (e) {
        if (e instanceof Stopped) say(t("stop.done"));
        else say(t("err.short", { msg: e.message }), true);
      }
      stop.replaceWith(shut);
      busy = take.disabled = up.disabled = false;
      if (answer) close(answer);
    }

    document.addEventListener("keydown", keys);
    document.body.append(back);
    take.focus();
    go(start || null).catch(() => close());
  });
}
