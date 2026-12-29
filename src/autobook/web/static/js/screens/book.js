// Step 4: the laid-out book as spreads. Pages are laid out by themselves whenever the selection
// changed; click a photo on a page to swap, resize or remove it. Only the page concerned changes, and
// only pages that changed are drawn again.
// Drag a photo onto another one: on the same page they change places, on another page you are asked.
// The page design bar sets the frame and colour of the whole book, the palette on a page its own colour.
// The palette on the cover: the colour of back and spine, and the photo across the whole cover.
// "Choose the cut" moves a trimmed photo inside its space, so you decide which part is cut away.

import { G, Left, Stopped, api, bookApi, bookUrl, loadBook, poll, profileOf, runJob, thumbUrl } from "../api.js";
import { countSlider } from "../count.js";
import { findFolder } from "../folders.js";
import { el, icon, progressBar, show, toast } from "../dom.js";
import { historyButtons } from "../history.js";
import { t } from "../i18n.js";
import { onLeave } from "../main.js";
import { sizeButtons } from "../photos.js";
import * as P from "../plan.js";
import { stopButton } from "../stop.js";
import { swapDialog } from "./browser.js";

// Lay the pages out (again) with a progress screen. Returns false when the user has to decide
// something first (a conflict with changes made in the Fotobuch program), it failed, was stopped or left.
export async function layout(B, { fresh = false, quiet = null } = {}) {
  const bar = el("div", { class: "grow" }, progressBar(0.05));
  const note = el("p", { class: "muted" }, t("book.layingLead"));
  const stop = stopButton();
  if (quiet) {
    quiet.replaceChildren(el("div", { class: "relayout" }, el("span", { class: "spinner" }), t("book.relaying")));
  } else {
    show(el("div", { class: "page narrow center" },
      el("div", { class: "book-anim" }, icon("book", 64, { color: "var(--accent)", width: 1.2 })),
      el("h1", {}, t("book.laying")), note, el("div", { class: "bar-wrap" }, bar), stop));
  }
  const onProgress = j => {
    if (j.stage === "fotobuch" && j.total) bar.replaceChildren(progressBar(0.2 + 0.8 * j.done / j.total));
    else if (j.stage) bar.replaceChildren(progressBar(0.1));
  };
  let r;
  try {
    const options = quiet ? {} : { stop, page: true };
    r = B.job && B.job.kind === "export" ? await poll(B.job.id, onProgress, options)
      : await runJob(bookApi(B.name, "export"), { fresh }, onProgress, options);
  } catch (e) {
    if (e instanceof Left) return false;
    if (e instanceof Stopped) {
      toast(t("stop.done"));
      location.hash = bookUrl(B.name, "selection");
      return false;
    }
    show(el("div", { class: "page narrow" }, el("h1", {}, t("book.failed")),
      el("details", { class: "card" }, el("summary", {}, t("print.details")), el("pre", {}, e.message)),
      el("a", { class: "btn", href: bookUrl(B.name, "selection") }, t("book.backToSelection"))));
    return false;
  }
  B.job = null;
  if (!r.ok && r.missing) {
    photosGone(B, r);
    return false;
  }
  if (!r.ok && r.conflict) {
    show(el("div", { class: "page narrow" }, el("h1", {}, t("book.conflict")),
      el("p", { class: "lead" }, t("book.conflictLead")),
      el("div", { class: "row" },
        el("button", { class: "btn primary", onclick: async () => { if (await layout(B, { fresh: true })) bookStep(B); } }, t("book.conflictFresh")),
        el("a", { class: "btn ghost", href: bookUrl(B.name, "selection") }, t("book.backToSelection"))),
      el("details", { class: "card" }, el("summary", {}, t("print.details")), el("pre", {}, r.error))));
    return false;
  }
  B.exported = true;
  B.layout_outdated = false;
  B.print_outdated = true;
  B.release = null;
  if (r.filled) {  // the book was too short: photos were added instead of blank pages
    const st = await loadBook(B.name);
    if (P.status !== "saved") return true;  // changed again meanwhile: the next layout fills the book anew
    Object.assign(B, { plan: st.plan, version: st.version, capacity: st.capacity, least: st.least,
      fit_points: st.fit_points, pages_estimate: st.pages_estimate });
    toast(t("count.filled", { n: r.filled }));
  }
  return true;
}

