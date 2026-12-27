// Changes to the book plan. Every change can be undone and redone, and is saved by itself shortly
// after. Undo also reaches the changes made before the page was opened: the server keeps those.
// Every save says which version of the book it is based on (B.version). When the book was changed in
// another window meanwhile, nothing is overwritten: you are asked which version counts.

import { api, bookApi } from "./api.js";
import { el, toast } from "./dom.js";
import { t } from "./i18n.js";

let B = null;
let undo = [];  // { label, json }: the plan before the change called label
let redo = [];  // { label, json }: the plan after it
let older = [];  // { id, label }: from before the page was opened, newest first
let timer = null;
let queue = Promise.resolve();  // one save at a time: each is based on the one before
let problem = "";  // why the last save failed
let asking = null;  // the open question about a change that is not saved
let forget = false;  // the book is loaded anew: Undo starts from what the server has
let note = { label: "", undo: false };  // what the next save is about
let rerender = () => {};
const listeners = new Set();
const historyListeners = new Set();
export let status = "saved";  // saved | pending | saving | error | conflict

export function attach(book, onChange) {
  const other = !B || B.name !== book.name || forget;
  B = book;
  if (other) loadHistory();
  rerender = onChange || (() => {});
  tellHistory();
}

function loadHistory() {
  forget = false;
  undo = [];
  redo = [];
  older = [];
  const name = B.name;
  api("GET", bookApi(name, "history")).then(r => {
    if (B && B.name === name && !undo.length) older = r.steps;
    tellHistory();
  }).catch(() => { /* without it Undo covers this visit */ });
}

// Load the book anew from the server and draw the screen again
export function reload() {
  if (forget) return;  // on its way
  forget = true;
  window.dispatchEvent(new HashChangeEvent("hashchange"));
}

export function onStatus(fn) {
  listeners.add(fn);
  fn(status);
  return () => listeners.delete(fn);
}

function setStatus(s) {
  status = s;
  document.body.dataset.unsaved = s === "saved" ? "" : "1";
  listeners.forEach(fn => fn(s));
}

// What Undo and Redo would do now: { undo: label | null, redo: label | null } (a label may be empty)
export function onHistory(fn) {
  historyListeners.add(fn);
  fn(historyState());
  return () => historyListeners.delete(fn);
}

function historyState() {
  const last = undo.length ? undo[undo.length - 1].label : older.length ? older[0].label : null;
  return { undo: last, redo: redo.length ? redo[redo.length - 1].label : null };
}

function tellHistory() {
  historyListeners.forEach(fn => fn(historyState()));
}

// change("Photo removed", plan => removePhoto(plan, id)) — applies, saves, offers Undo.
export function change(label, fn, { quiet = false } = {}) {
  undo.push({ label, json: JSON.stringify(B.plan) });
  if (undo.length > 60) undo.shift();
  redo = [];
  fn(B.plan);
  scheduleSave({ label, undo: false });
  if (!quiet) toast(label, { action: t("undo"), onAction: undoLast });
  tellHistory();
  rerender();
}

export async function undoLast() {
  let step = undo.pop();
  if (!step && older.length) {
    const first = older[0];
    try {
      step = { label: first.label, json: JSON.stringify(await api("GET", bookApi(B.name, `history/${first.id}`))) };
      older = older.slice(1);
    } catch (e) {
      console.error(e);
      return;
    }
  }
  if (!step) return;
  redo.push({ label: step.label, json: JSON.stringify(B.plan) });
  restore(step.json, { label: "", undo: true }, step.label ? t("undone.what", { what: step.label }) : t("undone"));
}

export function redoLast() {
  const step = redo.pop();
  if (!step) return;
  undo.push({ label: step.label, json: JSON.stringify(B.plan) });
  restore(step.json, { label: step.label, undo: false }, step.label ? t("redone.what", { what: step.label }) : t("redone"));
}

function restore(json, saveNote, message) {
  B.plan = JSON.parse(json);
  scheduleSave(saveNote);
  toast(message);
  tellHistory();
  rerender();
}

function scheduleSave(what) {
  note = what;
  setStatus("pending");
  clearTimeout(timer);
  timer = setTimeout(save, 400);
}

