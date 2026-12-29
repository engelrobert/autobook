// New photos for a book that is already made: say where they are, wait while autobook looks, then decide. The
// photos are shown by the chapter they would go to, with autobook's suggestion ticked.

import { Left, Stopped, api, bookApi, bookUrl, poll } from "../api.js";
import { el, icon, progressBar, show, toast } from "../dom.js";
import { findFolder, pickFolder } from "../folders.js";
import { dateRange, num, t } from "../i18n.js";
import { aspect, favBadge, img } from "../photos.js";
import * as P from "../plan.js";
import { stopButton } from "../stop.js";
import { openLightbox } from "./lightbox.js";
import { costText, skippedList } from "./wishes.js";

const PAGE = 60;  // photos of a group shown before "Mehr zeigen"
const OWN = "";  // the choice "a chapter of their own"
let last = null;  // { book, answer }: what the look that just ended said

const redraw = () => window.dispatchEvent(new HashChangeEvent("hashchange"));

export async function add(B) {
  if (!B.plan) {
    location.hash = bookUrl(B.name, "wishes");
    return;
  }
  const answer = last?.book === B.name ? last.answer : null;
  last = null;
  if (B.job && B.job.kind === "add") return looking(B, B.job);
  P.attach(B);
  const s = await api("GET", bookApi(B.name, "add"));
  if (s.n) decide(B, s, answer);
  else where(B, s, answer);
}

// ── where are they? ──────────────────────────────────────────────────────
function where(B, s, answer) {
  const start = async folder => {
    try {
      const { job } = await api("POST", bookApi(B.name, "add"), folder ? { folder } : {});
      looking(B, { id: job, stage: "", done: 0, total: 0 });
    } catch (e) {
      if (e.data?.folder != null) {  // the book's folder is not there: a drive that is not connected, or it was moved
        if (await findFolder(B.name, e.data.folder)) start();
      } else {
        toast(t("err.short", { msg: e.message }), { ms: 12000 });
      }
    }
  };
  const choice = (name, title, sub, onclick) => el("button", { class: "choice add-choice", onclick }, icon(name, 28, { width: 1.7 }),
    el("span", { class: "col" }, el("span", { class: "choice-title" }, title), el("span", { class: "choice-sub" }, sub)));
  show(el("div", { class: "page narrow" },
    el("div", { class: "page-head" }, el("h1", {}, t("add.title")), el("p", { class: "lead" }, t("add.lead"))),
    answer ? el("div", { class: "card note col" }, el("strong", {}, t("add.nothing")),
      answer.moved ? el("span", {}, t("add.moved", { n: answer.moved })) : null, skippedList(answer.skipped)) : null,
    el("div", { class: "choices" },
      choice("folder", t("add.here"), s.folders.join(", "), () => start()),
      choice("plus", t("add.other"), t("add.otherSub"), async () => {
        const folder = await pickFolder();
        if (folder) start(folder);
      })),
    s.usd_per_100 ? el("p", { class: "muted" }, t("add.aiCost", { cost: costText(s.usd_per_100) })) : null,
    el("div", { class: "row" }, el("a", { class: "btn ghost", href: bookUrl(B.name, "selection") }, t("book.backToSelection")))));
}

// ── autobook looks at them ───────────────────────────────────────────────
async function looking(B, job) {
  const line = el("span", { class: "muted" }), bar = el("div", {}, progressBar(0)), stop = stopButton();
  show(el("div", { class: "page narrow center" }, el("h1", {}, t("add.looking")), el("div", { class: "card add-progress" }, line, bar), stop,
    el("p", { class: "muted" }, t("making.leave"))));
  const draw = j => {
    const ai = j.stage === "score";
    line.textContent = ai ? t("add.asking") : j.total ? t("new.scanProgress", { done: num(j.done), total: num(j.total) }) : t("new.scanning");
    bar.replaceChildren(progressBar(j.total ? j.done / j.total : 0));
  };
  draw(job);
  try {
    last = { book: B.name, answer: await poll(job.id, draw, { stop, page: true }) };
    redraw();
  } catch (e) {
    if (e instanceof Left) return;
    if (e instanceof Stopped) {  // photos it had found already (the AI was looking at them) are there to decide about
      toast(t("stop.done"));
      redraw();
      return;
    }
    show(el("div", { class: "page narrow" }, el("h1", {}, t("err.title")), el("p", { class: "lead" }, t("add.failed")),
      el("details", { class: "card" }, el("summary", {}, t("print.details")), el("pre", {}, e.message)),
      el("div", { class: "row" }, el("button", { class: "btn primary", onclick: redraw }, t("save.retry")),
        el("a", { class: "btn ghost", href: bookUrl(B.name, "selection") }, t("book.backToSelection")))));
  }
}