// The layout needs photos that are not where they were: nothing was changed, and there is a way on
function photosGone(B, r) {
  const n = r.missing.length;
  const find = el("button", { class: "btn primary", onclick: async () => {
    const found = await findFolder(B.name, r.folder || B.info.folder);
    if (!found) return;
    toast(t("move.found", { n: found.found }));
    P.reload();
  } }, icon("folder", 20, { width: 1.8 }), t("missing.find"));
  const without = !r.folder && 2 * n < P.photoCount(B.plan) ? el("button", { class: "btn ghost", onclick: async () => {
    P.attach(B);  // no layout by itself: the screen is drawn anew
    P.change(t("missing.out", { n }), pl => P.leaveOut(pl, B, r.missing), { quiet: true });
    if (await P.flush()) window.dispatchEvent(new HashChangeEvent("hashchange"));
  } }, t("missing.without", { n })) : null;
  show(el("div", { class: "page narrow" },
    el("h1", {}, r.folder ? t("missing.folder") : t("missing.title", { n })),
    el("p", { class: "lead" }, r.folder ? t("missing.folderLead", { folder: r.folder }) : t("missing.lead")),
    r.folder ? null : el("div", { class: "strip" }, r.missing.slice(0, 12).map(id =>
      el("img", { class: "gone-photo", src: thumbUrl(B.name, id), alt: "" }))),
    el("div", { class: "row" }, find,
      el("button", { class: "btn ghost", onclick: () => window.dispatchEvent(new HashChangeEvent("hashchange")) }, t("save.retry")),
      without, el("a", { class: "btn ghost", href: bookUrl(B.name, "selection") }, t("book.backToSelection"))),
    el("details", {}, el("summary", {}, t("print.details")), el("pre", {}, r.error))));
}

let keyHandler = null;
let shownPages = [];  // the pages of the current layout (from page_index), for moving photos between them
const pageOfBox = new WeakMap();
const WIDE = 1.6;  // photos at least this wide can run across both pages

export async function bookStep(B) {
  if (!B.plan) {
    location.hash = bookUrl(B.name, "wishes");
    return;
  }
  P.attach(B, () => { refreshDesign(B); scheduleRelayout(B); });
  if (!(await P.flush())) return;
  const fresh = sessionStorage.getItem(`fresh:${B.name}`);
  sessionStorage.removeItem(`fresh:${B.name}`);
  if (fresh || !B.exported || B.layout_outdated || (B.job && B.job.kind === "export")) {
    if (!(await layout(B, { fresh: !!fresh }))) return;
  }
  show(el("div", { class: "page narrow center" }, el("div", { class: "loading" }, el("span", { class: "spinner" }), t("book.preparing"))));
  const { pages } = await api("GET", bookApi(B.name, "pages"));
  render(B, pages);
}

let relayoutTimer = null, relayouts = 0;
let sizing = null;  // { id, size, area }: a photo just sized by hand, to tell when the page can't follow
function scheduleRelayout(B) {
  clearTimeout(relayoutTimer);
  const mine = ++relayouts;
  const holder = document.getElementById("relayout-holder");
  if (holder) holder.replaceChildren(el("div", { class: "relayout" }, el("span", { class: "spinner" }), t("book.relaying")));
  document.querySelector(".spread-stage")?.classList.add("busy");
  const stillHere = () => mine === relayouts && location.hash.endsWith("/book");
  relayoutTimer = setTimeout(async () => {
    if (!(await P.flush())) return;
    if (!location.hash.endsWith("/book")) return;
    if (!(await layout(B, { quiet: document.getElementById("relayout-holder") }))) return;
    if (!stillHere()) return;  // another change came meanwhile: its own layout is on the way
    const { pages } = await api("GET", bookApi(B.name, "pages"));
    await loaded(pages);
    if (!stillHere()) return;
    render(B, pages);
    tellSize();
  }, 350);
}

// The new pictures are there before the pages change, so nothing flashes white
async function loaded(pages) {
  const shown = new Set([...document.querySelectorAll(".spread .pg > img")].map(i => i.getAttribute("src")));
  const fresh = pages.map(p => p.image).filter(src => !allImages.has(src));
  const want = [...fresh.slice(0, 4), ...shown].map(src => { const i = new Image(); i.src = src; return i.decode().catch(() => {}); });
  await Promise.race([Promise.all(want), new Promise(r => setTimeout(r, 2000))]);
}

let allImages = new Set();  // the pictures of the layout on screen

const areaOf = id => {
  const r = shownPages.filter(pg => pg.kind === "photos").flatMap(pg => pg.rects || []).find(x => x.id === id);
  return r ? r.w * r.h : 0;
};

function tellSize() {
  if (!sizing) return;
  const { id, size, area } = sizing;
  sizing = null;
  const now = areaOf(id);
  if (!area || !now || size === "normal") return;
  if (size === "small" ? now > area * 0.93 : now < area * 1.07) toast(t(`size.noRoom.${size}`), { ms: 9000 });
}

function spreadsOf(pages) {
  const cover = pages.find(p => p.kind === "cover");
  const inner = pages.filter(p => p.kind !== "cover");
  const out = [];
  if (cover) out.push({ cover });
  if (inner.length) out.push({ left: null, right: inner[0] });  // page 1 is a right-hand page
  for (let i = 1; i < inner.length; i += 2) out.push({ left: inner[i], right: inner[i + 1] || null });
  return { spreads: out, inner };
}