// Everything saved? Waits for a save under way and tries a failed one again. When that does not work you
// decide; false: go on without the change, and the screen is drawn again from what is saved.
// leaving: another screen comes next, and it loads the book anyway.
export async function flush({ leaving = false } = {}) {
  if (timer || status === "error") await save();
  else await queue;
  if (status !== "error" && status !== "conflict") return true;
  const ok = await settle();
  if (!ok) {
    if (leaving) forget = true;
    else reload();
  }
  return ok;
}

export function save({ force = false } = {}) {
  clearTimeout(timer);
  timer = null;
  const book = B;
  queue = queue.then(() => send(book, force));
  return queue;
}

async function send(book, force) {
  if (status === "conflict" && !force) return;  // you are being asked
  const what = note;
  setStatus("saving");
  const q = new URLSearchParams(what.undo ? { undo: "1" } : { label: what.label });
  if (book.version && !force) q.set("base", book.version);
  try {
    const r = await api("POST", bookApi(book.name, `plan?${q}`), book.plan);
    book.version = r.version;
    book.layout_outdated = true;
    book.print_outdated = true;
    book.release = null;
    if (status === "saving") setStatus("saved");  // a change made meanwhile stays pending
    if (force) loadHistory();  // Undo leads to the version this one took the place of
  } catch (e) {
    console.error(e);
    problem = e.message;
    if (e.data?.changed) {
      clearTimeout(timer);
      timer = null;
      setStatus("conflict");
      settle().then(ok => { if (!ok) reload(); });
    } else {
      setStatus("error");
    }
  }
}

function settle() {
  asking = asking || (async () => {
    while (status === "error" || status === "conflict") {
      const conflict = status === "conflict";
      if (!(await ask(conflict))) {
        setStatus("saved");
        return false;
      }
      if (conflict) setStatus("pending");
      await save({ force: conflict });
    }
    return true;
  })().finally(() => { asking = null; });
  return asking;
}

// true: keep this change (try again; in a conflict: this window's version counts)
function ask(conflict) {
  return new Promise(resolve => {
    document.querySelector(".modal-back")?.remove();
    const done = answer => { back.remove(); resolve(answer); };
    const keep = el("button", { class: "btn primary", onclick: () => done(true) }, t(conflict ? "changed.mine" : "save.retry"));
    const back = el("div", { class: "modal-back" },
      el("div", { class: "modal card", role: "alertdialog", "aria-modal": "true", "aria-label": t(conflict ? "changed.title" : "unsaved.title") },
        el("h2", {}, t(conflict ? "changed.title" : "unsaved.title")),
        el("p", {}, t(conflict ? "changed.lead" : "unsaved.lead")),
        conflict ? null : el("details", {}, el("summary", {}, t("print.details")), el("pre", {}, problem)),
        el("div", { class: "row" }, keep,
          el("button", { class: "btn ghost", onclick: () => done(false) }, t(conflict ? "changed.theirs" : "unsaved.discard")))));
    document.body.append(back);
    keep.focus();
  });
}

// Back in this window: was the book changed in another one? Then this one follows.
async function follow() {
  if (document.hidden || !B || !B.version || status !== "saved" || forget) return;
  if (!location.hash.startsWith(`#/b/${encodeURIComponent(B.name)}/`) || !/\/(selection|book|print)$/.test(location.hash)) return;
  if (document.querySelector(".modal-back") || !document.getElementById("overlay").hidden) return;
  const book = B, was = B.version;
  try {
    const now = await api("GET", bookApi(book.name, "version"));
    if (now.busy || now.version === was || B !== book || B.version !== was || status !== "saved") return;
    toast(t("changed.followed"), { ms: 6000 });
    reload();
  } catch { /* asked again next time */ }
}
document.addEventListener("visibilitychange", follow);
window.addEventListener("focus", follow);

// ── edits (pure functions on the plan) ───────────────────────────────────
export const chapterOf = (plan, id) => plan.chapters.find(c => c.photos.some(p => p.id === id));
export const chapterById = (plan, cid) => plan.chapters.find(c => c.id === cid);
export const photoOf = (plan, id) => chapterOf(plan, id)?.photos.find(p => p.id === id);

