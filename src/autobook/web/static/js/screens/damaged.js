// A book that cannot be opened because one of its files is damaged: what happened, and the way back.

import { api, bookApi, bookUrl, nameOf } from "../api.js";
import { el, show, toast } from "../dom.js";
import { clock, date, num, t } from "../i18n.js";

export function damaged(name, info) {
  const good = info.last_good;
  const btn = info.catalog ? null : el("button", { class: "btn primary", onclick: async () => {
    btn.disabled = true;
    try {
      await api("POST", bookApi(name, "restore"));
      toast(t(good ? "damaged.restored" : "damaged.cleared"));
      const next = bookUrl(name, good ? "selection" : "wishes");
      if (location.hash === next) window.dispatchEvent(new HashChangeEvent("hashchange"));  // opened from there
      else location.hash = next;
    } catch (e) {
      btn.disabled = false;
      toast(t("err.short", { msg: e.message }), { ms: 12000 });
    }
  } }, t(good ? "damaged.restore" : "damaged.again"));
  show(el("div", { class: "page narrow" },
    el("h1", {}, t("damaged.title", { name: nameOf(name) })),
    el("p", { class: "lead" }, t("damaged.lead")),
    el("p", {}, info.catalog ? t("damaged.catalog", { folder: info.folder })
      : good ? t("damaged.last", { date: date(good.time), time: clock(good.time), n: good.photos, nf: num(good.photos) })
        : t("damaged.none")),
    el("div", { class: "row" }, btn, el("a", { class: "btn ghost", href: "#/" }, t("nav.books"))),
    el("details", {}, el("summary", {}, t("print.details")), el("pre", {}, info.message))));
}