function render(B, pages) {
  shownPages = pages;
  allImages = new Set(pages.map(p => p.image));
  P.adoptPages(B.plan, Object.fromEntries(B.plan.chapters.map(c => [c.id, chapterSplit(B, c.id)])));
  const { spreads, inner } = spreadsOf(pages);
  const key = `spread:${B.name}`;
  let idx = Math.min(Number(sessionStorage.getItem(key) || 0), Math.max(0, spreads.length - 1));
  const prof = profileOf(B.plan.book.profile);
  const pageAr = (prof.width + 6) / (prof.height + 6);
  const blanks = pages.filter(p => p.kind === "blank").length;
  const stage = el("div", { class: "spread-stage", style: `--spread-ar:${(2 * pageAr).toFixed(3)}` });
  const caption = el("p", { class: "muted center" });
  const strip = el("div", { class: "spread-strip" });

  function label(s) {
    if (s.cover) return t("book.coverLabel");
    const ns = [s.left, s.right].filter(Boolean).map(p => p.n);
    return ns.length === 2 ? t("book.pagesLabel", { a: ns[0], b: ns[1], n: inner.length }) : t("book.pageLabel", { a: ns[0], n: inner.length });
  }

  function pageEl(pg, cover = false) {
    const box = el("div", { class: "pg" + (cover ? " cover" : ""), style: cover ? "" : `aspect-ratio:${pageAr}` },
      el("img", { src: pg.image, alt: label({ left: pg }),
        onload: e => { if (cover) stage.style.setProperty("--cover-ar", (e.target.naturalWidth / e.target.naturalHeight).toFixed(3)); } }));
    pageOfBox.set(box, pg);
    const rects = (pg.rects || []).map(r => (cover ? { ...r, cover: true } : r));
    const opener = pg.kind === "opener" ? P.chapterById(B.plan, pg.chapter)?.divider : null;
    if (opener?.style === "hero" && opener.photo) {  // a full-page chapter photo: its cut can be chosen too
      rects.push({ id: opener.photo, x: 0, y: 0, w: 1, h: 1, ar: pageAr, opener: true });
    }
    if (pg.kind === "spread" && pg.photos.length) {  // one half of a panorama: the cut covers both pages
      rects.push({ id: pg.photos[0], x: 0, y: 0, w: 1, h: 1, ar: 2 * pageAr, opener: true, spread: true });
    }
    for (const r of rects) {
      const hot = el("button", { class: "hot", "aria-label": t("book.photoMenu"),
        style: `left:${r.x * 100}%;top:${r.y * 100}%;width:${r.w * 100}%;height:${r.h * 100}%`,
        onclick: e => { e.stopPropagation(); if (!hot.dataset.dragged) photoMenu(B, pg, r, box, hot); delete hot.dataset.dragged; } });
      if (pg.kind === "photos") draggable(B, pg, r, hot);
      box.append(hot);
    }
    if (cover && pg.photos.length) {
      const btn = el("button", { class: "pg-color cover-btn", "aria-label": t("coverMenu.title"), title: t("coverMenu.title"),
        onclick: e => { e.stopPropagation(); coverMenu(B, pg, box, btn); } }, icon("palette", 22), t("coverMenu.open"));
      box.append(btn);
    }
    const key = colourKey(B, pg);
    if (key) {
      const btn = el("button", { class: "pg-color", "aria-label": t("design.pageColour"), title: t("design.pageColour"),
        onclick: e => { e.stopPropagation(); colourMenu(B, key, box, btn); } }, icon("palette", 22));
      box.append(btn);
    }
    return box;
  }

  function go(i) {
    idx = Math.max(0, Math.min(spreads.length - 1, i));
    sessionStorage.setItem(key, String(idx));
    const s = spreads[idx];
    stage.replaceChildren(s.cover ? el("div", { class: "spread cover" }, pageEl(s.cover, true))
      : el("div", { class: "spread" },
        s.left ? pageEl(s.left) : el("div", { class: "pg inside", style: `aspect-ratio:${pageAr}` }),
        s.right ? pageEl(s.right) : el("div", { class: "pg inside", style: `aspect-ratio:${pageAr}` })));
    caption.textContent = label(s);
    strip.querySelectorAll(".mini").forEach((m, j) => m.classList.toggle("on", j === idx));
    const m = strip.children[idx];  // only the strip scrolls sideways; the page itself stays where it is
    if (m) strip.scrollTo({ behavior: "smooth", left: strip.scrollLeft + m.getBoundingClientRect().left -
      strip.getBoundingClientRect().left - (strip.clientWidth - m.offsetWidth) / 2 });
  }

  strip.replaceChildren(...spreads.map((s, i) => el("button", { class: "mini", "aria-label": label(s), onclick: () => go(i) },
    el("span", { class: "mini-pages" + (s.cover ? " cover" : "") },
      ...(s.cover ? [el("img", { src: s.cover.image, alt: "", loading: "lazy" })]
        : [s.left ? el("img", { src: s.left.image, alt: "", loading: "lazy" }) : el("span", { class: "mini-blank" }),
          s.right ? el("img", { src: s.right.image, alt: "", loading: "lazy" }) : el("span", { class: "mini-blank" })])),
    el("span", { class: "mini-label" }, s.cover ? t("book.coverShort") : [s.left, s.right].filter(Boolean).map(p => p.n).join("–")))));

  show(el("div", { class: "page wide" },
    el("div", { class: "sel-head" },
      el("div", { class: "col" }, el("h1", {}, t("book.title")), el("span", { class: "muted" }, t("book.lead", { n: inner.length }))),
      el("div", { class: "row" }, historyButtons(), el("span", { id: "relayout-holder" },
        el("span", { class: "save-status saved" }, icon("check", 18, { width: 2.4 }), t("book.upToDate"))),
      el("a", { class: "btn primary big", href: bookUrl(B.name, "print") }, t("book.next"), icon("next", 22)))),
    blanks ? el("div", { class: "card note row" }, icon("warn", 22),
      el("span", { class: "grow" }, t("book.blanks", { n: blanks })),
      el("a", { class: "btn ghost", href: bookUrl(B.name, "selection") }, t("book.addPhotos"))) : null,
    el("div", { class: "viewer" },
      el("button", { class: "nav-round", "aria-label": t("book.prevSpread"), onclick: () => go(idx - 1) }, icon("left", 28)),
      stage,
      el("button", { class: "nav-round", "aria-label": t("book.nextSpread"), onclick: () => go(idx + 1) }, icon("right", 28))),
    caption, el("div", { id: "design-holder" }, designBar(B)),
    el("div", { class: "count-row" }, countSlider(B), autoFit(B)), strip));
  go(idx);

  if (keyHandler) document.removeEventListener("keydown", keyHandler);
  keyHandler = e => {
    if (!location.hash.endsWith("/book") || !document.getElementById("overlay").hidden) return;
    if (["INPUT", "SELECT", "TEXTAREA"].includes(e.target.tagName) || document.querySelector(".crop-edit, .modal-back")) return;
    if (e.key === "ArrowLeft") go(idx - 1);
    if (e.key === "ArrowRight") go(idx + 1);
  };
  document.addEventListener("keydown", keyHandler);
  onLeave(() => { document.removeEventListener("keydown", keyHandler); keyHandler = null; });
}