// ── which ones, and where to ─────────────────────────────────────────────
function decide(B, s, answer) {
  const suggested = new Set(s.groups.flatMap(g => g.photos.filter(p => p.tick).map(p => p.id)));
  const ticked = new Set(suggested);
  const groups = s.groups.map(g => ({ ...g, to: g.to || OWN, name: g.to ? "" : g.title, limit: PAGE }));
  const count = el("strong", {}), take = el("button", { class: "btn primary big", onclick: put }), none = el("button",
    { class: "btn ghost", onclick: forget }, t("add.none"));
  const busy = on => {
    none.disabled = on;
    take.disabled = on || !ticked.size;
  };

  const tick = (id, on) => {
    ticked[on ? "add" : "delete"](id);
    bar();
  };
  function bar() {
    count.textContent = t("add.ticked", { n: ticked.size });
    take.replaceChildren(t("add.take", { n: ticked.size }), icon("next", 22));
    take.disabled = !ticked.size;
  }

  function tile(g, p) {
    const note = p.note ? t(`add.note.${p.note}`) : null;
    const box = el("figure", { class: "tile pickable" + (ticked.has(p.id) ? " picked" : ""), style: `--ar:${aspect(B, p.id)}` },
      el("button", { class: "tile-img", "aria-pressed": String(ticked.has(p.id)), "aria-label": [t("browse.tick"), note].filter(Boolean).join(", "),
        onclick: () => flip(!ticked.has(p.id)) }, img(B, p.id, { sizes: "220px" })),
      favBadge(B.photos[p.id]?.fav || 0, "bl"),
      note ? el("span", { class: "badge dark tl" }, note) : null,
      el("button", { class: "act zoom", "aria-label": t("browse.zoom"), title: t("browse.zoom"), onclick: () => {
        const ids = g.photos.map(x => x.id);
        openLightbox(B, { ids, index: ids.indexOf(p.id), mode: "tick", ticks: { has: id => ticked.has(id), set: (id, on) => { tick(id, on); g.draw(); } } });
      } }, icon("bigger", 18)));
    function flip(on) {
      tick(p.id, on);
      box.classList.toggle("picked", on);
      box.querySelector(".tile-img").setAttribute("aria-pressed", String(on));
      g.head();
    }
    return box;
  }

  function section(g) {
    const days = g.photos.map(p => B.photos[p.id]?.taken || "").filter(Boolean).sort();
    const title = el("div", { class: "col grow" }), grid = el("div", { class: "jgrid small" });
    const sel = el("select", { "aria-label": t("add.goesTo") },
      B.plan.chapters.map(c => el("option", { value: c.id, selected: c.id === g.to }, c.title)),
      el("option", { value: OWN, selected: g.to === OWN }, t("add.own")));
    sel.addEventListener("change", () => { g.to = sel.value; g.head(); });
    const name = el("input", { type: "text", maxlength: "120", value: g.name || dateRange(days[0], days[days.length - 1]), "aria-label": t("add.ownName") });
    name.addEventListener("input", () => { g.name = name.value; });
    const more = el("button", { class: "btn small ghost", onclick: () => { g.limit = g.photos.length; g.draw(); } });
    const facts = el("span", { class: "muted" });
    g.head = () => {
      const n = g.photos.filter(p => ticked.has(p.id)).length;
      facts.textContent = [dateRange(days[0], days[days.length - 1]), t("add.of", { n: g.photos.length, k: n })].filter(Boolean).join(" · ");
      if (g.to === OWN && !name.isConnected) title.replaceChildren(el("label", { class: "field" }, el("span", { class: "label" }, t("add.ownName")), name), facts);
      else if (g.to !== OWN) title.replaceChildren(el("h2", {}, P.chapterById(B.plan, g.to).title), facts);
    };
    g.draw = () => {
      grid.replaceChildren(...g.photos.slice(0, g.limit).map(p => tile(g, p)));
      more.hidden = g.photos.length <= g.limit;
      more.textContent = t("browse.more", { n: g.photos.length - g.limit });
      g.head();
    };
    g.draw();
    return el("section", { class: "card add-group" },
      el("div", { class: "row between" }, title, el("label", { class: "field" }, el("span", { class: "muted small" }, t("add.goesTo")), sel)), grid, more);
  }

  async function put() {
    busy(true);
    try {
      if (!(await P.flush())) return busy(false);
      const r = await api("POST", bookApi(B.name, "add/place"), { groups: groups.map(g => ({
        to: g.to || null, title: g.name, photos: g.photos.map(p => p.id).filter(id => ticked.has(id)),
        by_hand: g.photos.map(p => p.id).filter(id => ticked.has(id) && !suggested.has(id)),
        left: g.photos.map(p => p.id).filter(id => !ticked.has(id) && suggested.has(id)) })) });
      P.change(t("add.done", { n: r.added.length }), pl => { Object.assign(pl, r.plan); });
      if (r.added.length) sessionStorage.setItem("focus", r.added[0]);
      location.hash = bookUrl(B.name, "selection");
    } catch (e) {
      toast(t("err.short", { msg: e.message }), { ms: 12000 });
      busy(false);
    }
  }

  async function forget() {
    busy(true);
    try {
      await api("DELETE", bookApi(B.name, "add"));
      toast(t("add.forgotten"));
      location.hash = bookUrl(B.name, "selection");
    } catch (e) {
      toast(e.data?.busy ? t("shelf.busy") : t("err.short", { msg: e.message }), { ms: 12000 });
      busy(false);
    }
  }

  const all = suggested.size === s.n;
  show(el("div", { class: "page wide" },
    el("div", { class: "page-head" }, el("h1", {}, t("add.found", { n: s.n, nf: num(s.n) })),
      el("p", { class: "lead" }, t(all ? "add.foundAll" : "add.foundLead")),
      answer?.ai === "failed" || answer?.ai === "many" ? el("p", { class: "muted" }, t(`add.ai.${answer.ai}`)) : null),
    answer?.skipped?.length ? el("section", { class: "card note skipped" }, skippedList(answer.skipped)) : null,
    groups.map(section),
    el("div", { class: "browse-bar" }, el("span", { class: "muted" }, count), none, take)));
  bar();
}