export function minimal(book, id, like = null) {
  const m = book.photos[id] || {};
  return { id, path: "", ts: m.taken || "", width: m.w || 0, height: m.h || 0,
    weight: like ? like.weight : 1.0, strong: like ? like.strong : false };
}

function sortByTime(c) {
  c.photos.sort((a, b) => (a.ts < b.ts ? -1 : a.ts > b.ts ? 1 : 0));
}

// A chapter's pages (photo ids per page): your own split and the pages as last laid out, kept in step
// with the photos. How: ids of one page -> its new ids; empty pages go.
function editPages(c, how) {
  for (const key of ["pages", "laid_out"]) {
    if (c[key]) c[key] = c[key].map(how).filter(pg => pg.length);
  }
}

// The photo leaves its page; the page's own colour (kept under its first photo) goes to the next one
function offPage(plan, c, id) {
  const colour = (plan.book.page_colors || {})[id];
  if (colour) {
    const page = (c.pages || c.laid_out || []).find(pg => pg.includes(id)) || [];
    const next = page.find(x => x !== id);
    if (next) setPageColor(plan, next, colour);
  }
  setPageColor(plan, id, null);
  editPages(c, pg => pg.filter(x => x !== id));
}

export function removePhoto(plan, id) {
  const c = chapterOf(plan, id);
  if (!c) return;
  offPage(plan, c, id);
  c.photos = c.photos.filter(p => p.id !== id);
  c.alternatives = [id, ...c.alternatives.filter(x => x !== id)];
  c.excluded = [...new Set([...(c.excluded || []), id])];  // the photo-count slider leaves it out from now on
  setCrop(plan, id, null);
}

// Photos whose files are gone leave the book; a cover or chapter photo among them is replaced
export function leaveOut(plan, book, ids) {
  const gone = new Set(ids);
  const best = list => [...list].filter(p => !gone.has(p.id)).sort((a, b) => (b.scores?.final || 0) - (a.scores?.final || 0))[0];
  for (const c of plan.chapters) {
    if (gone.has(c.divider.photo)) {
      const next = c.photos.length > 1 ? best(c.photos) : null;
      if (next) setOpener(plan, book, next.id);  // (the old one comes back to the pages, and goes below)
      else c.divider = { style: "plain", photo: null };
    }
    for (const p of [...c.photos]) if (gone.has(p.id)) removePhoto(plan, p.id);
    c.alternatives = c.alternatives.filter(x => !gone.has(x));
  }
  if (gone.has(plan.book.cover_photo)) {
    const next = (plan.book.cover_candidates || []).find(x => !gone.has(x)) || best(plan.chapters.flatMap(c => c.photos))?.id;
    if (next) setCover(plan, book, next);
  }
  plan.book.cover_candidates = (plan.book.cover_candidates || []).filter(x => !gone.has(x));
}

// small | normal | big. A size chosen by hand counts more than the weight from the selection.
const WEIGHT = { small: 0.5, normal: 1.0, big: 1.8 };

export const sizeOf = p => p.size || (p.weight > 1 ? "big" : p.weight < 1 ? "small" : "normal");

export function setSize(plan, id, size) {
  const p = photoOf(plan, id);
  if (!p) return;
  p.size = size;
  p.weight = WEIGHT[size];
  p.strong = size === "big";
}