function photoMenu(B, pg, r, box, hot) {
  document.querySelectorAll(".pg-pop").forEach(p => p.remove());
  const id = r.id;
  const p = P.photoOf(B.plan, id);
  const isCover = pg.kind === "cover";
  const layout = p?.layout || "normal";
  const pop = el("div", { class: "pg-pop", role: "dialog", "aria-label": t("book.photoMenu") });
  const sibs = el("div", { class: "pop-sibs" });
  const close = () => { pop.remove(); hot.classList.remove("on"); document.removeEventListener("click", outside); };
  const outside = e => { if (!pop.contains(e.target)) close(); };
  hot.classList.add("on");
  pop.append(...[
    el("button", { class: "pop-x", "aria-label": t("lb.close"), onclick: close }, icon("close", 18)),
    el("img", { class: "pop-thumb", src: thumbUrl(B.name, id), alt: "" }),
    sibs,
    trimmed(B, r) ? el("button", { class: "pop-item", onclick: () => { close(); cropEditor(B, r, r.spread ? box.closest(".spread") : box); } },
      icon("crop", 20), t("crop.choose")) : null,
    el("button", { class: "pop-item", onclick: () => { close(); openSwap(B, pg, id); } },
      icon("swap", 20), t(isCover ? "book.otherCover" : "swap.open")),
    p && layout === "normal" && pg.kind === "photos" && pg.photos.length > 1
      ? sizeButtons(p, size => { sizing = { id, size, area: areaOf(id) }; close(); }) : null,
    ...pageItems(B, pg, p, close),
    p ? el("button", { class: "pop-item danger", onclick: () => { close(); P.change(t("done.removed"), pl => P.removePhoto(pl, id)); } },
      icon("close", 20), t("act.remove")) : null,
    el("button", { class: "pop-item", onclick: () => { sessionStorage.setItem("focus", id); location.hash = bookUrl(B.name, "selection"); } },
      icon("right", 20), t("book.showInSelection")),
  ].filter(Boolean));  // DOM append would print "null"
  box.append(pop);
  // centred over the photo, kept inside the page
  const W = box.clientWidth, H = box.clientHeight, pw = pop.offsetWidth;
  pop.style.left = `${Math.max(8, Math.min(W - pw - 8, (r.x + r.w / 2) * W - pw / 2))}px`;
  pop.style.top = `${Math.max(8, Math.min(Math.max(8, H - pop.offsetHeight - 8), r.y * H + 16))}px`;
  setTimeout(() => document.addEventListener("click", outside), 0);
  api("GET", bookApi(B.name, `siblings/${id}`)).then(({ siblings }) => {
    if (!siblings.length || !pop.isConnected) return;
    sibs.replaceChildren(el("span", { class: "muted small" }, t("lb.siblings")),
      el("div", { class: "row tight" }, siblings.slice(0, 4).map(s => el("button", { class: "pop-sib", "aria-label": t("lb.takeThis"),
        onclick: () => { close(); P.change(t("done.swapped"), pl => P.swap(pl, B, id, s.id)); } },
      el("img", { src: thumbUrl(B.name, s.id), alt: "" })))));
  }).catch(() => {});
}

// Any photo in the place of this one: on a page, as chapter photo or on the cover
function openSwap(B, pg, id) {
  const kind = pg.kind === "cover" ? "cover" : pg.kind === "opener" ? "opener" : "page";
  swapDialog(B, id, { kind, onPick: other => {
    if (kind === "cover") {
      P.change(t("done.cover"), pl => { P.setCrop(pl, id, null); P.setCover(pl, B, other); });
    } else {
      const inBook = !!P.photoOf(B.plan, other);
      P.change(t(inBook ? "done.exchanged" : "done.swapped"), pl => P.swap(pl, B, id, other));
    }
  } });
}

