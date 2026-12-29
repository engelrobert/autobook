// Talking to the local autobook server, and the state shared by all screens.

export const enc = encodeURIComponent;

// Global state from the page (books, profiles, whether an OpenAI key is configured).
export const G = JSON.parse(document.getElementById("initial-state").textContent);

export async function api(method, path, body) {
  const r = await fetch(path, {
    method, headers: { "content-type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) {
    const d = data.detail;
    const err = new Error((d && typeof d === "object" ? d.message : d) || data.error || r.statusText);
    err.status = r.status;
    err.data = d && typeof d === "object" ? d : null;
    throw err;
  }
  return data;
}

export class Stopped extends Error {}  // someone stopped the job, here or in another window
export class Left extends Error {}  // the person went to another page; the job goes on
const STOPPING = 3000;  // ms: after that nobody has to watch it end (the last answers of the AI are on their way)

// Follow a background job; onProgress(job) gets {stage, done, total}. Resolves with its result.
// stop: a stopButton() for this job. page: only as long as this page is open; the next page is not shown before
// this one is through, so a page that waits for a job has to end when it is left.
export async function poll(jobId, onProgress = () => {}, { stop = null, page = false } = {}) {
  const at = location.hash;
  let stopping = 0;
  for (let wait = 200; ; wait = Math.min(1200, wait * 1.25)) {  // small changes are done in a few seconds
    const j = await api("GET", `/api/job/${jobId}`);
    if (page && location.hash !== at) throw new Left();
    if (j.status === "done") return j.result;
    if (j.status === "error") throw new Error(j.error);
    if (j.stopping) stopping = stopping || Date.now();
    if (j.status === "stopped" || (stopping && Date.now() - stopping > STOPPING)) throw new Stopped();
    stop?.follow(j);
    onProgress(j);
    await pause(stopping ? 200 : wait, page);
  }
}

function pause(ms, page) {
  return new Promise(done => {
    const end = () => {
      clearTimeout(timer);
      window.removeEventListener("hashchange", end);
      done();
    };
    const timer = setTimeout(end, ms);
    if (page) window.addEventListener("hashchange", end);
  });
}

export async function runJob(path, body, onProgress, options) {
  const { job } = await api("POST", path, body);
  return poll(job, onProgress, options);
}

export const bookApi = (name, path) => `/api/books/${enc(name)}/${path}`;
export const bookUrl = (name, step) => `#/b/${enc(name)}/${step}`;
export const thumbUrl = (name, id, size = 320) => `/thumb/${enc(name)}/${size}/${id}.jpg`;

// What a book is called on the shelf: the name you gave it, its title, else its folder
export const shownName = b => b.label || b.title || b.name;

export function nameOf(name) {
  const b = G.books.find(x => x.name === name);
  return b ? shownName(b) : name;
}

export async function loadBook(name) {
  return api("GET", bookApi(name, "state"));
}

export function profileOf(name) {
  return G.profiles.find(p => p.name === name) || G.profiles.find(p => p.name === "square-21") || G.profiles[0];
}