// Another photo in the place of this one. One that is already on a page changes places with it.
export function swap(plan, book, id, other) {
  if (id === other) return;
  const c = chapterOf(plan, id);
  if (c && chapterOf(plan, other)) {
    exchange(plan, id, other);
    return;
  }
  if (c) {
    const i = c.photos.findIndex(p => p.id === id);
    const old = c.photos[i];
    c.photos[i] = { ...minimal(book, other, old), size: old.size || null, layout: old.layout || "normal",
      by_user: true, placed: true };
    c.alternatives = [id, ...c.alternatives.filter(x => x !== other)];
    c.excluded = (c.excluded || []).filter(x => x !== other);
    editPages(c, pg => pg.map(x => (x === id ? other : x)));
    const colour = (plan.book.page_colors || {})[id];  // the page keeps its colour
    if (colour) { setPageColor(plan, id, null); setPageColor(plan, other, colour); }
    setCrop(plan, id, null);  // another shot needs its own cut
    sortByTime(c);
    return;
  }
  setCrop(plan, id, null);
  for (const ch of plan.chapters) {  // the chapter opener has other shots too
    if (ch.divider.photo !== id) continue;
    const from = chapterOf(plan, other);
    if (from && photoOf(plan, other)) {  // it is on a page: the old chapter photo takes its place there
      swap(plan, book, other, id);
      from.alternatives = from.alternatives.filter(x => x !== other);
    }
    ch.divider.photo = other;
  }
  if (plan.book.cover_photo === id) plan.book.cover_photo = other;
}

// Two photos on the pages change places (also across chapters); everything else stays where it is.
export function exchange(plan, a, b) {
  const ca = chapterOf(plan, a), cb = chapterOf(plan, b);
  if (!ca || !cb || a === b) return;
  const other = x => (x === a ? b : x === b ? a : x);
  const pa = photoOf(plan, a), pb = photoOf(plan, b);
  // the place keeps its size and layout, the photo its cut
  const place = p => ({ size: p.size || null, weight: p.weight, strong: p.strong, layout: p.layout || "normal" });
  const [atA, atB] = [place(pa), place(pb)];
  Object.assign(pa, atB, { placed: true, by_user: true });
  Object.assign(pb, atA, { placed: true, by_user: true });
  if (ca !== cb) {
    ca.photos = [...ca.photos.filter(p => p !== pa), pb];
    cb.photos = [...cb.photos.filter(p => p !== pb), pa];
    sortByTime(ca);
    sortByTime(cb);
  }
  for (const c of new Set([ca, cb])) editPages(c, pg => pg.map(other));
  const colours = plan.book.page_colors || {};  // a page keeps its colour
  if (colours[a] || colours[b]) {
    const [ka, kb] = [colours[a] || null, colours[b] || null];
    setPageColor(plan, a, kb);
    setPageColor(plan, b, ka);
  }
}

export function setOpener(plan, book, id) {
  const c = chapterOf(plan, id);
  if (!c) return;
  const old = c.divider.photo;
  offPage(plan, c, id);
  c.photos = c.photos.filter(p => p.id !== id);
  if (old) c.photos.push(minimal(book, old));
  sortByTime(c);
  c.divider = { style: "hero", photo: id };
}

export function openerBack(plan, book, cid) {
  const c = chapterById(plan, cid);
  if (!c || !c.divider.photo) return;
  c.photos.push(minimal(book, c.divider.photo));
  sortByTime(c);
  c.divider = { style: "plain", photo: null };
}

export function moveTo(plan, id, cid) {
  const from = chapterOf(plan, id), to = chapterById(plan, cid);
  if (!from || !to || from === to) return;
  const p = from.photos.find(x => x.id === id);
  offPage(plan, from, id);
  from.photos = from.photos.filter(x => x.id !== id);
  p.placed = false;
  to.photos.push(p);
  sortByTime(to);
}

export function addPhoto(plan, book, cid, id) {
  const c = chapterById(plan, cid);
  if (!c) return;
  c.alternatives = c.alternatives.filter(x => x !== id);
  c.excluded = (c.excluded || []).filter(x => x !== id);
  c.photos.push({ ...minimal(book, id), by_user: true });
  sortByTime(c);
}

// Page design: the same frame on every page, a colour for the book and for single pages.
// A page's own colour is stored under its first photo (or chapter:<id> for a plain opener).
export function setFrame(plan, frame) {
  plan.book.frame = frame;
}

export function setBackground(plan, colour) {
  plan.book.background = colour;
}

// The cover: the colour of back and spine, whether the photo runs all round it, and what the spine shows then
export function setCoverColor(plan, colour) {
  plan.book.cover_color = colour;
}

export function setCoverWrap(plan, on) {
  plan.book.cover_wrap = on;
  if (plan.book.cover_photo) setCrop(plan, plan.book.cover_photo, null);  // another shape needs its own cut
}