// A book too short for the printer gets more photos instead of blank pages
function autoFit(B) {
  const box = el("input", { type: "checkbox", checked: B.plan.book.auto_fit !== false });
  box.addEventListener("change", () => P.change(t(box.checked ? "count.autoOn" : "count.autoOff"),
    pl => { pl.book.auto_fit = box.checked; }));
  return el("label", { class: "check-row auto-fit" }, box,
    el("span", { class: "col" }, el("strong", {}, t("count.auto")), el("span", { class: "muted small" }, t("count.autoWhy"))));
}

// ── page design ──────────────────────────────────────────────────────────
function swatchRow(current, onPick) {
  return el("div", { class: "swatches", role: "radiogroup" }, G.swatches.map(s => {
    const on = s.key === current;
    return el("button", { class: "swatch" + (on ? " on" : ""), role: "radio", "aria-checked": String(on),
      "aria-label": t(`colour.${s.key}`), title: t(`colour.${s.key}`), onclick: () => { if (!on) onPick(s.key); } },
    el("span", { class: "dot", style: `background:${s.bg}` }, on ? icon("check", 16, { color: s.ink, width: 3 }) : null));
  }));
}

function designBar(B) {
  const frame = B.plan.book.frame || "narrow", bg = B.plan.book.background || "white";
  return el("div", { class: "design-bar" },
    el("div", { class: "design-group" }, el("span", { class: "design-label" }, t("design.frame")),
      el("div", { class: "seg", role: "radiogroup", "aria-label": t("design.frame") }, G.frames.map(f => {
        const on = f === frame;
        return el("button", { class: "seg-btn" + (on ? " on" : ""), role: "radio", "aria-checked": String(on),
          onclick: () => { if (!on) P.change(t("design.frameDone"), pl => P.setFrame(pl, f)); } },
        el("span", { class: `frame-ico ${f}` }, el("span")), t(`frame.${f}`));
      }))),
    el("div", { class: "design-group" }, el("span", { class: "design-label" }, t("design.background")),
      swatchRow(bg, key => P.change(t("design.backgroundDone"), pl => P.setBackground(pl, key)))));
}

function refreshDesign(B) {
  document.getElementById("design-holder")?.replaceChildren(designBar(B));
}

// A page's own colour is stored under its first photo, a plain chapter page's under its chapter
function colourKey(B, pg) {
  if (pg.kind === "photos" && pg.photos.length) {
    const colours = B.plan.book.page_colors || {};
    return pg.photos.find(id => colours[id]) || pg.photos[0];  // after a swap it may be another photo of the page
  }
  if (pg.kind === "opener" && P.chapterById(B.plan, pg.chapter)?.divider.style === "plain") return `chapter:${pg.chapter}`;
  return null;
}

function colourMenu(B, key, box, btn) {
  document.querySelectorAll(".pg-pop").forEach(p => p.remove());
  const own = (B.plan.book.page_colors || {})[key] || null;
  const pop = el("div", { class: "pg-pop", role: "dialog", "aria-label": t("design.pageColour") });
  const close = () => { pop.remove(); btn.classList.remove("on"); document.removeEventListener("click", outside); };
  const outside = e => { if (!pop.contains(e.target)) close(); };
  btn.classList.add("on");
  pop.append(
    el("button", { class: "pop-x", "aria-label": t("lb.close"), onclick: close }, icon("close", 18)),
    el("strong", { class: "pop-title" }, t("design.pageColour")),
    swatchRow(own, c => { close(); P.change(t("design.pageColourDone"), pl => P.setPageColor(pl, key, c)); }),
    el("button", { class: "pop-item" + (own ? "" : " on"), onclick: () => { close(); if (own) P.change(t("design.likeBookDone"), pl => P.setPageColor(pl, key, null)); } },
      own ? el("span", { class: "dot-sm", style: `background:${G.swatches.find(s => s.key === (B.plan.book.background || "white")).bg}` }) : icon("check", 20),
      t("design.likeBook")));
  box.append(pop);
  const W = box.clientWidth, pw = pop.offsetWidth;  // under the palette button, kept inside the page
  pop.style.left = `${Math.max(8, Math.min(W - pw - 8, btn.offsetLeft + btn.offsetWidth - pw))}px`;
  pop.style.top = `${btn.offsetTop + btn.offsetHeight + 8}px`;
  setTimeout(() => document.addEventListener("click", outside), 0);
}