export const LANDSCAPE = 1.2;  // photos at least this wide can run across the whole cover

export function setCover(plan, book, id) {
  plan.book.cover_photo = id;
  const m = book.photos[id] || {};
  if ((m.w || 3) / (m.h || 2) < LANDSCAPE) plan.book.cover_wrap = false;  // a portrait photo stays on the front
}

export function setCoverSpine(plan, spine) {
  plan.book.cover_spine = spine;
}

export function setPageColor(plan, key, colour) {
  const colours = { ...(plan.book.page_colors || {}) };
  if (colour) colours[key] = colour;
  else delete colours[key];
  plan.book.page_colors = colours;
}

// The printer and format (a profile name). Same page size: the pages stay; another one: laid out anew.
export function setProfile(plan, name) {
  plan.book.profile = name;
}

// The cover as the printer's cover calculator gives it ({binding, width_mm, height_mm, spine_mm, margin_mm})
export function setCoverSize(plan, size) {
  plan.book.cover_size = size;
}

// Where a trimmed photo is cut: [x, y], 0 keeps the left/top edge, 1 the right/bottom one; null = centred
export function setCrop(plan, id, xy) {
  const crops = { ...(plan.book.crops || {}) };
  if (xy) crops[id] = xy;
  else delete crops[id];
  plan.book.crops = crops;
}

// Which photos share a page: once you move a photo, the chapter keeps your split (photo ids per page)
export function setPages(plan, cid, pages) {
  const c = chapterById(plan, cid);
  if (!c) return;
  c.pages = pages ? pages.filter(pg => pg.length) : null;
  if (!pages) {  // distributed anew
    c.laid_out = [];
    c.photos.forEach(p => { p.placed = false; });
  }
}

// The pages as they are laid out now ({chapter id: photo ids per page}): the next layout keeps them
export function adoptPages(plan, split) {
  for (const c of plan.chapters) if (split[c.id]) c.laid_out = split[c.id];
}

export const ownPages = c => !!c.pages || c.photos.some(p => p.placed);

// Move a photo onto another page of its chapter. split: the chapter's pages as shown, to: their index.
export function moveToPage(plan, id, split, to) {
  const c = chapterOf(plan, id);
  if (!c || to < 0 || to >= split.length) return;
  const ts = pid => photoOf(plan, pid)?.ts || "";
  offPage(plan, c, id);
  const pages = split.map(pg => pg.filter(x => x !== id));
  photoOf(plan, id).placed = false;
  pages[to] = [...pages[to], id].sort((a, b) => (ts(a) < ts(b) ? -1 : ts(a) > ts(b) ? 1 : 0));
  setPages(plan, c.id, pages);
}

// normal | page (a page to itself) | spread (across both pages of a spread)
export function setLayout(plan, id, layout) {
  const c = chapterOf(plan, id), p = photoOf(plan, id);
  if (!p) return;
  p.layout = layout;
  if (layout !== "page") offPage(plan, c, id);  // it has no place among the others, or finds a new one
}

// Chapters in your own order: move one to index `to` (clamped), or put them back in date order
export function moveChapter(plan, cid, to) {
  const from = plan.chapters.findIndex(c => c.id === cid);
  if (from < 0) return;
  const [c] = plan.chapters.splice(from, 1);
  plan.chapters.splice(Math.max(0, Math.min(plan.chapters.length, to)), 0, c);
}

const byDates = (a, b) => (a.date_from < b.date_from ? -1 : a.date_from > b.date_from ? 1
  : a.date_to < b.date_to ? -1 : a.date_to > b.date_to ? 1 : 0);

export function byDate(plan) {
  plan.chapters = plan.chapters.map((c, i) => [c, i]).sort(([a, i], [b, j]) => byDates(a, b) || i - j).map(([c]) => c);
}

export const inDateOrder = plan => plan.chapters.every((c, i) => i === 0 || byDates(plan.chapters[i - 1], c) <= 0);

export function photoCount(plan) {
  return plan.chapters.reduce((n, c) => n + c.photos.length + (c.divider.photo ? 1 : 0), 0)
    + (plan.book.cover_photo ? 1 : 0);
}