// ── the cover ────────────────────────────────────────────────────────────
function coverMenu(B, pg, box, btn) {
  document.querySelectorAll(".pg-pop").forEach(p => p.remove());
  const b = B.plan.book, id = b.cover_photo, shape = photoShape(B, id);
  const pop = el("div", { class: "pg-pop cover-pop", role: "dialog", "aria-label": t("coverMenu.title") });
  const close = () => { pop.remove(); btn.classList.remove("on"); document.removeEventListener("click", outside); };
  const outside = e => { if (!pop.contains(e.target)) close(); };
  btn.classList.add("on");
  const wide = shape >= P.LANDSCAPE;
  const wrap = el("input", { type: "checkbox", checked: !!b.cover_wrap, disabled: !wide && !b.cover_wrap });
  wrap.addEventListener("change", () => { close(); P.change(t(wrap.checked ? "coverMenu.wrapOn" : "coverMenu.wrapOff"), pl => P.setCoverWrap(pl, wrap.checked)); });
  // how much of the photo is cut away across the whole cover, and how sharp it is then
  const ar = pg.w_mm / pg.h_mm, lost = Math.round(100 * (1 - Math.min(shape / ar, ar / shape)));
  const px = (B.photos[id] || {}).w || 0, ppi = Math.round((shape > ar ? px * ar / shape : px) / (pg.w_mm / 25.4));
  const note = !wide ? t("coverMenu.portrait") : [t("coverMenu.lost", { n: lost }), ppi && ppi < 180 ? t("coverMenu.soft", { n: ppi }) : null].filter(Boolean).join(" ");
  const spine = b.cover_spine || "photo", colourMatters = !b.cover_wrap || spine === "colour";
  pop.append(...[
    el("button", { class: "pop-x", "aria-label": t("lb.close"), onclick: close }, icon("close", 18)),
    el("strong", { class: "pop-title" }, t("coverMenu.title")),
    el("label", { class: "check-row" }, wrap, el("span", { class: "col" }, el("strong", {}, t("coverMenu.wrap")), el("span", { class: "muted small" }, note))),
    b.cover_wrap ? el("div", { class: "col tight-col" }, el("span", { class: "design-label" }, t("coverMenu.spine")),
      el("div", { class: "seg size-seg", role: "radiogroup", "aria-label": t("coverMenu.spine") }, ["photo", "colour"].map(s =>
        el("button", { class: "seg-btn" + (s === spine ? " on" : ""), role: "radio", "aria-checked": String(s === spine),
          onclick: () => { if (s !== spine) { close(); P.change(t("coverMenu.spineDone"), pl => P.setCoverSpine(pl, s)); } } }, t(`coverMenu.spine.${s}`))))) : null,
    colourMatters ? el("div", { class: "col tight-col" }, el("span", { class: "design-label" }, t(b.cover_wrap ? "coverMenu.spineColour" : "coverMenu.colour")),
      swatchRow(b.cover_color || "white", c => { close(); P.change(t("coverMenu.colourDone"), pl => P.setCoverColor(pl, c)); })) : null,
  ].filter(Boolean));
  box.append(pop);
  pop.style.left = `${Math.max(8, Math.min(box.clientWidth - pop.offsetWidth - 8, btn.offsetLeft + btn.offsetWidth - pop.offsetWidth))}px`;
  pop.style.top = `${btn.offsetTop + btn.offsetHeight + 8}px`;
  setTimeout(() => document.addEventListener("click", outside), 0);
}

// ── choosing the cut ─────────────────────────────────────────────────────
const photoShape = (B, id) => { const m = B.photos[id] || {}; return (m.w || 3) / (m.h || 2); };
const trimmed = (B, r) => !!r.ar && Math.abs(Math.log(photoShape(B, r.id) / r.ar)) > 0.01;

// The whole photo dimmed, its space on the page as a bright window; drag the photo (or use the
// arrow keys) until the window shows the part you want. The position is stored as 0..1 per axis.
function cropEditor(B, r, box) {
  document.querySelectorAll(".pg-pop, .crop-edit, .crop-bar").forEach(e => e.remove());
  const W = box.clientWidth, H = box.clientHeight;
  const sw = r.w * W, sh = sw / r.ar;  // the slot's own shape (a rect may be clipped at the page edge)
  const pa = photoShape(B, r.id);
  const [iw, ih] = pa > r.ar ? [sh * pa, sh] : [sw, sw / pa];
  // where autobook cuts by itself: centred on the faces when the AI found them, otherwise the middle
  const centreOn = (at, full, part) => (full > part ? Math.max(0, Math.min(1, (at * full - part / 2) / (full - part))) : 0.5);
  const face = (B.focus || {})[r.id];
  const wrapped = r.cover && B.plan.book.cover_wrap;  // then faces belong on the front, the right half
  const faceX = face ? Math.max(0, face[0] - (wrapped ? 0.25 * Math.min(1, sw / iw) : 0)) : 0;
  const auto = face ? [centreOn(faceX, iw, sw), centreOn(face[1], ih, sh)] : [0.5, r.opener || r.cover ? 0.4 : 0.5];
  const start = (B.plan.book.crops || {})[r.id] || auto;
  let [fx, fy] = start;
  const src = thumbUrl(B.name, r.id, 1024);
  const ghost = el("img", { class: "crop-ghost", src, alt: "", draggable: "false" });
  const lit = el("img", { src, alt: "", draggable: "false" });
  const win = el("div", { class: "crop-win", tabindex: "0", "aria-label": t("crop.hint") }, lit);
  const wrap = el("div", { class: "crop-edit", style: `left:${r.x * W}px;top:${r.y * H}px;width:${sw}px;height:${sh}px` },
    ghost, win);
  const clamp = v => Math.max(0, Math.min(1, v));
  const draw = () => {
    for (const im of [ghost, lit]) {
      Object.assign(im.style, { width: `${iw}px`, height: `${ih}px`, left: `${-(iw - sw) * fx}px`, top: `${-(ih - sh) * fy}px` });
    }
  };
  // dragging the photo to the right shows more of its left side
  const move = (dx, dy) => {
    if (iw - sw > 0.5) fx = clamp(fx - dx / (iw - sw));
    if (ih - sh > 0.5) fy = clamp(fy - dy / (ih - sh));
    draw();
  };
  let drag = null;
  win.addEventListener("pointerdown", e => {
    e.preventDefault();
    win.setPointerCapture(e.pointerId);
    drag = { x: e.clientX, y: e.clientY };
    wrap.classList.add("dragging");
  });
  win.addEventListener("pointermove", e => {
    if (!drag) return;
    move(e.clientX - drag.x, e.clientY - drag.y);
    drag = { x: e.clientX, y: e.clientY };
  });
  const stop = () => { drag = null; wrap.classList.remove("dragging"); };
  win.addEventListener("pointerup", stop);
  win.addEventListener("pointercancel", stop);

  const close = () => { wrap.remove(); bar.remove(); document.removeEventListener("keydown", keys, true); };
  const done = () => {
    const centred = Math.abs(fx - auto[0]) < 0.005 && Math.abs(fy - auto[1]) < 0.005;  // autobook's own cut: no entry
    bar.remove();
    document.removeEventListener("keydown", keys, true);
    ghost.remove();
    wrap.classList.add("result");  // shows the new cut until the pages are laid out again
    if (Math.abs(fx - start[0]) < 0.001 && Math.abs(fy - start[1]) < 0.001) { wrap.remove(); return; }
    P.change(t("crop.done"), pl => P.setCrop(pl, r.id, centred ? null : [+fx.toFixed(3), +fy.toFixed(3)]));
  };
  const keys = e => {
    const step = e.shiftKey ? 40 : 8;
    const k = { ArrowLeft: [step, 0], ArrowRight: [-step, 0], ArrowUp: [0, step], ArrowDown: [0, -step] }[e.key];
    if (k) move(...k);
    else if (e.key === "Enter") done();
    else if (e.key === "Escape") close();
    else return;
    e.preventDefault();
    e.stopPropagation();
  };
  document.addEventListener("keydown", keys, true);
  const bar = el("div", { class: "crop-bar", role: "dialog", "aria-label": t("crop.choose") },
    el("span", { class: "crop-hint" }, icon("drag", 20), t("crop.hint")),
    el("button", { class: "btn ghost", onclick: () => { [fx, fy] = auto; draw(); } }, t("crop.centre")),
    el("button", { class: "btn ghost", onclick: close }, t("crop.cancel")),
    el("button", { class: "btn primary", onclick: done }, icon("check", 20), t("crop.ok")));
  draw();
  box.append(wrap);
  document.body.append(bar);
  win.focus({ preventScroll: true });
}

// ── which photos share a page ────────────────────────────────────────────
// The chapter's photo pages as shown (photo ids per page), in book order.
function chapterSplit(B, cid) {
  const mine = new Set((P.chapterById(B.plan, cid)?.photos || []).map(p => p.id));
  return shownPages.filter(pg => pg.kind === "photos" && pg.photos.some(id => mine.has(id)))
    .map(pg => pg.photos.filter(id => mine.has(id)));
}

const splitIndex = (split, pg) => split.findIndex(ids => ids.length && pg.photos.includes(ids[0]));

function moveTo(B, id, pg) {
  const c = P.chapterOf(B.plan, id);
  if (!c) return;
  const split = chapterSplit(B, c.id), to = splitIndex(split, pg);
  if (to < 0) { toast(t("move.otherChapter")); return; }
  if (split[to].includes(id)) return;
  P.change(t("move.done"), pl => P.moveToPage(pl, id, split, to));
}

// Menu items about the page: previous / next page, a page to itself, across both pages, back to normal
function pageItems(B, pg, p, close) {
  if (!p) return [];
  const id = p.id, layout = p.layout || "normal", c = P.chapterOf(B.plan, id);
  const item = (ic, label, fn, note = null) => el("button", { class: "pop-item", onclick: () => { close(); fn(); } },
    icon(ic, 20), note ? el("span", { class: "col" }, label, el("span", { class: "muted small" }, note)) : label);
  const out = [];
  if (layout === "normal" && pg.kind === "photos") {
    const split = chapterSplit(B, c.id), k = splitIndex(split, pg);
    if (k > 0) out.push(item("left", t("move.prev"), () => P.change(t("move.done"), pl => P.moveToPage(pl, id, split, k - 1))));
    if (k >= 0 && k < split.length - 1) out.push(item("right", t("move.next"), () => P.change(t("move.done"), pl => P.moveToPage(pl, id, split, k + 1))));
    out.push(item("cover", t("layout.page"), () => P.change(t("layout.pageDone"), pl => P.setLayout(pl, id, "page"))));
    if (photoShape(B, id) >= WIDE) {
      out.push(item("book", t("layout.spread"), () => P.change(t("layout.spreadDone"), pl => P.setLayout(pl, id, "spread")), t("layout.spreadHint")));
    }
  } else if (layout !== "normal") {
    out.push(item("smaller", t("layout.normal"), () => P.change(t("layout.normalDone"), pl => P.setLayout(pl, id, "normal"))));
  }
  if (c && P.ownPages(c)) out.push(item("swap", t("move.auto"), () => P.change(t("move.autoDone"), pl => P.setPages(pl, c.id, null))));
  return out;
}

// The photo under the pointer on a page, other than the dragged one
function photoAt(x, y, notThis) {
  return document.elementsFromPoint(x, y).find(e => e.classList.contains("hot") && e !== notThis) || null;
}

const photoOfHot = new WeakMap();

// Dropped on a photo of another page: change places, or move there?
function dropMenu(B, id, other, target, box) {
  document.querySelectorAll(".pg-pop").forEach(p => p.remove());
  const pop = el("div", { class: "pg-pop", role: "dialog", "aria-label": t("drop.title") });
  const close = () => { pop.remove(); document.removeEventListener("click", outside); };
  const outside = e => { if (!pop.contains(e.target)) close(); };
  const here = P.chapterOf(B.plan, id) === P.chapterOf(B.plan, other);
  pop.append(...[
    el("button", { class: "pop-x", "aria-label": t("lb.close"), onclick: close }, icon("close", 18)),
    el("strong", { class: "pop-title" }, t("drop.title")),
    el("div", { class: "row tight" }, el("img", { class: "pop-thumb", src: thumbUrl(B.name, id), alt: "" }), icon("swap", 22),
      el("img", { class: "pop-thumb", src: thumbUrl(B.name, other), alt: "" })),
    el("button", { class: "pop-item", onclick: () => { close(); P.change(t("done.exchanged"), pl => P.exchange(pl, id, other)); } },
      icon("swap", 20), t("drop.exchange")),
    here ? el("button", { class: "pop-item", onclick: () => { close(); moveTo(B, id, target); } }, icon("move", 20), t("drop.move")) : null,
  ].filter(Boolean));
  box.append(pop);
  pop.style.left = `${Math.max(8, (box.clientWidth - pop.offsetWidth) / 2)}px`;
  pop.style.top = `${Math.max(8, (box.clientHeight - pop.offsetHeight) / 2)}px`;
  setTimeout(() => document.addEventListener("click", outside), 0);
}

// Drag a photo onto another one, or onto the other page of the spread (mouse, finger or pen); a short
// press still opens the menu.
function draggable(B, pg, r, hot) {
  let start = null, ghost = null;
  photoOfHot.set(hot, r.id);
  hot.addEventListener("pointerdown", e => { start = { x: e.clientX, y: e.clientY, id: e.pointerId }; });
  hot.addEventListener("pointermove", e => {
    if (!start) return;
    if (!ghost && Math.hypot(e.clientX - start.x, e.clientY - start.y) > 10) {
      try { hot.setPointerCapture(start.id); } catch { /* the drag still works without it */ }
      ghost = el("img", { class: "drag-ghost", src: thumbUrl(B.name, r.id), alt: "" });
      document.body.append(ghost);
      hot.classList.add("dragging");
    }
    if (ghost) {
      ghost.style.left = `${e.clientX}px`;
      ghost.style.top = `${e.clientY}px`;
      document.querySelectorAll(".pg.drop, .hot.drop").forEach(x => x.classList.remove("drop"));
      ghost.hidden = true;
      const over = document.elementFromPoint(e.clientX, e.clientY)?.closest(".pg");
      const onto = photoAt(e.clientX, e.clientY, hot);
      ghost.hidden = false;
      if (onto && photoOfHot.has(onto)) onto.classList.add("drop");
      else if (over && pageOfBox.get(over) !== pg) over.classList.add("drop");
    }
  });
  const end = e => {
    if (ghost) {
      ghost.remove();
      ghost = null;
      hot.classList.remove("dragging");
      hot.dataset.dragged = "1";  // no menu after a drag
      document.querySelectorAll(".pg.drop, .hot.drop").forEach(x => x.classList.remove("drop"));
      const over = document.elementFromPoint(e.clientX, e.clientY)?.closest(".pg");
      const target = over && pageOfBox.get(over);
      const onto = photoAt(e.clientX, e.clientY, hot), other = onto && photoOfHot.get(onto);
      if (other && other !== r.id) {
        if (target === pg) P.change(t("done.exchanged"), pl => P.exchange(pl, r.id, other));
        else dropMenu(B, r.id, other, target, over);
      } else if (target && target !== pg) {
        if (target.kind === "photos") moveTo(B, r.id, target);
        else toast(t("move.otherChapter"));
      }
    }
    start = null;
  };
  hot.addEventListener("pointerup", end);
  hot.addEventListener("pointercancel", () => { ghost?.remove(); ghost = null; start = null; hot.classList.remove("dragging"); });
}
